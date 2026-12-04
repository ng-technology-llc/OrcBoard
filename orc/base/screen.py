"""底座：认屏幕上的固定画面。"""

import hashlib
import re

TRUST_FOLDER_PROMPT = re.compile(
    r"\b(?:trust this folder|trust the contents of this project)\b",
    re.IGNORECASE,
)
TRUST_FOLDER_CHOICE = re.compile(
    r"\btrust and continue\b|\byes, i trust this folder\b",
    re.IGNORECASE,
)
# Status-bar fields that tick without the conversation changing (issue #658).
STATUS_BAR_COUNTDOWN_PATTERN = re.compile(
    r"\bin \d+d \d+h\b|\bin \d+h \d+m\b|\bin \d+[dhms]\b"
)
STATUS_BAR_RESET_PATTERN = re.compile(r"\breset(?:s)? at [^()\n]*")
STATUS_BAR_CTX_PATTERN = re.compile(r"\bctx\b[^\n%]*%")


def find_trust_folder_dialog(pane_text: str) -> bool:
    return bool(
        TRUST_FOLDER_PROMPT.search(pane_text)
        and TRUST_FOLDER_CHOICE.search(pane_text)
    )


def screen_fingerprint(text: str) -> str:
    """sha256 of a pane's text with the status-bar countdown, reset and ctx values removed.

    A screen whose only change is the status bar ticking keeps its fingerprint, so an
    idle worker is not reported again each hour. Screens without those fields hash
    exactly as the raw text does. watch.py and audit.py both use this one function.
    """
    normalized = []
    for line in text.split("\n"):
        line = STATUS_BAR_CTX_PATTERN.sub("ctx", line)
        line = STATUS_BAR_COUNTDOWN_PATTERN.sub("", line)
        line = STATUS_BAR_RESET_PATTERN.sub("", line)
        normalized.append(line)
    return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()
