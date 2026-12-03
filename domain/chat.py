"""Chat conversation exchange and fingerprint utilities."""

from __future__ import annotations

def same_lead_turn(first, second):
    """Whether two lead chat items were said in the same turn.

    The reader tags each item with its turn (``turn``); two event turns in a row share ``via == "event"``
    with nothing between them, so ``via`` alone cannot tell them apart (#2222). Items without ``turn``
    fall back to ``via``.
    """
    return first.get("turn") == second.get("turn") and first.get("via") == second.get("via")


def last_exchange(chat):
    """The latest message from you and the last lead reply of that turn."""
    items = [item for item in (chat or []) if isinstance(item, dict)]
    your_index = next(
        (index for index in range(len(items) - 1, -1, -1) if items[index].get("who") == "you"),
        None,
    )
    if your_index is None:
        return None
    your_message = items[your_index]
    first_lead = None
    lead_message = None
    for item in items[your_index + 1:]:
        if item.get("who") != "lead":
            if lead_message is not None:
                break
            continue
        if first_lead is None:
            first_lead = item
        elif not same_lead_turn(first_lead, item):
            break
        lead_message = item
    return {
        "you": {"text": your_message.get("text", ""), "at": your_message.get("at")},
        "lead": (
            {"text": lead_message.get("text", ""), "at": lead_message.get("at")}
            if lead_message is not None else None
        ),
    }


def latest_lead(chat):
    """The newest message spoken by the lead, even after the Owner's next message."""
    for item in reversed([item for item in (chat or []) if isinstance(item, dict)]):
        if item.get("who") == "lead" and isinstance(item.get("text"), str):
            return {"text": item["text"], "at": item.get("at")}
    return None


def chat_fingerprint(chat):
    """Identify a conversation by its latest message, independent of the read window."""
    items = [item for item in (chat or []) if isinstance(item, dict)]
    if not items:
        return (None, None)
    last = items[-1]
    return (last.get("at"), last.get("who"))


def fingerprint_at(fingerprint):
    """The last-message timestamp in either the current or legacy fingerprint format."""
    if isinstance(fingerprint, dict):
        return fingerprint.get("at")
    try:
        values = list(fingerprint)
    except TypeError:
        return None
    if len(values) >= 2 and isinstance(values[0], int) and not isinstance(values[0], bool):
        return values[1]
    return values[0] if values else None


def fingerprints_match(saved, current):
    """Compare fingerprints, accepting a legacy ``[count, at]`` when the last message time is unchanged."""
    if saved is None:
        return current is None
    try:
        saved_values = list(saved)
        current_values = list(current)
    except TypeError:
        return False
    if saved_values == current_values:
        return True
    saved_legacy = (
        len(saved_values) == 2
        and isinstance(saved_values[0], int)
        and not isinstance(saved_values[0], bool)
    )
    current_legacy = (
        len(current_values) == 2
        and isinstance(current_values[0], int)
        and not isinstance(current_values[0], bool)
    )
    if saved_legacy == current_legacy:
        return False
    saved_at = fingerprint_at(saved_values)
    current_at = fingerprint_at(current_values)
    return saved_at is not None and saved_at == current_at


TURN_USER_LIMIT = 1000
TURN_AGENT_LIMIT = 4000
