"""Answer an option dialog on a remote agent's screen (#2618)."""

from act import outbox
from act.errors import AnswerConflict
from domain.remote import agent_status as remote_agent_status, outbox_project
from orc.base import terminal
import screen_dialog


def answer_dialog(poller, body):
    """Select one option of the dialog on a remote agent's screen (#2618).

    As the local lead's: what is known is taken under the lock, the screen is read again outside it (through that
    machine's Herdr, at most 8 s, so /api/board does not wait), and the item is put under the lock. Its key is pressed
    after the withdraw window by the remote-send thread, which reads the screen once more first (outbox.send_remote).
    """
    pane = body["pane"]
    tool_id = body.get("tool_id")
    with poller.lock:
        status = remote_agent_status(pane, poller.machines_snapshot())
    if status != "blocked" or not isinstance(tool_id, str) or not tool_id.startswith("screen:"):
        raise AnswerConflict("问题已更新")
    try:
        dialog = screen_dialog.parse(terminal.read(pane, source="visible"))
    except Exception:  # an unreadable screen: the question cannot be checked
        dialog = None
    if not dialog or dialog.get("tool_id") != tool_id:
        raise AnswerConflict("问题已更新")
    with poller.lock:
        option = body.get("option")
        if isinstance(option, bool) or not isinstance(option, int) or not 0 <= option < len(dialog["options"]):
            raise ValueError("option 超出范围")
        item_id = body.get("item_id") if isinstance(body.get("item_id"), str) and body.get("item_id") else (
            poller._dialog_item_id(pane, tool_id)
        )
        outbox.put_item(
            {
                "id": item_id, "project": outbox_project(pane, poller.board), "pane": pane, "kind": "dialog_key",
                "text": str(option + 1), "question_id": tool_id, "source": "/api/answer-dialog",
            },
        )
