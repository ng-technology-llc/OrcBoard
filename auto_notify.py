"""The board tells a lead about three kinds of trouble on its own (#491, #678).

Only three kinds, all read from the project as the board built it (`lead.health`, #457, the project's watchdog and
its requests view):
  - "watchdog": the watchdog is `stopped` or `reported` while the project still has live work;
  - "relays": a relay stopped while its issue is still open (`health.relays.issues` is not empty);
  - "requests" (#678): a request the lead keeps 在做 or 排队 has had every issue closed for SETTLE_SECONDS (the board
    shows it as 待领队确认, request_awaiting_lead). Each request is told once, by its state and issues; the
    lead is asked to settle it or to say what is left. The wait is per request and is not kept across a restart.
Nothing else the health block reports makes the board send anything. The full list of what the board says on
its own is in docs/auto-notify.md.

How a message is decided, per project and kind (one "episode" lasts while the trouble is there without a break):
  1. the trouble must last DEBOUNCE_SECONDS, so a lead that is restarting something is not hurried;
  2. the lead must be able to receive: the seat matches, the pane is a current lead in the Herdr snapshot, and
     the lead is not stopped on a choice or a permission prompt (`blocked`). A busy lead is sent to: Herdr queues it;
  3. one lead gets at most one message in THROTTLE_SECONDS, both kinds together; the other kind is held back and
     recorded as "throttled", and goes out once the window has passed if its trouble is still there;
  4. an episode is sent at most once. The trouble has to be gone for CLEAR_SECONDS for a new episode to count: the
     board reads from empty facts for a while after a restart (no relays, no GitHub issues), and that is not a recovery.
  5. relays (#626): each stop is told once, by its key (the woken_at of the relay's last wake, else its process).
     A stop the lead was told of is not told again, whatever the episode does; a stop not told yet while the episode
     was sent starts a new episode. A checks-failed stop waits CHECKS_GRACE_SECONDS from its wake, so a re-run the lead
     started shows on GitHub first; while its PR's checks run it is held (not trouble), and when they end failed it
     is told once more. The stops the board holds (approval, checks running, a worker on the issue, queued) are not
     in health.relays.issues and are never told.

The state (switch, sent episodes, last send per lead, recent records) goes into the state file through to_dict(),
so a restart neither resends nor forgets the switch. Episodes that were still waiting are not kept: the wait starts
again after a restart.
"""

import logging
import threading
from datetime import datetime

from domain.relays import CHECKS_FAILED_REASON
from domain.requests import REQUEST_AWAITING_LEAD, request_awaiting_lead
from act import outbox, sendlog

from common.names import is_lead_name

LOG = logging.getLogger(__name__)

PREFIX = "【看板自动消息】"  # the opening autoresume's message has as well
DEBOUNCE_SECONDS = 180  # a problem must last this long, without a break, before the lead is told
THROTTLE_SECONDS = 30 * 60  # at most one automatic message per lead in this time, both kinds together
CLEAR_SECONDS = 600  # a sent problem counts as recovered only after it has been absent this long
RETRY_SECONDS = 300  # after Herdr refused a message, try again no sooner than this
KEEP_RECENT = 30  # how many records /api/board carries
KEEP_TOLD = 500  # how many relay stops are remembered as told (#626)
CHECKS_GRACE_SECONDS = 6 * 60  # a checks-failed stop waits this long from its wake: PR checks are re-read every 5 min
SOURCE = "auto-notify"  # what sends.jsonl says sent it
SETTLE_SECONDS = 30 * 60  # a request waits this long as 待领队确认 before its lead is asked to settle it (#678)
KEEP_SETTLED = 500  # how many requests are remembered as told (#678)

KINDS = ("watchdog", "relays", "requests")
WATCHDOG_MESSAGE = PREFIX + "看守程序已停止运行，而项目仍有进行中的工作。请检查并重新启动看守程序，完成后回报结果。"
RELAYS_MESSAGE = PREFIX + "接力已停止，工单 {issues} 未合并。请检查原因，恢复或处理，完成后回报结果。"
REQUESTS_MESSAGE = (PREFIX + "requests.json 里以下事项仍记为进行中或排队中，但关联工单已全部完成：{items}。"
                    "请逐项处理：已完成的，改为 done 并写结果；未完成的，更新现状（now），写明还差什么，并补上新的工单号。")


def awaiting_rows(project):
    """The rows of a project's requests view that wait for the lead to settle them (#678), in file order. A file the
    board cannot read now shows older rows, so it gives none."""
    requests = project.get("requests") if isinstance(project, dict) else None
    if not isinstance(requests, dict) or not requests.get("present") or requests.get("error"):
        return []
    return [r for r in requests.get("rows") or () if isinstance(r, dict) and isinstance(r.get("id"), str)
            and r.get("group") == REQUEST_AWAITING_LEAD]


def settle_key(row):
    """What a request is told by (#678): its state and issues. The lead changing either makes it a new one."""
    issues = sorted(n for n in row.get("issues") or () if isinstance(n, int))
    return f"{row.get('state')}:" + ",".join(str(n) for n in issues)


def _request_words(row):
    title = row.get("title") or (row.get("said") or "").strip()[:24] or row["id"]
    issues = "、".join(f"#{n}" for n in row.get("issues") or ())
    return f"{row['id']}「{title}」（{issues}）"


def relay_issues(project, busy=False):
    """The issues of the stopped relays that count as trouble now (#510). A relay that stopped right after it woke
    the lead (its step is woken) is the lead's to take up: it counts only while the lead is not working on it."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    health = lead.get("health") if isinstance(lead, dict) else None
    relays = (health or {}).get("relays") or {}
    woken = set(relays.get("woken") or [])
    return [n for n in relays.get("issues") or [] if not (busy and n in woken)]


def problems_of(project, busy=False):
    """The kinds of trouble the project has now, in a fixed order. busy: the lead is working right now.
    A watchdog read that failed (watchdog.unknown, #510) is not a problem, and not a recovery either: see held_of."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    if not isinstance(lead, dict):
        return []
    kinds = []
    watchdog = project.get("watchdog") or {}
    if (not watchdog.get("single_backend")
            and watchdog.get("state") in ("stopped", "reported")
            and watchdog.get("has_live_work")
            and not watchdog.get("unknown")):
        kinds.append("watchdog")
    if relay_issues(project, busy):
        kinds.append("relays")
    return kinds


def held_of(project):
    """The kinds whose reading failed this look (#510). The board cannot tell whether such a problem is there, so
    its episode is left as it is: nothing is sent for it, and it neither starts nor ends."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    if not isinstance(lead, dict):
        return []
    watchdog = project.get("watchdog") or {}
    if watchdog.get("single_backend"):
        return []
    return ["watchdog"] if watchdog.get("unknown") else []


def relay_notes(project):
    """{issue: note} for the stopped relays, from health.relay_stops (#626); empty when the board gave none."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    health = lead.get("health") if isinstance(lead, dict) else None
    stops = (health or {}).get("relay_stops") or {}
    return {note["issue"]: note for note in stops.get("stopped") or () if isinstance(note, dict) and "issue" in note}


def relay_held(project):
    """{issue: why} for the stopped relays the board holds as not trouble (#626)."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    health = lead.get("health") if isinstance(lead, dict) else None
    stops = (health or {}).get("relay_stops") or {}
    return {item["issue"]: item.get("why") for item in stops.get("held") or () if isinstance(item, dict) and "issue" in item}


def _issue_words(n, note):
    text = (note or {}).get("text")
    if (note or {}).get("rerun"):
        text = "检查重跑后仍未通过"
    return f"#{n}（{text}）" if text else f"#{n}"


def message_for(kind, project, busy=False, stops=None):
    """The message for one kind. stops: [(issue, note)] to name for relays; by default every stopped relay now."""
    if kind == "watchdog":
        return WATCHDOG_MESSAGE
    if kind == "requests":
        rows = awaiting_rows(project) if stops is None else stops
        return REQUESTS_MESSAGE.format(items="；".join(_request_words(r) for r in rows))
    if stops is None:
        notes = relay_notes(project)
        stops = [(n, notes.get(n)) for n in relay_issues(project, busy)]
    named = sorted((n, note) for n, note in stops if isinstance(n, int))
    return RELAYS_MESSAGE.format(issues="、".join(_issue_words(n, note) for n, note in named))


def lead_busy(project, agents_by_pane):
    """Whether the project's lead is working right now, by the Herdr snapshot (#510)."""
    lead = project.get("lead") if isinstance(project, dict) else None  # copy-ok: 接口字段
    agent = agents_by_pane.get((lead or {}).get("pane")) if isinstance(lead, dict) else None
    return isinstance(agent, dict) and agent.get("agent_status") == "working"


def receiver_of(project, agents_by_pane):
    """The pane to send to, or None when this lead cannot be told now."""
    lead = project.get("lead") or {}  # copy-ok: 接口字段
    pane = lead.get("pane")
    if not pane or ((lead.get("health") or {}).get("seat") or {}).get("state") != "ok":
        return None
    agent = agents_by_pane.get(pane)
    if agent is None:
        return None
    name = agent.get("name")
    if not is_lead_name(name) and not (lead.get("seat_fallback") and not name):
        return None
    if agent.get("workspace_id") != project.get("id") or agent.get("agent_status") == "blocked":
        return None
    return pane


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _epoch(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _default_persist(data):
    try:
        import store.db as store_db
        store_db.notify_save(data)
    except Exception:
        pass


def _through_outbox(pane, text):
    """Queue a notice in the outbox (#872); the outbox types it on its next round. The project comes from the
    sendlog.sending_from block the caller is in."""
    source, project, _send_id, _items = sendlog.current_origin()
    outbox.put_item({
        "project": project or "", "pane": pane, "kind": "auto_notify", "text": text, "source": source or SOURCE,
    })


class AutoNotify:
    def __init__(self, send=None, data=None, persist=None):
        self.send = send or _through_outbox
        self.persist = persist if persist is not None else _default_persist
        self.enabled = True
        self._lock = threading.Lock()
        self._seq = 0
        self._episodes = {}  # (project, kind) -> {"since", "state": waiting|sent|throttled|failed, "at", "rid", ...}
        self._last_sent = {}  # pane -> when the last message went out
        self._recent = []  # newest first: {"id", "project", "label", "kind", "pane", "state", "at"}
        self._told = {}  # (project, issue) -> {"key", "at", "rerun"}: the relay stop the lead was last told of (#626)
        self._settle_seen = {}  # (project, request id) -> {"key", "since"}: shown as 待领队确认 since (#678); not kept
        self._settled = {}  # (project, request id) -> {"key", "at"}: the request the lead was asked to settle (#678)
        self._restore(data)

    # -- state file

    def _restore(self, data):
        if not isinstance(data, dict):
            return
        if isinstance(data.get("enabled"), bool):
            self.enabled = data["enabled"]
        self._seq = data["seq"] if isinstance(data.get("seq"), int) else 0
        last = data.get("last_sent")
        if isinstance(last, dict):
            self._last_sent = {pane: at for pane, at in last.items() if isinstance(pane, str) and _number(at) is not None}
        recent = data.get("recent")
        if isinstance(recent, list):
            self._recent = [dict(r) for r in recent if isinstance(r, dict) and isinstance(r.get("id"), int)][:KEEP_RECENT]
        told = data.get("told")
        if isinstance(told, list):
            for t in told[-KEEP_TOLD:]:
                if isinstance(t, dict) and isinstance(t.get("project"), str) and isinstance(t.get("issue"), int) \
                        and _number(t.get("at")) is not None:
                    self._told[(t["project"], t["issue"])] = {
                        "key": t.get("key"), "at": t["at"], "rerun": t.get("rerun") is True}
        settled = data.get("settled")
        if isinstance(settled, list):
            for t in settled[-KEEP_SETTLED:]:
                if isinstance(t, dict) and isinstance(t.get("project"), str) and isinstance(t.get("request"), str) \
                        and isinstance(t.get("key"), str) and _number(t.get("at")) is not None:
                    self._settled[(t["project"], t["request"])] = {"key": t["key"], "at": t["at"]}
        episodes = data.get("episodes")
        if isinstance(episodes, list):
            for e in episodes:
                if not isinstance(e, dict) or e.get("kind") not in KINDS or not isinstance(e.get("project"), str):
                    continue
                if e.get("state") not in ("sent", "throttled", "failed") or _number(e.get("since")) is None:
                    continue
                self._episodes[(e["project"], e["kind"])] = {
                    key: e[key] for key in ("since", "state", "at", "rid", "retry_at", "pane", "absent_since") if key in e
                }

    def to_dict(self):
        with self._lock:
            return {
                "enabled": self.enabled,
                "seq": self._seq,
                "last_sent": dict(self._last_sent),
                "recent": [dict(r) for r in self._recent],
                "told": [{"project": project, "issue": issue, **told} for (project, issue), told in self._told.items()],
                "settled": [{"project": project, "request": rid, **told}
                            for (project, rid), told in self._settled.items()],
                "episodes": [
                    {"project": project, "kind": kind, **episode}
                    for (project, kind), episode in self._episodes.items()
                    if episode["state"] != "waiting"
                ],
            }

    # -- what the page shows

    def notices(self, project_id):
        """The sent or held-back messages for the problems the project has now."""
        with self._lock:
            return [
                {"kind": kind, "state": episode["state"], "at": episode.get("at")}
                for (project, kind), episode in self._episodes.items()
                if project == project_id and episode["state"] != "waiting" and "absent_since" not in episode
            ]

    def view(self):
        with self._lock:
            return {"enabled": self.enabled, "recent": [dict(r) for r in self._recent]}

    # -- one look at the board

    def check(self, projects, agents, now):
        """projects: build_board()["projects"]; agents: the Herdr snapshot's agents; now: epoch seconds.

        The decision is made under the lock; the sending is not, because Herdr can take seconds and the page
        reads this object meanwhile.
        """
        agents_by_pane = {a.get("pane_id"): a for a in agents or [] if isinstance(a, dict)}
        by_key = {}  # (project, kind) -> (project, busy)
        held = set()  # kinds whose reading failed this look: left as they are (#510)
        for project in projects or []:
            if isinstance(project, dict) and isinstance(project.get("id"), str):
                busy = lead_busy(project, agents_by_pane)
                for kind in problems_of(project, busy):
                    by_key[(project["id"], kind)] = (project, busy)
                held.update((project["id"], kind) for kind in held_of(project))
        due = []
        with self._lock:
            self._note_reruns(projects)
            settle = self._settle_due(projects, now)  # project -> [rows to ask the lead to settle] (#678)
            for project_id, (project, rows) in settle.items():
                by_key[(project_id, "requests")] = (project, lead_busy(project, agents_by_pane))
            for key in list(self._episodes):
                episode = self._episodes[key]
                if key in held:
                    continue  # a failed look is neither the trouble's end nor its continuation
                gone = episode.pop("absent_since", None)  # set again below while the trouble is absent
                if key in by_key:
                    if gone is not None and now - gone >= CLEAR_SECONDS:
                        del self._episodes[key]  # it had cleared and is back: a new episode
                elif episode["state"] == "waiting" or now - (gone if gone is not None else now) >= CLEAR_SECONDS:
                    del self._episodes[key]  # a wait is broken at once; a sent problem is forgotten after CLEAR_SECONDS
                else:
                    episode["absent_since"] = now if gone is None else gone
            for pane in [p for p, at in self._last_sent.items() if now - at >= THROTTLE_SECONDS]:
                del self._last_sent[pane]
            for key, (project, busy) in by_key.items():
                episode = self._episodes.setdefault(key, {"since": now, "state": "waiting"})
                stops = None
                if key[1] == "relays":
                    stops, waiting, told_at = self._untold(key[0], project, busy, now)
                    if not stops:
                        if not waiting and told_at is not None and episode["state"] != "sent":
                            episode.update(state="sent", at=told_at)  # every stop here was told before (#626)
                        continue
                    if episode["state"] == "sent":
                        episode = self._episodes[key] = {"since": now, "state": "waiting"}  # a stop not told yet
                elif key[1] == "requests":
                    stops = settle[key[0]][1]
                    if episode["state"] == "sent":
                        episode = self._episodes[key] = {"since": now, "state": "waiting"}  # a request not told yet
                if not self.enabled:
                    if episode["state"] == "waiting":
                        episode["since"] = now  # switched off: the wait starts again once it is switched on
                    continue
                if episode["state"] == "sent":
                    continue
                # A request has waited SETTLE_SECONDS on its own already (#678); the other kinds wait out the debounce.
                if key[1] != "requests" and now - episode["since"] < DEBOUNCE_SECONDS:
                    continue
                if episode["state"] == "failed" and now < episode.get("retry_at", 0):
                    continue
                pane = receiver_of(project, agents_by_pane)
                if pane is None:
                    continue
                if pane in self._last_sent:
                    if episode["state"] != "throttled":
                        episode.update(state="throttled", at=now, pane=pane)
                        self._record(key, project, episode)
                    continue
                self._last_sent[pane] = now  # held for the send, so a second kind in this round is throttled
                due.append((key, project, pane, message_for(key[1], project, busy, stops), stops))
        for key, project, pane, text, stops in due:
            failure = None
            try:
                if self.persist:
                    self.persist(self.to_dict())
            except Exception as e:
                LOG.warning("auto-notify pre-send persist failed: %s", e)
            try:
                with sendlog.sending_from(SOURCE, key[0]):
                    self.send(pane, text)
            except Exception as e:  # Herdr refused or could not be reached; nothing is typed in either case
                failure = e
                LOG.warning("auto-notify of %s (%s) failed: %s", pane, key[1], e)
            with self._lock:
                episode = self._episodes.get(key)
                if episode is None:
                    continue
                if failure is None:
                    episode.update(state="sent", at=now, pane=pane)
                    episode.pop("retry_at", None)
                    if key[1] == "requests":
                        self._mark_settled(key[0], stops or (), now)
                    else:
                        self._mark_told(key[0], stops or (), now)
                else:
                    episode.update(state="failed", at=now, pane=pane, retry_at=now + RETRY_SECONDS)
                    self._last_sent.pop(pane, None)
                self._record(key, project, episode)
            try:
                if self.persist:
                    self.persist(self.to_dict())
            except Exception as e:
                LOG.warning("auto-notify post-send persist failed: %s", e)

    # -- relay stops told (#626)

    def _untold(self, project_id, project, busy, now):
        """(stops, waiting, told_at) for a project's stopped relays. stops: [(issue, note)] not told yet, the ones to
        name now; a note with rerun: true is a stop told before whose PR checks ran again and failed. waiting: a
        checks-failed stop is still within CHECKS_GRACE_SECONDS of its wake. told_at: when the last of the told
        stops was told, or None."""
        notes = relay_notes(project)
        stops, waiting, told_at = [], False, None
        for n in relay_issues(project, busy):
            note = dict(notes.get(n) or {})
            told = self._told.get((project_id, n))
            if told is not None and told["key"] == note.get("key"):
                if not (told["rerun"] and note.get("checks") == "fail"):
                    told_at = max(told_at or 0, told["at"])
                    continue
                note["rerun"] = True
            elif note.get("reason") == CHECKS_FAILED_REASON:
                woken = _epoch(note.get("woken_at"))
                if woken is not None and now - woken < CHECKS_GRACE_SECONDS:
                    waiting = True
                    continue
            stops.append((n, note))
        return stops, waiting, told_at

    def _note_reruns(self, projects):
        """A told stop whose PR checks run again (the board holds it as checks) is told once more if they fail."""
        for project in projects or []:
            if not isinstance(project, dict) or not isinstance(project.get("id"), str):
                continue
            for n, why in relay_held(project).items():
                told = self._told.get((project["id"], n))
                if why == "checks" and told is not None:
                    told["rerun"] = True

    def _mark_told(self, project_id, stops, now):
        for n, note in stops:
            self._told[(project_id, n)] = {"key": (note or {}).get("key"), "at": now, "rerun": False}
        if len(self._told) > KEEP_TOLD:
            for old in sorted(self._told, key=lambda k: self._told[k]["at"])[:len(self._told) - KEEP_TOLD]:
                del self._told[old]

    # -- requests to settle (#678)

    def _settle_due(self, projects, now):
        """{project: (project, rows)} of the requests shown as 待领队确认 for SETTLE_SECONDS that the lead was not asked
        to settle yet in their present state and issues. Keeps when each was first seen so; a request that stops being
        shown so, or changes its state or issues, starts its wait again."""
        seen, due = {}, {}
        for project in projects or []:
            if not isinstance(project, dict) or not isinstance(project.get("id"), str):
                continue
            pid = project["id"]
            for row in awaiting_rows(project):
                key = settle_key(row)
                before = self._settle_seen.get((pid, row["id"]))
                since = before["since"] if before is not None and before["key"] == key else now
                seen[(pid, row["id"])] = {"key": key, "since": since}
                told = self._settled.get((pid, row["id"]))
                if now - since >= SETTLE_SECONDS and not (told is not None and told["key"] == key):
                    due.setdefault(pid, (project, []))[1].append(row)
        self._settle_seen = seen
        return due

    def _mark_settled(self, project_id, rows, now):
        for row in rows:
            self._settled[(project_id, row["id"])] = {"key": settle_key(row), "at": now}
        if len(self._settled) > KEEP_SETTLED:
            for old in sorted(self._settled, key=lambda k: self._settled[k]["at"])[:len(self._settled) - KEEP_SETTLED]:
                del self._settled[old]

    def _record(self, key, project, episode):
        """Write the episode's state into the recent list: one record per episode, updated as it changes."""
        record = next((r for r in self._recent if r["id"] == episode.get("rid")), None)
        if record is None:
            self._seq += 1
            episode["rid"] = self._seq
            record = {"id": self._seq, "project": key[0], "label": project.get("label"), "kind": key[1]}
            self._recent.insert(0, record)
            del self._recent[KEEP_RECENT:]
        record.update(state=episode["state"], at=episode["at"], pane=episode.get("pane"))
