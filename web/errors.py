"""HTTP error mapping for orcboard actions (#853 / #863)."""

from act.errors import AnswerConflict, AnswerNotFound, AnswerStale, HeldGone, SendRefused
import infer
from orc.base.terminal import TerminalError
import pastes
import readonly


def map_action_exception(exc: Exception) -> tuple[int, dict]:
    """把后台动作异常映射为 (HTTP 状态码, {"error": str, "code": str})。

    保持原有的错误说明文字不变（不变式），同时补充机器可读的标准 code。
    """
    if isinstance(exc, pastes.PasteError):
        return exc.status, {
            "error": infer.redact(str(exc))[:60],
            "code": "ServerError" if exc.status >= 500 else "BadRequest",
        }
    if isinstance(exc, AnswerConflict):
        return 409, {
            "error": "问题已更新",
            "code": "AnswerConflict",
        }
    if isinstance(exc, AnswerStale):
        return 409, {
            "error": infer.redact(str(exc))[:60],
            "code": "AnswerStale",
        }
    if isinstance(exc, HeldGone):
        return 409, {
            "error": str(exc),
            "code": "HeldGone",
        }
    if isinstance(exc, AnswerNotFound):
        return 404, {
            "error": infer.redact(str(exc))[:60],
            "code": "NotFound",
        }
    if isinstance(exc, KeyError):
        msg = str(exc.args[0] if exc.args else exc)
        return 404, {
            "error": infer.redact(msg)[:60],
            "code": "NotFound",
        }
    if isinstance(exc, SendRefused):
        return 403, {
            "error": str(exc),
            "code": "SendRefused",
        }
    if isinstance(exc, readonly.ReadOnlyRefused) or (
        isinstance(exc, TerminalError) and exc.kind == "readonly"
    ):
        return 403, {
            "error": "只读实例，不做任何动作",
            "code": "ReadOnly",
        }
    if isinstance(exc, (ValueError, TerminalError)):
        return 400, {
            "error": infer.redact(str(exc))[:60],
            "code": "BadRequest",
        }
    return 500, {
        "error": infer.redact(str(exc))[:60],
        "code": "ServerError",
    }
