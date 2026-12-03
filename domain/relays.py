"""Relay execution state, waiting steps, and approval checks."""

import re

from domain.issues import _issue_prs


def _step_text(step):
    """A relay record's step as text; a step that is not text reads as an unknown step, so the default wording (#605)."""
    return step if isinstance(step, str) else ""


from collect.relays import running_relays

WORKING = "正在进行"


ENDED = "结束"


RELAY_WAITING = {
    "waiting_test_writer": "在等写测试的人交活",
    "waiting_implementer": "在等实现的人交活",
    "waiting_fixer": "在等修改的人交活",
    "implementer_done": "在等评审",
    "waiting_review": "在等评审",
    "reviewed": "评审过了，在等测试跑完再合并",
    "merging": "评审过了，在等测试跑完再合并",
    "waiting_main_red": "在等主干的测试转绿再合并",
    "waiting_fix": "在等修复单合入",
    "waiting_merge_main": "在等把主干的新改动合进来",
    "post_merge_check": "已合并，在等主干的测试结果",
}


def relay_line(step):
    """The line under a 进行中 issue while its relay runs: what the relay waits on (#393)."""
    return "接力 · " + RELAY_WAITING.get(_step_text(step), "在跑")


RELAY_QUEUED = "排队中"  # a relay that waits for a free worker slot (capacity_wait, #626)


RELAY_APPROVAL = "待你批准"  # a relay that stopped for the Owner's approval of its draft PR (#626)


APPROVAL_REASON = "awaiting-approval"


CHECKS_FAILED_REASON = "checks-failed"


_PR_IN_DETAIL = re.compile(r"PR #(\d+)")


def relay_wake(relay):
    """The relay's last wake while it has not been resumed (#626): {"reason", "woken_at", "resumed_at", "detail"}, or
    None. A resumed wake is over: a relay that stops after it was resumed stopped for another reason."""
    wake = relay.get("wake") if isinstance(relay, dict) else None
    if not isinstance(wake, dict) or wake.get("resumed_at"):
        return None
    return wake


def relay_waits(found):
    """{issue: "queued" | "approval"} for one project's relay records, the watcher's {issue: fact} (#626).

    queued: the record carries capacity_wait, the relay waits for a free worker slot; it has not stopped, whether its
    process is seen or not. approval: the relay is gone and its last wake was awaiting-approval, a draft PR that waits
    for the Owner."""
    alive = running_relays(found)
    waits = {}
    for number, relay in (found or {}).items():
        if not isinstance(relay, dict):
            continue
        if relay.get("capacity_wait"):
            waits[number] = "queued"
        elif number not in alive and (relay_wake(relay) or {}).get("reason") == APPROVAL_REASON:
            waits[number] = "approval"
    return waits


def _approval_ask(relay):
    """What the Owner is asked for an issue whose relay waits for approval (#626)."""
    detail = (relay_wake(relay) or {}).get("detail") or ""
    pr = _PR_IN_DETAIL.search(detail)
    return f"PR #{pr[1]} 是草稿，批准后接力继续" if pr else "草稿 PR 批准后接力继续"


def relay_checks(relay, number, slug, gh):
    """The check state of the PR a relay woke the lead about (#626): pending, fail, pass, or None when unknown.
    The PR named in the wake's detail ("PR #N") when the board has it, else the issue's open PRs together."""
    prs = ((gh or {}).get("prs") or {}).get(slug, {}) if slug else {}
    named = _PR_IN_DETAIL.search((relay_wake(relay) or {}).get("detail") or "")
    if named and int(named[1]) in prs:
        states = [prs[int(named[1])].get("ci")]
    else:
        states = [pr.get("ci") for pr in _issue_prs(slug, number, gh or {}) if pr.get("state") == "OPEN"]
    for state in ("pending", "fail", "pass"):
        if state in states:
            return state
    return None
