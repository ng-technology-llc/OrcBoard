"""The remote sender (#2622): sends the outbox items waiting for an agent on a remote Herdr machine.

The fast poll never types on a remote pane (#2617), and a remote pane is never in the local snapshot, so its idle gate
would never let one go. This thread takes what only it may send (outbox.remote_ready: the Owner's "send again", key
presses and answers past their window, retries that are due) once a second and hands each one to a thread pool. At
most one item per machine is being sent at a time, oldest first, so a machine that hangs (a send can take 20 s plus an
8 s screen read) holds back neither another machine nor the local leads. The loop itself never runs Herdr and never
takes Poller.lock: Poller.machines_snapshot() takes only the Machines lock. A read-only board does not start it."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from act import outbox, sendlog
import common.beats as beats
from common.remote_ids import split_remote
import store.db as store_db

LOG = logging.getLogger("server")

THREAD_NAME = "remote-send"
ROUND_SECONDS = 1.0
MAX_PARALLEL = 4  # machines sent to at once


class RemoteSend(threading.Thread):
    def __init__(self, poller):
        super().__init__(name=THREAD_NAME, daemon=True)
        self.poller = poller
        self._lock = threading.Lock()
        self._busy = set()  # machines with a send under way
        self._pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix=f"{THREAD_NAME}-pool")

    def run(self):
        while True:
            try:
                self.round()
            except Exception:
                LOG.exception("remote send round failed")
            time.sleep(ROUND_SECONDS)

    def round(self):
        """Hand the oldest waiting item of each machine with no send under way to the pool. Does not wait for them."""
        beats.begin(THREAD_NAME)
        try:
            if not store_db.is_open():
                return  # same as outbox.tick: looking must not create the database
            by_machine = {}
            ready = outbox.remote_ready(time.time())
            for item in sorted(ready, key=lambda i: (float(i.get("created_ts") or 0), i["id"])):
                by_machine.setdefault(split_remote(item["pane"])[0], []).append(item)
            for machine, items in by_machine.items():
                with self._lock:
                    if machine in self._busy:
                        continue
                    self._busy.add(machine)
                beats.step(THREAD_NAME, machine)
                try:
                    self._pool.submit(self._send, machine, items[0]["id"])
                except Exception:
                    self._done(machine)
                    raise
        finally:
            beats.end(THREAD_NAME)

    def _send(self, machine, item_id):
        """One item, in a pool thread: typed through that machine's Herdr, its screen read there if it fails."""
        try:
            outbox.send_remote(item_id, time.time(), self.poller.machines_snapshot(), poller=self.poller,
                               reader=sendlog.read_screen)
        except Exception:
            LOG.exception("sending %s to %s failed", item_id, machine)
        finally:
            self._done(machine)

    def _done(self, machine):
        with self._lock:
            self._busy.discard(machine)
