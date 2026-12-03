"""What pressing each storage-clean item does (does), and how to get it back (recover) (#2023, plan #2013 2.1).

The board writes these two sentences here and nowhere else; the page shows them as they come, and clean.jsonl
records the same two. They follow table 2.1 of the plan word for word. A recovery never leans on the issue branch
or the relay file: the lead deletes both after a merge (cleanup.py), so a directory comes back from the merged PR's
head (`pull/M/head`), and a relay window points at the issue's comments.

Only the standard library; resources.py gathers the facts (PR, head, ignored entries, session) and calls these.
"""

import re

HISTORY_CLAUDE = "对话记录在 `~/.claude/projects` 下，默认保留 30 天"
HISTORY_CODEX = "对话记录在 `~/.codex/sessions` 下"
PUT_BACK = "目录已被清理时，先按那个目录的找回方法放回同一路径，再运行"

WORKER_DOES = "关闭这个窗口（标签页只剩它时关标签页），不删目录"
TERMINAL_DOES = "只关这个窗格，不删目录，不关同一标签页的其他窗格"
TERMINAL_RECOVER = "窗格里没有在跑的命令，屏幕上的输出不保留"  # copy-ok: 计划 2.1 节的原句，单子要求照抄
CONTAINER_RECOVER = "容器里的数据找不回，镜像保留"


def worktree_does(path, ignored):
    """Remove the directory; name what is left in it (git's ignored entries, in git's order)."""
    entries = [str(entry) for entry in ignored or () if str(entry)]
    left = f"只剩可重建的 {'、'.join(entries)}" if entries else "只有已提交的文件"
    return f"删除工作目录 {path}（{left}），看板不删分支"


def worktree_recover(path, pr=None, head="", merge_ref="", inside_ref=""):
    """How a removed directory comes back.

    pr and head: the merged PR whose head (gh's headRefOid, the full sha) has HEAD in it. merge_ref: the branch a
    clean local merge past that head took in (origin/<目标分支>), when there is one. inside_ref: with no PR, the
    origin branch that already holds HEAD (head is then HEAD itself). "" when none of it is known.
    """
    if pr and head:
        add = f"`git fetch origin pull/{pr}/head && git worktree add {path} {head}`"
        if merge_ref:
            return (f"多出的一次本地合入没有改动，按 PR 头重建即可。找回：{add}，需要时再合一次 `{merge_ref}`，"
                    f"再重装依赖")
        return f"提交都在已合入的 PR #{pr} 里。找回：{add}，再重装依赖。找回不靠分支"
    if inside_ref and head:
        return f"提交都已在 `{inside_ref}` 里。找回：`git worktree add {path} {head}`，再重装依赖。找回不靠分支"
    return ""


def _files_text(files, shown, total):
    """The uncommitted file names as the row's reason lists them: all of them, or the first few and 「等 N 个」."""
    names = "、".join(str(name) for name in files[:shown])
    return names if len(files) <= shown else f"{names} 等 {total} 个"


def choose_does(path, unpushed, files, shown, rest):
    """A 待你决定 directory (#2099): remove it, and say what goes with it.

    unpushed: commits no origin ref has (0 or None: none named). files: the uncommitted files, in git's order, as
    the row's reason lists them; shown how many of them it names. rest: the ignored entries that can be rebuilt.
    """
    lost = []
    if unpushed:
        lost.append(f"含 {unpushed} 个未推送的提交")
    if files:
        lost.append(f"含未提交的文件 {_files_text(files, shown, len(files))}")
    if not lost:
        return worktree_does(path, rest)
    return f"删除工作目录 {path}（{'；'.join(lost)}），看板不删分支"


def choose_recover(path, branch, unpushed, head, files, source):
    """Whether a 待你决定 directory comes back (#2099).

    source: worktree_recover's arguments when the commits are in a merged PR or an origin branch, else {}.
    branch: the branch HEAD is on ("" when detached); git worktree remove keeps it, so its commits stay there.
    unpushed: commits no origin ref has (None when git could not say). Uncommitted files never come back.
    """
    parts = []
    if source:
        parts.append(worktree_recover(path, **source))
    elif unpushed and branch:
        parts.append(f"{unpushed} 个未推送的提交留在分支 {branch} 上。找回：`git worktree add {path} {branch}`")
    elif unpushed:
        parts.append(f"{unpushed} 个未推送的提交不在任何分支上，删除后找不回")
    elif unpushed == 0 and head:
        parts.append(f"提交都已推送。找回：`git worktree add {path} {head}`")
    elif unpushed is None:
        parts.append("无法确认有无未推送的提交")
    if files:
        parts.append("未提交的文件删除后找不回")
    return "。".join(part for part in parts if part)


def registration_does(path):
    """A registration whose directory is gone (#2099): git worktree prune drops it, and the others like it."""
    return (f"删除 git 里 {path} 这条登记（`git worktree prune`，同一仓库里目录已不存在的登记一并删除），"
            f"不动任何文件")


REGISTRATION_RECOVER = "目录已不存在，登记里没有内容，不需要找回"


def resume_command(kind, session):
    """The command that reopens an agent's conversation, or "" when the session or the agent is unknown."""
    if not session:
        return ""
    if kind == "codex":
        return f"codex resume {session}"
    if kind in ("claude", ""):
        return f"claude --resume {session}"
    return ""


def worker_recover(cwd, kind, session):
    history = HISTORY_CODEX if kind == "codex" else HISTORY_CLAUDE
    command = resume_command(kind, session)
    if not command or not cwd:
        return history
    return f"{history}。找回：目录还在时在 {cwd} 运行 `{command}`；{PUT_BACK}"


def relay_issue(name, letters):
    """The issue number of a relay window named <prefix>-<relay letter><N>, or "" for any other name."""
    if not letters:
        return ""
    pattern = "|".join(sorted(re.escape(letter) for letter in letters))
    found = re.match(rf"^[a-z][a-z0-9]*-(?:{pattern})(\d+)[b-z]?$", str(name or ""))
    return found.group(1) if found else ""


def terminal_recover(relay_number=""):
    if relay_number:
        return f"{TERMINAL_RECOVER}。接力过程记在工单 #{relay_number} 的评论里"
    return TERMINAL_RECOVER


def process_does(pid):
    return f"结束进程 {pid}（SIGTERM）"


def process_recover(cwd, command):
    if not command or not cwd:
        return "命令行已记入清理记录"
    return f"命令行已记入清理记录。找回：在 {cwd} 重新运行 `{command}`；{PUT_BACK}"


def container_does(name):
    return f"停止并删除容器 {name}（`docker stop` 后 `docker rm`）"
