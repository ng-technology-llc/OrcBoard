"""Action error definitions."""


class AnswerConflict(RuntimeError):
    pass


class AnswerStale(RuntimeError):
    pass


class AnswerNotFound(RuntimeError):
    pass


class SendRefused(RuntimeError):
    """The board may not type into this pane (#459). The message says why, in words the page can show."""


class HeldGone(RuntimeError):
    """The held message is no longer there to change: it was sent, is being sent, or was withdrawn (#596)."""

_exported = (AnswerConflict, AnswerStale, AnswerNotFound, SendRefused, HeldGone)
