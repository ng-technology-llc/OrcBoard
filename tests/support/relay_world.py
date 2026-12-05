"""搭一轮接力（`relay.py`）的假世界：实现者已交 `DONE`，接力派评审、评审通过、合并、关单（#62）。

`build(tmp)` 在临时目录里摆好 git、协作目录、角色表、假 GitHub（#56）和假 herdr（#55），返回 `World`。
`World` 的属性名是定死的（#79、#80 照这些名字用）：`tmp`、`proj`、`origin`、`coord`、`head`、`herdr_state`、
`github_state`、`implementer_pane`、`env`，另有方法 `relay_argv(*extra)`。

一轮里谁都不睡：假评审收到任务书时（假 herdr 的 `prompt` 反应）就跑本文件的 `post-review` 小命令，往假 GitHub
发一条时间晚 `10 * clock.SCALE` 秒的结论。接力只认严格晚于它按秒记下的派出时间的结论，所以结论的时间由假
GitHub 的钟给，不靠真的等。评审回执在 `post-review` 里从收到的任务书现取现拼，不写进文件，不打印。

直接跑这个文件就是 `post-review` 小命令：
`python3 -I -B relay_world.py post-review --github-state <文件> --head <H> --pr 12`。
"""

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import NamedTuple

CHECKOUT = Path(__file__).resolve().parents[2]

if __name__ == "__main__":
    sys.path.insert(0, str(CHECKOUT))  # -I 不把脚本目录放进 sys.path，检出根目录要自己加

from tests.support import clock, fake_github, fake_hc, fake_herdr, run  # noqa: E402

SKILL = CHECKOUT / "skills" / "lead"

ISSUE = 7
PR = 12
BRANCH = "issue-7"
TARGET = "dev"
PREFIX = "orc"
WORKSPACE = "w1"
LEAD_PANE = "w1:p1"
RELAY_TAB, RELAY_PANE, RELAY_NAME = "w1:t2", "w1:p2", "orc-q7"
IMPLEMENTER_TAB, IMPLEMENTER_PANE, IMPLEMENTER_NAME = "w1:t3", "w1:p3", "orc-x7"
REVIEWER_NAME = "orc-r7"
REPO = "example-org/demo"
# 假评审发结论用的作者名（编的）。接力不看留言作者。
REVIEWER_LOGIN = "review-bot-example"
# 派活时角色表里用到的角色，都改成检出表里的 `sonnet`（一个 `claude` 代理），不经账号池。
LOCAL_ROLES = ("implement", "review", "fixer", "test-writer", "merge-main", "research", "plan-review")

_TOKEN_IN_PROMPT = re.compile(r"REVIEW_TOKEN=([0-9a-f]{32})\b")


class World(NamedTuple):
    tmp: Path
    proj: Path
    origin: Path
    coord: Path
    head: str
    herdr_state: Path | None
    github_state: Path
    implementer_pane: str
    env: dict
    scripts: Path
    hc_state: Path | None = None

    def relay_argv(self, *extra):
        """起接力的整条命令；`cwd=world.proj`、`env=world.env` 跑。"""
        cap = str(clock.COMMAND_TIMEOUT / 4)
        return [
            sys.executable, str(self.scripts / "relay.py"),
            "--issue", str(ISSUE), "--prefix", PREFIX, "--repo", str(self.proj), "--target", TARGET,
            "--worktree-root", str(self.tmp / "wt"), "--risk", "normal",
            *clock.RELAY_FAST,
            "--worker-wait-timeout", cap, "--main-ci-max-wait", cap, "--main-red-max-wait", cap,
            "--missing-checks-wait", cap, "--ci-incident-max-wait", cap,
            *extra,
        ]


def _git(*args, cwd):
    done = run.run(["git", *args], cwd=cwd)
    if done.code != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{done.err.strip()}")
    return done.out.strip()


def _build_git(tmp):
    """裸仓库 origin.git（dev、main、issue-7），它的克隆 proj（停在 dev），issue-7 的工作树。返回 H。"""
    origin = tmp / "origin.git"
    seed = tmp / "seed"
    proj = tmp / "proj"
    _git("init", "--bare", "--initial-branch=main", str(origin), cwd=tmp)
    _git("init", "--initial-branch=main", str(seed), cwd=tmp)
    (seed / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    (seed / "README.md").write_text("编的演示仓库\n", encoding="utf-8")
    _git("add", ".", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("branch", TARGET, cwd=seed)
    _git("checkout", "-q", "-b", BRANCH, cwd=seed)
    (seed / "demo.txt").write_text("编的修复\n", encoding="utf-8")
    _git("add", "demo.txt", cwd=seed)
    _git("commit", "-q", "-m", "fix demo", cwd=seed)
    head = _git("rev-parse", "HEAD", cwd=seed)
    _git("remote", "add", "origin", str(origin), cwd=seed)
    _git("push", "-q", "origin", "main", TARGET, BRANCH, cwd=seed)
    shutil.rmtree(seed)
    _git("clone", "-q", "--branch", TARGET, str(origin), str(proj), cwd=tmp)
    worktree = tmp / "wt" / IMPLEMENTER_NAME
    worktree.parent.mkdir(parents=True)
    _git("worktree", "add", "-q", str(worktree), BRANCH, cwd=proj)
    return origin, proj, worktree, head


def _build_roles(home):
    local = home / ".config" / "lead" / "roles.local.json"
    local.parent.mkdir(parents=True)
    roles = {role: {"use": "sonnet", "fallback": [], "pool": None} for role in LOCAL_ROLES}
    local.write_text(json.dumps({"roles": roles}, indent=2) + "\n", encoding="utf-8")


def _build_github(path, head, *, implementer_done):
    fake_github.new_world(path, repo=REPO)
    now = time.time()
    fake_github.add_issue(path, ISSUE, title="编的修复单", body="编的正文", created_at=now - 3600)
    if implementer_done:
        fake_github.add_comment(path, ISSUE, author="worker-example", body=f"DONE {head}",
                                created_at=now - 600)
    fake_github.add_pr(path, PR, title="编的修复", head_ref=BRANCH, head_sha=head, base=TARGET,
                       body=f"Closes #{ISSUE}", checks=[("test", "completed", "success")],
                       closes=[ISSUE], created_at=now - 1800)
    fake_github.install_fake_gh(path)


def _build_herdr(path, proj, worktree):
    fake_herdr.add_workspace(path, WORKSPACE, label="proj", cwd=proj)
    fake_herdr.add_tab(path, RELAY_TAB, ws=WORKSPACE, label=RELAY_NAME)
    fake_herdr.add_pane(path, RELAY_PANE, tab=RELAY_TAB, cwd=proj)
    fake_herdr.add_tab(path, IMPLEMENTER_TAB, ws=WORKSPACE, label=IMPLEMENTER_NAME)
    fake_herdr.add_pane(path, IMPLEMENTER_PANE, tab=IMPLEMENTER_TAB, cwd=worktree)
    fake_herdr.add_agent(path, IMPLEMENTER_PANE, name=IMPLEMENTER_NAME, kind="claude", status="idle")
    fake_herdr.install_fake_herdr(path)


def _add_fake_reviewer(herdr_state, github_state, head):
    post = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "post-review",
            "--github-state", str(github_state), "--head", head, "--pr", str(PR)]
    fake_herdr.add_reaction(herdr_state, on="prompt", who=REVIEWER_NAME,
                            then=[{"status": "working", "exec": post}])


def _build_hc(path, proj, worktree):
    fake_hc.init_state(path)
    fake_hc.add_terminal(
        path,
        str(proj),
        tid="t1",
        name="lead-proj",
        template="claude",
        status="idle",
        labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
    )
    fake_hc.add_terminal(
        path,
        str(proj),
        tid="t2",
        name=RELAY_NAME,
        argv=[sys.executable, "relay.py"],
        labels={"orc.project": "proj", "orc.managed": "1", "orc.tab_label": RELAY_NAME},
    )
    fake_hc.add_terminal(
        path,
        str(worktree),
        tid="t3",
        name=IMPLEMENTER_NAME,
        template="claude",
        status="idle",
        labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": IMPLEMENTER_NAME},
    )
    fake_hc.install_fake_hc(path)


def _add_fake_hc_reviewer(hc_state, github_state, head):
    post = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "post-review",
            "--github-state", str(github_state), "--head", head, "--pr", str(PR)]
    fake_hc.add_reaction(hc_state, on="send", who=REVIEWER_NAME,
                         then=[{"status": "working", "exec": post}])


def build(tmp, *, privacy=None, scripts_dir=None, implementer_done=True, backend="herdr"):
    """在 `tmp` 里摆好一轮，返回 `World`。假程序装到以后每次 `run` 的 `PATH` 上：测试要 `addCleanup(run.clear_fakes)`。

    `privacy` 给了就写进 `dispatch.json` 的 `privacy`；`scripts_dir` 给了就把检出的 `skills/lead/` 整个拷到它的
    上一级，接力从拷贝跑；`implementer_done=False` 时不摆实现者的 `DONE`；`backend` 可取 `"herdr"` 或 `"hc"`。
    """
    if backend not in ("herdr", "hc"):
        raise ValueError(f"unknown backend: {backend}")
    tmp = Path(tmp)
    origin, proj, worktree, head = _build_git(tmp)

    coord = proj / ".scratch" / "coord"
    coord.mkdir(parents=True)
    dispatch = {} if privacy is None else {"privacy": privacy}
    (coord / "dispatch.json").write_text(json.dumps(dispatch) + "\n", encoding="utf-8")

    home = tmp / "home"
    _build_roles(home)

    if scripts_dir is None:
        scripts = SKILL / "scripts"
    else:
        scripts = Path(scripts_dir)
        shutil.copytree(SKILL, scripts.parent, dirs_exist_ok=True)

    github_state = tmp / "github" / "state.json"
    _build_github(github_state, head, implementer_done=implementer_done)
    if backend == "hc":
        hc_state = tmp / "hc" / "state.json"
        _build_hc(hc_state, proj, worktree)
        _add_fake_hc_reviewer(hc_state, github_state, head)
        env = {"HC_TERMINAL_ID": "t1", "HOME": str(home)}
        return World(tmp=tmp, proj=proj, origin=origin, coord=coord, head=head, herdr_state=None,
                     github_state=github_state, implementer_pane="t3", env=env, scripts=scripts,
                     hc_state=hc_state)

    herdr_state = fake_herdr.new_world(tmp / "herdr" / "herdr-state.json")
    _build_herdr(herdr_state, proj, worktree)
    _add_fake_reviewer(herdr_state, github_state, head)

    env = {"HERDR_WORKSPACE_ID": WORKSPACE, "HERDR_PANE_ID": LEAD_PANE, "HOME": str(home)}
    return World(tmp=tmp, proj=proj, origin=origin, coord=coord, head=head, herdr_state=herdr_state,
                 github_state=github_state, implementer_pane=IMPLEMENTER_PANE, env=env, scripts=scripts)


# ---------------------------------------------------------------------------------------------- 假评审


def _post_review(argv):
    import argparse
    from datetime import datetime, timedelta, timezone

    parser = argparse.ArgumentParser(prog="relay_world.py post-review")
    parser.add_argument("--github-state", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--pr", type=int, required=True)
    args = parser.parse_args(argv)
    found = _TOKEN_IN_PROMPT.search(sys.stdin.read())
    if found is None:
        sys.stderr.write("post-review: 任务书里没有评审回执\n")
        return 1
    later = datetime.now(timezone.utc) + timedelta(seconds=10 * clock.SCALE)
    body = f"REVIEW PASS {args.head}\nReview token: {found.group(1)}\n"
    fake_github.add_comment(args.github_state, args.pr, kind="pr", author=REVIEWER_LOGIN, body=body,
                            created_at=later.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] != ["post-review"]:
        sys.stderr.write("用法：relay_world.py post-review --github-state <文件> --head <H> --pr <号>\n")
        os._exit(2)
    code = _post_review(sys.argv[2:])
    sys.stdout.flush()
    sys.stderr.flush()
    # 导入 tests 包时登记了退出检查，它会删掉整轮共用的守卫记录文件：不走退出检查。
    os._exit(code)
