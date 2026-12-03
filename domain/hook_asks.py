"""答题钩子登记处（#1380）：Claude Code 原生提问卡（AskUserQuestion）经钩子登记到看板，看板画成卡。

只放纯逻辑。不读时钟、不做 IO：`now` 由调用方给（domain 层禁止 time.time）。登记处放在 Poller 里，
由 Poller 在锁下改、在锁下读。

接口见 docs/contract/hook-ask.md（T1 #1379 写）与 docs/contract/schemas/actions/hook-ask*.schema.json。
"""

# A hook beats about once a second; a question without a beat for this long no longer shows (#1380).
HEARTBEAT_TTL = 10
# A hook that took its answer leaves and never beats again. A beat this long after the hand-out can only come from a
# hook that did not get the reply (it timed out and retried every 5 s or so), so the same answer goes out again (#1381).
RESEND_AFTER = 4
# A question the lead cancelled (Esc) stays ended this long: the hook's last heartbeat may still be on its way (#1465).
CANCEL_MEMORY = 3600
CLOSE_REASONS = ("board", "terminal", "gone", "cancelled")
# A question the terminal answered first, whose owner answer was given up, stays on the board this long as a card that
# says so (#1449): the Owner sees the card collapse instead of vanishing. Same length as a finished outbox item's.
TERMINAL_LINGER_SECONDS = 120
MAX_QUESTIONS = 4


def _text(body, key, required=True):
    value = body.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{key} must be a non-empty string")
    return value


def checked_beat(body):
    """The beat body the hook sends, or ValueError. Only what the board reads is checked."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    ask_id = _text(body, "id")
    pane = _text(body, "pane")
    questions = body.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        raise ValueError("questions must be a list of 1 to 4 questions")
    for question in questions:
        if not isinstance(question, dict) or not str(question.get("question") or "").strip():
            raise ValueError("each question needs its question text")
    return {
        "id": ask_id,
        "pane": pane,
        "session_id": _text(body, "session_id", required=False),
        "cwd": _text(body, "cwd", required=False),
        "transcript_path": _text(body, "transcript_path", required=False),
        "questions": questions,
        "started_at": _text(body, "started_at", required=False),
    }


def checked_close(body):
    """(id, by) of a close body, or ValueError."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    by = body.get("by")
    if by not in CLOSE_REASONS:
        raise ValueError(f"by must be one of {CLOSE_REASONS}")
    return _text(body, "id"), by


class HookAsks:
    """The questions the hooks have registered, by question id. Not thread-safe: the caller holds the poller lock."""

    def __init__(self):
        self._by_id = {}
        self._cancelled = {}  # question id -> when the lead cancelled it (#1465)
        self._terminal = {}  # ask_id -> entry closed by the terminal after an answer was given up (#1449)

    def beat(self, body, now):
        """Register a question or beat it (a beat overwrites every field). Returns the answer once it is handed out."""
        if body["id"] in self._cancelled:
            return {}  # a late heartbeat of a cancelled question must not bring it back (#1465)
        entry = self._by_id.get(body["id"])
        if entry is None:
            entry = {"first_seen": now, "answer": None, "handed": False}
            self._by_id[body["id"]] = entry
        entry.update(body)
        entry["last_beat"] = now
        if entry["answer"] is None:
            return {}
        if entry["handed"] and now - entry["handed_at"] < RESEND_AFTER:
            return {}
        entry["handed"] = True
        entry["handed_at"] = now
        return dict(entry["answer"])

    def give_answer(self, ask_id, now, answers=None, decline=None, item_id=None):
        """Store the Owner's answer for the next beat; item_id is the outbox item that carries it (#1381). False when
        the question is not live any more or already holds an answer."""
        entry = self._by_id.get(ask_id)
        if entry is None or not self._is_live(entry, now) or entry["answer"] is not None:
            return False
        if answers is not None:
            entry["answer"] = {"answers": dict(answers)}
        elif decline is not None:
            entry["answer"] = {"decline": decline}
        else:
            return False
        entry["item_id"] = item_id
        return True

    def peek(self, ask_id, now):
        """A copy of the live question with this id, or None (not registered, or its heartbeat ran out)."""
        entry = self._by_id.get(ask_id)
        if entry is None or not self._is_live(entry, now):
            return None
        return dict(entry)

    def take_back_answer(self, ask_id, item_id):
        """Forget an answer nobody has taken yet (its item ended without being handed out). False when it was handed."""
        entry = self._by_id.get(ask_id)
        if entry is None or entry.get("item_id") != item_id or entry.get("handed"):
            return False
        entry["answer"] = None
        entry["item_id"] = None
        return True

    def handed_item(self, ask_id):
        """The outbox item whose answer the last beat of this question took, or None."""
        entry = self._by_id.get(ask_id)
        return entry.get("item_id") if entry and entry.get("handed") else None

    def close(self, ask_id, now=None, abandon_reason=None):
        """Forget a question. With abandon_reason (the terminal answered first, #1449) it is kept for the linger window."""
        entry = self._by_id.pop(ask_id, None)
        if entry is None:
            return False
        if abandon_reason and now is not None:
            self._terminal[ask_id] = {**entry, "abandon_reason": abandon_reason, "closed_at": now}
        return True

    def terminal_closed(self, now):
        """{pane: entry} for the questions the terminal answered first inside the linger window, newest per pane (#1449)."""
        for ask_id in [k for k, e in self._terminal.items() if now - e["closed_at"] > TERMINAL_LINGER_SECONDS]:
            del self._terminal[ask_id]
        by_pane = {}
        for entry in self._terminal.values():
            kept = by_pane.get(entry["pane"])
            if kept is None or entry["closed_at"] > kept["closed_at"]:
                by_pane[entry["pane"]] = entry
        return {pane: dict(entry) for pane, entry in by_pane.items()}

    def cancel(self, ask_id, now):
        """The lead cancelled the question (Esc): it ends now and a later beat with this id does not register it again.
        True when the question was registered."""
        for old in [k for k, at in self._cancelled.items() if now - at > CANCEL_MEMORY]:
            del self._cancelled[old]
        self._cancelled[ask_id] = now
        return self._by_id.pop(ask_id, None) is not None

    def is_cancelled(self, ask_id):
        return ask_id in self._cancelled

    def live(self, now):
        """{pane: entry} for the live questions; a pane shows the one registered most recently."""
        self._prune(now)
        by_pane = {}
        for entry in self._by_id.values():
            kept = by_pane.get(entry["pane"])
            if kept is None or entry["first_seen"] > kept["first_seen"]:
                by_pane[entry["pane"]] = entry
        return {pane: dict(entry) for pane, entry in by_pane.items()}

    def _prune(self, now):
        for ask_id in [k for k, e in self._by_id.items() if not self._is_live(e, now)]:
            del self._by_id[ask_id]

    @staticmethod
    def _is_live(entry, now):
        return now - entry["last_beat"] <= HEARTBEAT_TTL


def dialog_from_entry(entry):
    """The lead.dialog a registered question gives the board. The top level reads the first question (old readers)."""
    first = entry["questions"][0]
    options = []
    for raw in first.get("options") or []:
        if isinstance(raw, dict) and str(raw.get("label") or "").strip():
            options.append({
                "label": str(raw["label"]).strip(),
                "description": str(raw.get("description") or "").strip(),
            })
    return {
        "tool_id": f"hook:{entry['id']}",
        "question": str(first.get("question") or "").strip(),
        "options": options,
        "source": "hook",
        "questions": entry["questions"],
    }
