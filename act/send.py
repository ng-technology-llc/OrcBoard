"""Actions that send input or text to tmux/herdr panes."""

import hashlib
import logging
import secrets
import time
from datetime import datetime, timezone

from act import answer_remote, outbox, sendlog, verify
from act.errors import AnswerConflict, AnswerStale, HeldGone, SendRefused
from common.remote_ids import REMOTE_PANE_ID
from common.timefmt import _parse_ts
from domain.ask_cards import file_answer_cards, resolve_lead_dialog
from domain.asks import ask_id, request_recommendation
from domain import question_text
from domain.remote import outbox_project, send_refusal
import infer
from orc.base import terminal
from orc.base.terminal import TerminalError
import lead_questions
import screen_dialog
import store.state

LOG = logging.getLogger("server")

OLD_CHAT_OPENING = "【看板 · 单聊】"  # copy-ok: 旧的发给领队的开头，不显示在界面上

HELD_MAX = outbox.HELD_MAX  # messages held for one lead at most

DECLINE_TEXT = {  # what the lead reads as the tool result when the Owner does not answer a hook question on its card
    "chat": "Owner 没有在这张卡上作答，要在对话里直接回复你。请等 Owner 的下一条消息，不要重复提问。",
    "skip": "Owner 选择跳过这道题。请不要再追问，按你自己的判断继续，并说明你的假设。",
}

RECOMMEND_REPLY = "请按 grilling 格式重问这道题，给推荐答案和理由。"

MAX_BATCH_ANSWERS = 50



def _reopened(remembered, ask):
    """A file card answered before that waits for the Owner again: rewritten (#595) or the lead spoke (#692)."""
    return lead_questions.answer_outdated(remembered, ask) or bool((ask or {}).get("reasked"))



def _answer_label(ask, number):
    """Name a question in an error: its Qn and title when it has them, else its position."""
    question_number = str(ask.get("q") or "").strip() or f"第 {number} 题"
    title = str(ask.get("title") or ask.get("question") or "").strip()
    return f"{question_number}「{title}」"



def type_text(pane, text):
    """Type one message into the pane's prompt. The outbox calls this; no other module may call Herdr's prompt."""
    sendlog.prompt(pane, text)



def press_key(pane, key):
    """Press one digit key in the pane. The outbox calls this; no other module may call Herdr's send_keys."""
    sendlog.send_keys(pane, key)



def press_escape(pane):
    """Press Esc in the pane for bottom usage-limit dialogs. The outbox calls this; no other module may call Herdr's send_keys."""
    sendlog.send_keys(pane, "esc")



class SendActions:
    def reply(self, body):
        """Send a normal Owner message and keep an explicit ``回答「Q」`` as an answer.

        Only a pane that the current snapshot lists as an agent gets text (#459): the lead, or a worker the page shows.
        A remote agent gets it while its machine is online and lists it (#2617): typed here too, in the request thread,
        and a failure's screen tail is read through that machine's Herdr.
        The message goes through the outbox at once (it does not wait for a free lead or a window); a refusal that
        certainly typed nothing is raised, any other outcome stays in the item.
        """
        pane = body.get("pane")
        text = body.get("text")
        reader = None  # a local reply reads no screen tail (unchanged); a remote one does
        with self.lock:
            if isinstance(pane, str) and REMOTE_PANE_ID.match(pane):
                refused = send_refusal(pane, self.machines_snapshot())
                project, reader = outbox_project(pane, self.board), sendlog.read_screen
            else:
                snap = self.snap or {}
                agent = next((a for a in snap.get("agents", []) if a.get("pane_id") == pane), None)
                pane_listed = any(p.get("pane_id") == pane for p in snap.get("panes", []))
                refused = None if agent else "这个窗格不是 agent，不能发话" if pane_listed else "这个窗格不在当前快照里，等一轮刷新后再试"
                project = (agent or {}).get("workspace_id", "")
        if refused:
            raise SendRefused(refused)
        try:
            item = outbox.send_now(
                {
                    "id": body.get("item_id") if isinstance(body.get("item_id"), str) and body.get("item_id") else None,
                    "project": project, "pane": pane, "kind": "chat",
                    "text": text, "source": "/api/reply",
                },
                poller=self,
                reader=reader,
            )
        except TerminalError as e:  # the web layer answers 400 for a ValueError; same status and words for the page
            raise ValueError(str(e)) from e
        if (item or {}).get("status") != "delivered":
            return
        explicit = question_text._OWNER_ANSWER.match(str(text or ""))
        if not explicit:
            return
        with self.lock:
            project = next(
                (
                    item for item in (self.board or {}).get("projects", [])
                    if (item.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            if not project:
                return
            if self.tracker.record_answered(
                project["id"],
                explicit.group("question"),
                explicit.group("answer"),
                datetime.now(timezone.utc).isoformat(),
            ):
                store.state.save_tracker(self.tracker)


    def _held_state(self):
        """Per-project timing the outbox keeps while it waits for a lead to be free: {"idle_since": {project: when}}."""
        if not hasattr(self, "_held_runtime"):
            self._held_runtime = {"idle_since": {}}
        return self._held_runtime


    def held_view(self, ws, now=None):
        """What /api/board says about one project's outbox (lead.held); None when there is nothing to say."""
        return outbox.held_view(ws, now)


    def compose_hold(self, body):
        """add / edit / withdraw one held chat message. Types nothing: the outbox does that on a later round."""
        pane = body.get("pane")
        op = body.get("op")
        if not isinstance(pane, str) or not pane.strip():
            raise ValueError("缺少窗格")
        if op not in ("add", "edit", "withdraw"):
            raise ValueError("未知操作")
        text = body.get("text")
        if op in ("add", "edit"):
            if not isinstance(text, str) or not text.strip():
                raise ValueError("没有内容")
            text = text.strip()
            if text.startswith(OLD_CHAT_OPENING):
                text = text[len(OLD_CHAT_OPENING):].strip()
            if len(text) > sendlog.MAX_PROMPT:
                raise ValueError(f"超过 {sendlog.MAX_PROMPT} 字，未截断")
        with self.lock:
            snap = self.snap or {}
            agent = next((a for a in snap.get("agents", []) if a.get("pane_id") == pane), None)
            pane_listed = any(p.get("pane_id") == pane for p in snap.get("panes", []))
            if agent is None:
                raise SendRefused("这个窗格不是 agent，不能发话" if pane_listed else "这个窗格不在当前快照里，等一轮刷新后再试")
            project = next(
                (p for p in (self.board or {}).get("projects", [])
                 if (p.get("lead") or {}).get("pane") == pane),  # copy-ok: 接口字段
                None,
            )
            if not project:
                raise SendRefused("只有领队的消息由看板代收")
            ws = project.get("id") or agent.get("workspace_id") or ""
        if op == "add":
            waiting = [
                i for i in outbox.list_items(ws, ("held_for_idle",)) if i["kind"] == "chat"
            ]
            item_id = body.get("id") if isinstance(body.get("id"), str) and body.get("id") else None
            if len(waiting) >= HELD_MAX and not (item_id and outbox.get_item(item_id)):
                raise ValueError(f"已有 {HELD_MAX} 条待送达，先等它们送达")
            outbox.put_item(
                {"id": item_id, "project": ws, "pane": pane, "kind": "chat", "text": text, "source": "/api/compose/hold"},
                status="held_for_idle",
            )
        else:
            item_id = body.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise HeldGone("这条已送达或已撤回")
            if op == "edit":
                outbox.edit(item_id, text)
            else:
                outbox.withdraw(item_id, poller=self)
        return {"held": self.held_view(ws)}


    def compose_undo(self, body):
        """Take back an answer or a key press inside its window (#872)."""
        item_id = body.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("缺少条目编号")
        item = outbox.withdraw(item_id, poller=self)
        return {"held": self.held_view(item["project"])}


    def outbox_action(self, action, body):
        """The Owner's three moves on an uncertain or undelivered message: retry, confirm, abandon (#872)."""
        item_id = body.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("缺少条目编号")
        before = outbox.get_item(item_id)
        item = {"retry": outbox.retry, "confirm": outbox.confirm, "abandon": outbox.abandon}[action](item_id, poller=self)
        if action == "retry" and before and before["status"] == "undelivered" and before["kind"] == "answer":
            self._remember_payload(item)  # its question was opened again when it did not arrive; the new send holds it
        return {"held": self.held_view(item["project"])}


    def _remember_payload(self, item):
        """Count an answer item's questions as answered again (a retry of one that had not been delivered)."""
        at = datetime.now(timezone.utc).isoformat()
        with self.lock:
            for entry in (item.get("payload") or {}).get("answers") or []:
                self._remember_answer(item["project"], entry["ask_id"], entry["ask"], entry["record"], entry["reply"], at)
            store.state.save_tracker(self.tracker)
            self._rebuild_board()


    def _deliver_held(self, snap, now):
        """One round of the outbox: windows, retries, verifying, releasing. Runs outside the lock: a send calls Herdr."""
        outbox.tick(self, now)


    def _outbox_ended(self, item):
        """An answer ended without being typed (taken back, dropped, not delivered): its question is open again, as if
        it had not been answered. Until then the question counts as answered, so it is not asked twice (E.9)."""
        answers = (item.get("payload") or {}).get("answers")
        if item.get("kind") != "answer" or not answers:
            return
        ws = item["project"]
        with self.lock:
            for entry in answers:
                (self.tracker.lead_answers.get(ws) or {}).pop(entry["ask_id"], None)
                records = self.tracker.lead_answered.get(ws)
                if isinstance(records, list):
                    records[:] = [r for r in records if not (isinstance(r, dict) and r.get("ask_id") == entry["ask_id"])]
            for entry in answers:
                self._reopen_answered_card(ws, entry["ask_id"])
            for table in (self.tracker.lead_answers, self.tracker.lead_answered):
                if not table.get(ws):
                    table.pop(ws, None)  # nothing left for this project: as if it had never been answered
            store.state.save_tracker(self.tracker)
            self._rebuild_board()


    def _reopen_answered_card(self, ws, answer_id):
        """Write the card of a question back that the board cleared as answered (the same way an undone dismissal
        writes it back), and take its "answered" line out of the recently-cleared log. Call with the lock held."""
        for record in (self.tracker.lead_ask_records.get(ws) or {}).values():
            cleared = record.get("cleared") or {}
            if cleared.get("reason") == "answered" and ask_id(record["ask"]) == answer_id:
                record["cleared"] = None
                log = self.tracker.lead_ask_cleared.get(ws) or []
                question = str(record["ask"].get("question") or "")
                for at in range(len(log) - 1, -1, -1):
                    if log[at].get("reason") == "answered" and log[at].get("question") == question:
                        del log[at]
                        break


    def _answer_item(self, ws, pane, text, answers, body, ask_at):
        """Put the answer in the outbox, inside its withdraw window; nothing is typed yet. The question counts as
        answered from now (it leaves 待你回答), and is opened again if the answer ends without being typed. Call with the
        lock held. A page that sends the same item number again changes nothing."""
        item_id = body.get("item_id") if isinstance(body.get("item_id"), str) and body.get("item_id") else None
        if item_id and outbox.get_item(item_id):
            return
        kept = [{**entry, "ask": self._ask_snapshot(entry["ask"])} for entry in answers]  # what a retry needs, as JSON
        outbox.put_item(
            {
                "id": item_id, "project": ws, "pane": pane, "kind": "answer", "text": text,
                "question_id": answers[0]["ask_id"], "payload": {"answers": kept}, "source": "/api/answer",
            },
        )
        for entry in answers:
            self._remember_answer(ws, entry["ask_id"], entry["ask"], entry["record"], entry["reply"], ask_at)
        store.state.save_tracker(self.tracker)
        self._rebuild_board()


    @staticmethod
    def _ask_snapshot(ask):
        """The parts of an ask that remembering its answer needs, as plain JSON for the outbox row."""
        return {
            "question": str(ask.get("question") or ""),
            "from_at": str(ask.get("from_at") or ""),
            "fingerprint": str(ask.get("fingerprint") or ""),
            "options": [{"label": str((o or {}).get("label") or "")} for o in (ask.get("options") or []) if isinstance(o, dict)],
        }


    @staticmethod
    def _seen_item(body):
        """A page that lost its connection sends the same item number again: the outbox has it already, nothing more
        happens and the reply is the same as the first time."""
        item_id = body.get("item_id")
        return isinstance(item_id, str) and bool(item_id) and outbox.get_item(item_id) is not None


    def answer(self, body):
        """Put one answer selected in the page in the outbox (it is typed after its 5-second window) and count the
        question as answered from now on."""
        if self._seen_item(body):
            return
        if isinstance(body.get("answers"), list):
            return self._answer_batch(body)
        with self.lock:
            now = time.time()
            self.tracker.prune_lead_answers(now)
            self.tracker.prune_lead_answered(now)
            pane = body.get("pane")
            answer_id = body.get("ask_id")
            if not isinstance(answer_id, str):
                raise AnswerConflict("问题已更新")
            project = next(
                (
                    p for p in (self.board or {}).get("projects", [])
                    if (p.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            if project is None or not (project.get("lead") or {}).get("report"):
                raise AnswerConflict("问题已更新")

            ws = project["id"]
            if not self._answerable_with_file(ws, pane, answer_id):
                raise AnswerConflict("问题已更新")
            remembered = (self.tracker.lead_answers.get(ws) or {}).get(answer_id)
            replacing = body.get("replace") is True and answer_id.startswith("file:")
            ask = next(
                (
                    item for item in project["lead"]["report"].get("asks", [])
                    if isinstance(item, dict) and item.get("ask_id") == answer_id and not item.get("answered")
                ),
                None,
            )
            if remembered and not replacing and not _reopened(remembered, ask):
                raise AnswerConflict("问题已更新")
            if self._answer_is_stale(pane, ws, answer_id):
                raise AnswerStale("这道题已经过时")
            if ask is None:
                raise AnswerConflict("问题已更新")

            question = str(ask.get("question") or "").strip()
            record, reply = self._answer_reply(ask, body)
            if not question or not reply:
                raise AnswerConflict("问题已更新")
            if (
                "text" in body
                and not str(ask.get("recommend") or "").strip()
                and reply == RECOMMEND_REPLY
            ):
                line = request_recommendation(ask)
            else:
                line = self._answer_line(ask, question, reply)
            self._answer_item(
                ws, pane, line,
                [{"ask_id": answer_id, "ask": ask, "record": record, "reply": reply}],
                body, datetime.now(timezone.utc).isoformat(),
            )


    def _answer_batch(self, body):
        """Send every answer of one lead round as one prompt, one line per question.

        Nothing is sent unless every answer checks out; a bad answer's error names its question.
        """
        items = body.get("answers")
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_ANSWERS:
            raise ValueError(f"answers 必须是 1 到 {MAX_BATCH_ANSWERS} 项的列表")
        if not all(isinstance(item, dict) for item in items):
            raise ValueError("answers 的每一项必须是对象")
        with self.lock:
            now = time.time()
            self.tracker.prune_lead_answers(now)
            self.tracker.prune_lead_answered(now)
            pane = body.get("pane")
            project = next(
                (
                    p for p in (self.board or {}).get("projects", [])
                    if (p.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            if project is None or not (project.get("lead") or {}).get("report"):
                raise AnswerConflict("问题已更新")

            ws = project["id"]
            answered = self.tracker.lead_answers.get(ws) or {}
            lines = []
            records = []
            seen = set()
            for number, item in enumerate(items, 1):
                answer_id = item.get("ask_id")
                replacing = (
                    item.get("replace") is True
                    and isinstance(answer_id, str)
                    and answer_id.startswith("file:")
                )
                ask = next(
                    (
                        listed for listed in project["lead"]["report"].get("asks", [])
                        if isinstance(listed, dict) and listed.get("ask_id") == answer_id and not listed.get("answered")
                    ),
                    None,
                ) if isinstance(answer_id, str) else None
                if (
                    not isinstance(answer_id, str)
                    or answer_id in seen
                    or not self._answerable_with_file(ws, pane, answer_id)
                    or (
                        answered.get(answer_id)
                        and not replacing
                        and not _reopened(answered.get(answer_id), ask)
                    )
                ):
                    raise AnswerConflict("问题已更新")
                seen.add(answer_id)
                if ask is None:
                    raise AnswerConflict("问题已更新")
                label = _answer_label(ask, number)
                try:
                    record, reply = self._answer_reply(ask, item)
                except ValueError as e:
                    raise ValueError(f"{label}：{e}") from None
                question = str(ask.get("question") or "").strip()
                if not question or not reply:
                    raise AnswerConflict("问题已更新")
                if self._answer_is_stale(pane, ws, answer_id):
                    raise AnswerStale(f"{label}已经过时")
                lines.append(self._answer_line(ask, question, reply))
                records.append((answer_id, ask, record, reply))

            self._answer_item(
                ws, pane, "\n".join(lines),
                [
                    {"ask_id": answer_id, "ask": ask, "record": record, "reply": reply}
                    for answer_id, ask, record, reply in records
                ],
                body, datetime.now(timezone.utc).isoformat(),
            )


    def _answerable_with_file(self, ws, pane, answer_id):
        """#681: while this lead's questions.json is in use, only its questions (`file:<id>`) take an answer.

        A card guessed from the lead's words never reaches the lead then, even if a page still shows one.
        """
        found = ((self.facts or {}).get("lead_questions") or {}).get(ws)
        if file_answer_cards(found, pane) is None:
            return True
        return str(answer_id).startswith("file:")


    def _answer_reply(self, ask, body):
        """Check one answer body against its ask; return the record to keep and the reply text."""
        kind = ask.get("kind") if ask.get("kind") in ("choice", "task", "input") else "choice"
        if kind in ("choice", "task"):
            if "text" in body and "option" not in body:
                return self._answer_text(ask, body.get("text"))
            option = body.get("option")
            options = ask.get("options")
            if (
                isinstance(option, bool)
                or not isinstance(option, int)
                or not isinstance(options, list)
                or not 0 <= option < len(options)
                or not isinstance(options[option], dict)
            ):
                raise ValueError("option 超出范围")
            reply = lead_questions.option_send_text(
                str(options[option].get("reply") or "").strip(), ask,
            )
            if not reply:
                raise ValueError("这个选项需要自己写回答")
            if "text" in body:
                # #1769: an option with a supplement. The record keeps the option (so the card counts as answered);
                # the lead reads the text, which the card writes as 「<option reply>。补充：<supplement>」.
                return {"option": option}, self._option_supplement(ask, options[option], reply, body.get("text"))
            return {"option": option}, reply
        if "option" in body:
            raise ValueError("input 问题不接受 option")
        return self._answer_text(ask, body.get("text"))


    def _answer_text(self, ask, value):
        """Owner-written text. A lone ok-word uses the recommended option when there is one."""
        if not isinstance(value, str):
            raise ValueError("text 必须是字符串")
        reply = value.strip()
        if not reply or len(reply) > 2000:
            raise ValueError("text 不能为空且不能超过 2000 字")
        reply = lead_questions.option_send_text(self._expand_bare_ok(ask, reply), ask)
        return {"text": reply}, reply


    def _option_supplement(self, ask, option, reply, value):
        """The text sent for an option plus the Owner's supplement; the option is prefixed when the text lacks it."""
        if not isinstance(value, str):
            raise ValueError("text 必须是字符串")
        text = value.strip()
        if not text or len(text) > 2000:
            raise ValueError("text 不能为空且不能超过 2000 字")
        raw = str(option.get("reply") or "").strip()
        if raw in text or reply in text:
            return text
        return f"{reply}。补充：{text}"


    def _expand_bare_ok(self, ask, reply):
        """Send the recommended option when the text is only an ok-word and the question has one."""
        if lead_questions.bare_ok(reply) is None:
            return reply
        recommended = ask.get("recommended")
        options = ask.get("options")
        if isinstance(recommended, bool) or not isinstance(recommended, int):
            return reply
        if not isinstance(options, list) or not 0 <= recommended < len(options):
            return reply
        option = options[recommended]
        if not isinstance(option, dict):
            return reply
        suggested = str(option.get("reply") or "").strip()
        return suggested or reply


    def _answer_line(self, ask, question, reply):
        """The one line the lead reads for an answer: numbered when the question has a number."""
        number = str(ask.get("q") or "").strip()
        title = str(ask.get("title") or "").strip()
        if number and title:
            return f"回答 {number}「{title}」：{reply}"
        return f"回答「{question}」：{reply}"


    def _remember_answer(self, ws, answer_id, ask, record, reply, at):
        """Keep the answer as answered for this ask and for the answered list."""
        question = str(ask.get("question") or "").strip()
        record["at"] = at
        record["question"] = question
        record["from_at"] = str(ask.get("from_at") or "")
        # #595: the question as it was answered; a later rewrite by the lead opens the card again.
        if ask.get("fingerprint"):
            record["fingerprint"] = str(ask["fingerprint"])
        self.tracker.lead_answers.setdefault(ws, {})[answer_id] = record
        answered_text = (
            reply
            if "text" in record
            else str((ask.get("options") or [])[record["option"]].get("label") or reply)
        )
        record["answer"] = answered_text
        record["reply"] = reply
        self.tracker.record_answered(ws, question, answered_text, at, ask_id=answer_id)


    def _answer_is_stale(self, pane, ws, answer_id):
        """Whether this ask was superseded by a newer lead message or any Owner message."""
        # A file card stays until the file marks it answered. Its id is not in the transcript,
        # and its asked_at is older than the Owner's last message, so the transcript rules do not apply.
        if str(answer_id).startswith("file:"):
            return False
        fresh = self._fresh_lead_state(pane)
        if fresh and fresh["fixed"] and not any(
            ask_id(item) == answer_id
            for item in fresh["asks"]
            if isinstance(item, dict)
        ):
            return True
        project = next(
            (
                item for item in (self.board or {}).get("projects", [])
                if (item.get("lead") or {}).get("pane") == pane
            ),
            None,
        )
        report = ((project or {}).get("lead") or {}).get("report") or {}
        stored_report = (self.tracker.lead_reports.get(ws) or {}).get("report") or {}
        candidates = [
            *(fresh or {}).get("asks", []),
            *(report.get("asks") or []),
            *(stored_report.get("asks") or []),
        ]
        ask = next(
            (
                item for item in candidates
                if isinstance(item, dict) and ask_id(item) == answer_id
            ),
            None,
        )
        if ask and ask.get("q"):
            same_round = [
                item for item in candidates
                if isinstance(item, dict)
                and str(item.get("from_at") or "") == str(ask.get("from_at") or "")
            ]
            answered = self.tracker.lead_answers.get(ws) or {}
            if same_round and not answered.get(answer_id):
                return False
        owner_times = [_parse_ts((fresh or {}).get("latest_owner_at"))]
        owner_times.append(
            _parse_ts(
                (((self.facts or {}).get("leads") or {}).get(ws) or {}).get("last_you_at")
            )
        )
        owner_times.extend(
            _parse_ts(record.get("at"))
            for record in (self.tracker.lead_answers.get(ws) or {}).values()
            if isinstance(record, dict)
        )
        latest_owner = max((ts for ts in owner_times if ts is not None), default=None)
        if not (fresh and fresh["fixed"]):
            # A free-form lead message keeps its brief cards; only an Owner message the brief
            # has not covered yet makes an answer stale (the same rule the board hides by).
            covered = _parse_ts(stored_report.get("covered_at"))
            return covered is not None and latest_owner is not None and latest_owner > covered
        ask_from = _parse_ts((ask or {}).get("from_at"))
        if ask_from is None:
            return False
        return latest_owner is not None and ask_from <= latest_owner


    def answer_dialog(self, body):
        """Select one AskUserQuestion option in the blocked lead's terminal (after the key's withdraw window); a remote
        pane id goes to act.answer_remote.answer_dialog (#2618)."""
        if self._seen_item(body):
            return
        if isinstance(body.get("tool_id"), str) and body["tool_id"].startswith("hook:"):
            return self._answer_hook_dialog(body)
        if isinstance(body.get("pane"), str) and REMOTE_PANE_ID.match(body["pane"]):
            return answer_remote.answer_dialog(self, body)
        with self.lock:
            pane = body.get("pane")
            tool_id = body.get("tool_id")
            project = next(
                (
                    p for p in (self.board or {}).get("projects", [])
                    if (p.get("lead") or {}).get("pane") == pane
                ),
                None,
            )
            ws = project.get("id") if project else None
            agent = next(
                (
                    a for a in (self.snap or {}).get("agents", [])
                    if a.get("pane_id") == pane and a.get("workspace_id") == ws
                ),
                None,
            )
            if not project or not agent:
                raise AnswerConflict("问题已更新")
            pending_tool = (((self.facts or {}).get("lead_turns") or {}).get(ws) or {}).get("pending_tool")
        fresh_screen = None
        fresh_tool = None
        screen_tool = isinstance(tool_id, str) and tool_id.startswith("screen:")
        if screen_tool:
            try:
                fresh_screen = screen_dialog.parse(terminal.read(pane, source="visible"))
            except TerminalError:
                fresh_screen = None
        else:
            # facts refreshes every WATCH_SECONDS; re-read now so a question the Owner
            # already answered in the terminal is not answered a second time.
            fresh_tool = self._current_pending_tool(agent)
        with self.lock:
            lead = (project or {}).get("lead") or {}
            dialog = (
                resolve_lead_dialog(
                    (agent or {}).get("agent_status"), pending_tool, fresh_screen,
                )
                if screen_tool
                else resolve_lead_dialog(
                    (agent or {}).get("agent_status"), fresh_tool, None,
                )
            ) or {}
            if (
                not project
                or lead.get("status") != "blocked"
                or agent.get("agent_status") != "blocked"
                or not isinstance(tool_id, str)
                or dialog.get("tool_id") != tool_id
            ):
                raise AnswerConflict("问题已更新")

            option = body.get("option")
            options = dialog.get("options")
            if (
                isinstance(option, bool)
                or not isinstance(option, int)
                or not isinstance(options, list)
                or not 0 <= option < len(options)
            ):
                raise ValueError("option 超出范围")
            item_id = body.get("item_id") if isinstance(body.get("item_id"), str) and body.get("item_id") else (
                self._dialog_item_id(pane, tool_id)
            )
            outbox.put_item(
                {
                    "id": item_id, "project": ws, "pane": pane, "kind": "dialog_key", "text": str(option + 1),
                    "question_id": tool_id, "source": "/api/answer-dialog",
                },
            )


    def _answer_hook_dialog(self, body):
        """The Owner's answer to a hook question (#1381): answers {question text: text} or a decline. It waits in the
        outbox for its withdraw window; after it, the answer goes into the question's registry and the hook hands it
        to Claude Code with its next heartbeat. Nothing is typed into the pane."""
        pane = body.get("pane")
        tool_id = body["tool_id"]
        ask_id = tool_id[len("hook:"):]
        with self.lock:
            now = time.time()
            project = next(
                (p for p in (self.board or {}).get("projects", []) if (p.get("lead") or {}).get("pane") == pane),
                None,
            )
            registry = getattr(self, "hook_asks", None)
            entry = registry.live(now).get(pane) if project and registry is not None else None
            if entry is None or entry.get("id") != ask_id:
                raise AnswerConflict("问题已更新")
            asked = [str(q.get("question") or "") for q in entry.get("questions") or [] if isinstance(q, dict)]
            answers, decline = body.get("answers"), body.get("decline")
            if body.get("option") is not None or (answers is None) == (decline is None):
                raise ValueError("钩子题只能给 answers 或 decline 其中一个")
            if answers is not None:
                if not isinstance(answers, dict) or not answers:
                    raise ValueError("answers 必须是 {题目原文: 答案} 的对象")
                for question, value in answers.items():
                    if question not in asked:
                        raise ValueError("answers 的键必须是这道题的题目原文")
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("answers 的值必须是非空字符串")
                payload = {"answers": dict(answers)}
                text = "；".join(f"{question}：{value}" for question, value in answers.items())
            else:
                if decline not in DECLINE_TEXT:
                    raise ValueError("decline 只能是 chat 或 skip")
                payload = {"decline": DECLINE_TEXT[decline], "choice": decline}
                text = {"chat": "不在卡上答，改用对话答复", "skip": "跳过这道题"}[decline]
            item_id = body.get("item_id") if isinstance(body.get("item_id"), str) and body.get("item_id") else (
                self._dialog_item_id(pane, tool_id)
            )
            known = outbox.get_item(item_id)
            if known is None and entry.get("answer") is not None:
                raise AnswerConflict("问题已更新")  # an answer was given to this question already and is on its way
            payload.update(ask_id=ask_id, questions=asked, marker=verify.start_marker({"pane": pane}, self))
            outbox.put_item(
                {
                    "id": item_id, "project": project["id"], "pane": pane, "kind": "dialog_answer", "text": text,
                    "question_id": tool_id, "source": "/api/answer-dialog", "payload": payload,
                },
            )


    @staticmethod
    def _dialog_item_id(pane, tool_id):
        """One click is one key press: while a key for this dialog is still on its way (in its window, waiting, being
        sent, waiting to retry, being checked) another click gets that same item, so it cannot press twice. Once
        that key has ended without pressing (taken back, dropped, not delivered, uncertain) or has been pressed and
        the dialog is still there, a new click is a new key press with its own item and its own window."""
        base = "dk-" + hashlib.sha1(f"{pane}\0{tool_id}".encode()).hexdigest()[:14]
        item_id, n = base, 1
        while True:
            found = outbox.get_item(item_id)
            if found is None or found["status"] in outbox.LIVE:
                return item_id
            n += 1
            item_id = f"{base}-{n}"


    def _current_pending_tool(self, agent):
        """The lead's pending tool as its transcript shows now. Runs outside the lock: it reads files.

        Returns None when the transcript cannot be found or read, so the caller refuses the answer.
        """
        inf = self.inferrer
        if not inf or not agent:
            return None
        try:
            path = inf.locator.find(agent)
            return inf.reader.pending_tool(path, agent.get("agent")) if path else None
        except Exception:
            return None

