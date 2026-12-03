"""Owner state updates and administrative actions."""

import importlib
import logging
import time
from datetime import datetime, timezone

import board
from domain.ask_cards import file_answer_cards
from domain.asks import reopen_dismissed_ask
from domain.workers import NO_FACTS
import store.state

_act_errors = importlib.import_module("act.errors")
AnswerConflict = _act_errors.AnswerConflict
AnswerNotFound = _act_errors.AnswerNotFound
HeldGone = _act_errors.HeldGone
outbox = importlib.import_module("act.outbox")

LOG = logging.getLogger("server")
DISMISS_SOURCE = "/api/answer-dismiss"
RESTORE_SOURCE = "/api/answer-dismiss undo"


def _card_title(card):
    """The card's title, else the first line of its question."""
    title = card.get("title")
    if isinstance(title, str) and title.strip():
        return title
    return str(card.get("question") or "").split("\n")[0].strip()


def _recommends(card):
    recommend = card.get("recommend")
    return isinstance(recommend, str) and bool(recommend.strip())


def _dismiss_sentence(card):
    """The sentence the lead hears when the Owner does not answer a file question: the same words the card shows as
    「不回答」 (ui/src/cards/ask/AskCard.tsx)."""
    if _recommends(card):
        return f"「{_card_title(card)}」我不回答，请按你的建议办。"
    return f"「{_card_title(card)}」我不回答，请你自行决定。"


def _restore_sentence(card):
    """The sentence the lead hears when the Owner brings a dismissed file question back after its 「不回答」 went out
    (#1817). Only the backend writes it; the page shows it from the answer of /api/answer-dismiss."""
    if _recommends(card):
        return f"「{_card_title(card)}」我还是要回答，先别按建议办，等我的回答。"
    return f"「{_card_title(card)}」我还是要回答，先别定，等我的回答。"


class OwnerActions:
    def set_auto_notify(self, enabled):
        """The switch 异常自动转交领队; kept in the state file."""
        auto = self.auto_notify
        auto.enabled = enabled
        self._keep_auto_notify(auto)
        return {"enabled": enabled}


    def correct(self, ws, item_id, action):
        with self.lock:
            ok = self.tracker.correct(ws, item_id, action, time.time())
            if ok:
                store.state.save_tracker(self.tracker)
                if self.snap:
                    rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
                    self.board = board.build_board(self.snap, self.tracker, time.time(), self.facts, running_brief=rb, available_models=self.cached_models,
                                                  machines=self.machines_snapshot())
        return ok


    def mark_seen(self, pane):
        with self.lock:
            if not isinstance(pane, str) or pane not in self.tracker.panes:
                raise KeyError("no such pane")
            now = time.time()
            self.tracker.mark_pane_seen(pane, now)
            store.state.save_tracker(self.tracker)
            if self.snap:
                rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
                self.board = board.build_board(
                    self.snap,
                    self.tracker,
                    now,
                    self.facts or NO_FACTS,
                    running_brief=rb,
                    available_models=self.cached_models,
                    machines=self.machines_snapshot(),
                )
                self.updated_at = now
        return {"ok": True}


    def answer_dismiss(self, body):
        """Hide one ask, or bring it back. A conversation ask is hidden without anything sent to the lead. A file
        question's 「不回答」 also tells the lead one sentence through the outbox (#1464): it is typed after its withdraw
        window, and an undo inside that window takes it back. An undo after the window tells the lead the Owner answers
        after all (#1817); a dismissal inside that sentence's window takes it back instead of saying 「不回答」 again.
        The answer says whether this call queued a sentence for the lead (`told_lead`), with its text and window."""
        with self.lock:
            pane = body.get("pane")
            answer_id = body.get("ask_id")
            undo = body.get("undo", False)
            if not isinstance(pane, str) or not isinstance(answer_id, str) or not isinstance(undo, bool):
                raise ValueError("pane, ask_id 和 undo 格式不正确")
            project = next(
                (
                    p for p in (self.board or {}).get("projects", [])
                    if (p.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            if project is None:
                raise AnswerNotFound("问题不存在")
            ws = project["id"]
            dismissed = self.tracker.lead_dismissed.get(ws) or {}
            is_file = answer_id.startswith("file:")
            told = None  # the outbox item this call queued for the lead
            if undo:
                if answer_id not in dismissed:
                    raise AnswerNotFound("问题不存在")
                entry = dismissed[answer_id]
                if is_file and self._withdraw_sentence(ws, answer_id, DISMISS_SOURCE) is None:
                    # 「不回答」 reached the lead, or is being typed: tell them the Owner answers after all
                    card = self._dismissable_ask(project, pane, ws, answer_id) or entry
                    told = outbox.put_item({
                        "project": ws, "pane": pane, "kind": "answer", "text": _restore_sentence(card),
                        "question_id": answer_id, "source": RESTORE_SOURCE, "payload": {"dismissed": entry},
                    })
                self.tracker.lead_dismissed[ws].pop(answer_id, None)
                if not self.tracker.lead_dismissed[ws]:
                    self.tracker.lead_dismissed.pop(ws, None)
                reopen_dismissed_ask(self.tracker, ws, answer_id)
            else:
                if is_file and answer_id in dismissed:
                    # already hidden: its sentence went out with the first dismissal, a repeat changes nothing
                    return {"ok": True, "told_lead": False}
                restored = self._withdraw_sentence(ws, answer_id, RESTORE_SOURCE) if is_file else None
                if restored is not None:
                    # the restore sentence was taken back unheard: the question is dismissed as it was before
                    entry = (restored.get("payload") or {}).get("dismissed")
                    if not isinstance(entry, dict):
                        entry = {"question": "", "from_at": "", "at": datetime.now(timezone.utc).isoformat()}
                    self.tracker.lead_dismissed.setdefault(ws, {})[answer_id] = entry
                else:
                    ask = self._dismissable_ask(project, pane, ws, answer_id)
                    if ask is None:
                        raise AnswerNotFound("问题不存在")
                    self.tracker.lead_dismissed.setdefault(ws, {})[answer_id] = {
                        "question": str(ask.get("question") or ""),
                        "from_at": str(ask.get("from_at") or ""),
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                    if is_file:
                        told = outbox.put_item({
                            "project": ws, "pane": pane, "kind": "answer", "text": _dismiss_sentence(ask),
                            "question_id": answer_id, "source": DISMISS_SOURCE,
                        })
            store.state.save_tracker(self.tracker)
            if self.snap:
                rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
                self.board = board.build_board(
                    self.snap,
                    self.tracker,
                    time.time(),
                    self.facts or NO_FACTS,
                    running_brief=rb,
                    available_models=self.cached_models,
                    machines=self.machines_snapshot(),
                )
                self.updated_at = time.time()
            if told is None:
                return {"ok": True, "told_lead": False}
            out = {"ok": True, "told_lead": True, "text": told["text"]}
            window_until = outbox.public(told).get("window_until")
            if window_until:
                out["window_until"] = window_until
            return out


    def _dismissable_ask(self, project, pane, ws, answer_id):
        """The open card a dismissal names: from the report, or, for a file question, from the lead's questions.json
        (#1464: a file card the report does not list must not be refused as 「问题不存在」)."""
        report_asks = ((project.get("lead") or {}).get("report") or {}).get("asks") or []
        ask = next(
            (
                item for item in report_asks
                if isinstance(item, dict)
                and item.get("ask_id") == answer_id
                and not item.get("answered")
                and not item.get("awaiting_confirm")
            ),
            None,
        )
        if ask is None and answer_id.startswith("file:"):
            found = ((self.facts or {}).get("lead_questions") or {}).get(ws)
            ask = next(
                (card for card in file_answer_cards(found, pane) or [] if card.get("ask_id") == answer_id),
                None,
            )
        return ask


    def _withdraw_sentence(self, ws, answer_id, source):
        """Take back the dismissal or restore sentence of a file question while its withdraw window is open. Returns
        the withdrawn item, or None when there was none to take back (once it is being typed the lead has heard it)."""
        for item in outbox.list_items(ws, ("withdraw_window",)):
            if item.get("question_id") == answer_id and item.get("source") == source:
                try:
                    return outbox.withdraw(item["id"])
                except HeldGone:
                    pass
        return None


    def retry_brief(self, pane):
        """Queue one lead's brief for immediate regeneration."""
        if not isinstance(pane, str) or not pane:
            raise ValueError("pane required")
        with self.lock:
            project = next(
                (
                    p for p in (self.board or {}).get("projects", [])
                    if (p.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            entry = self.tracker.lead_reports.get(project.get("id")) if project else None
            if not project or not isinstance(entry, dict) or entry.get("pane") != pane:
                raise AnswerConflict("简报不可重试")
            since = datetime.now(timezone.utc).isoformat()
            entry["attempt_at"] = None
            entry["error"] = None
            entry["retry_at"] = since
            store.state.save_tracker(self.tracker)
            rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
            if self.snap:
                self.board = board.build_board(
                    self.snap,
                    self.tracker,
                    time.time(),
                    self.facts or NO_FACTS,
                    running_brief=rb,
                    available_models=self.cached_models,
                    machines=self.machines_snapshot(),
                )
                self.updated_at = time.time()
            return {"since": since}


    task = correct
