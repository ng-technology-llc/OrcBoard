"""二层巡检工 `act/lead_monitor.py` 的对外行为（#250）：脱敏、跨项目经验库、跨家族挑模型、四类巡检触发、
20 分钟统一唤醒、四个监控动作和只读实例。

这份测试定下的名字（实现照这个来）：

模块 `act/lead_monitor.py`（第 4 层）：

- `redact(text, *, names=()) -> str`：脱敏过滤器。去掉 `names` 里给的名字（项目名、仓库全名、账号名、领队名等，
  不分大小写），以及任何网址（`http://`、`https://`、`ssh://`、`git@主机:路径`）、邮箱、`@用户名`、本机路径
  （`/Users/…`、`/home/…`、`~/…`，整段路径一起去）和引号里的原话（「…」『…』“…”，连引号一起去）。
  其余文字原样留下；没有可去的内容时原样返回。去掉的地方换成什么由实现定，但换上的东西本身不能再让
  `tools/privacy_gate.py` 拦下（见 `tests/test_privacy_gate_message.py` 的 `MonitorLessonGateTest`）。
- `remember_lesson(text, *, names=(), state_dir=None, now=None)`：把一条跨项目规律先过 `redact` 再存进经验库。
- `lessons(*, state_dir=None) -> list[str]`：经验库里的规律，先存的在前。经验库里每条只放脱敏后的文字，
  不另存项目名、仓库名、路径。`state_dir` 不给时用 `store.lead_monitor.default_state_dir()`
  （`~/.local/state/orcboard/lead-monitor/`，环境变量 `ORCBOARD_LEAD_MONITOR_DIR` 可改）。
- `pick_inspector_model(lead, available) -> dict | None`：`lead` 是看板领队那一行的 `{"kind", "model"}`，
  `available` 是 `infer.available_models()` 的列表。按模型名认家族（含 claude/opus/sonnet/haiku/fable 的是 Claude，
  含 gpt/codex/o3/o4 的是 OpenAI，含 gemini 的是 Gemini）；模型名是空的或认不出时按 `kind` 认。回 `available`
  里和领队不同家族的一项；没有就回 `None`。同一个提供方（例如 `agy`）下面两种家族都可能有，所以不能按提供方认。
- `class LeadMonitor(threading.Thread)`：
  `LeadMonitor(poller=None, *, projects_fn, available_models_fn=infer.available_models,
  run_ephemeral_fn=orc.base.terminal.run_ephemeral, handover=<poller.handover>, state_dir=None,
  inspect_timeout=<秒>, interval=<秒>)`；`start()` 起线程按 `interval` 一轮轮跑 `run_once`，`stop()` 让它停。
  `projects_fn()` 每轮回一张项目表，每项是
  `{"project": 看板上的项目 id, "checkout": 检出目录, "coord_dir": 协调目录, "repo": "账号/仓库",
  "lead": {"name", "pane", "kind", "model"}, "metrics": collect.lead_metrics.collect_project_metrics(...) 的结果,
  "batch_issues": 领队这一批新开的单号, "merged": 到现在为止合入的单号（只增不减）}`。
  一个项目的「名字」指：项目 id、`repo` 全名和它的账号、仓库两半、检出目录名、领队名。`request_inspect`、`act`、
  `view` 都按 `project` 现查 `projects_fn()` 的表。
  不给 `projects_fn` 时（看板上就是这样建的：`LeadMonitor(poller)`），项目表从 `poller` 的 `board`、`snap`、`facts`、
  `tracker` 现取；这时一个项目的名字还包括看板上显示的项目名（看板项目的 `name`、`label`，没有仓库的项目就是工作区
  标签），入库前和注入提示词前的两次脱敏都要去掉它。
  - `run_once(*, now=None)`：一轮。用 `domain.lead_monitor.evaluate` 算一层指标（`metrics` 里没有唤醒时刻时，
    从唤醒台账补上）。`auto_wake_due` 时经 `act.lead_wake.send_lead_wake` 叫一次领队（不绕过它直写发件箱：
    唤醒台账 `store.db.lead_wake_recent(<项目>)` 里因此多一条），时刻都用传进来的 `now`。再按四类条件决定开不开
    巡检：这一批里没巡检过的新单满 3 张；等级比上一轮高（normal→amber、normal→red、amber→red）；距上次巡检新合入
    满 10 个；手动（`request_inspect`）。决定开巡检时，`run_once` 返回前 `view` 的 `inspect_status` 已经是 `running`。
  - `request_inspect(project, *, now=None) -> {"started": bool, "inspect_status": str}`：立即巡检。同一个项目
    已有巡检在跑时不再开（`started` 为 False）；不同项目互不影响。巡检在后台线程里跑：经 `run_ephemeral_fn`
    起一个和领队不同家族的模型（`timeout=inspect_timeout`），提示词放在命令行参数里，只读（用 codex 时带
    read-only 沙箱）。结束后 `inspect_status` 是 `done`（退出 0）或 `failed`（超时、出错）。没有不同家族的模型时
    不开（`started` 为 False）。没开成的（没有可用模型、已有在跑）不改 `inspect_status`。
  - 巡检结论只存进 `state_dir`，不往检出和协调目录里写任何文件；从结论里取的跨项目规律经 `redact`（去掉这个项目的
    名字）存进经验库；经验库里的规律注入提示词前再过一遍 `redact`，去掉项目表里所有项目的名字。
  - `act(project, action, *, pause_merge=False, reason_key=None, now=None) -> dict`：`pause`、`resume`、
    `ignore`、`handover`。`pause`/`resume` 写 `<coord_dir>/dispatch-paused.json`，
    `common.dispatch_pause.read_dispatch_paused` 读得出、不报错；`ignore` 经 `store.lead_monitor` 记在 `state_dir`
    里（换一个实例仍然生效）；`handover` 交给 `handover.request_handover(project, ...)`，回它的结果。
    动作不认得抛 `ValueError`；项目不认得抛 `KeyError`。
  - `view(project) -> dict`：看板 `lead.health.monitor` 那一块：`level`、`reasons`（每项有 `key`）、
    `dispatch_paused`、`merge_paused`、`inspect_status`（`idle`/`running`/`done`/`failed`）、`checked_at`
    （最后一轮的时刻，UTC，`YYYY-MM-DDTHH:MM:SSZ`）。
  - 只读实例（`readonly.ENABLED`）上 `request_inspect`、`act` 抛 `readonly.ReadOnlyRefused`，什么也不写；
    `run_once` 不叫领队、不开巡检。

怎么测的：

- 巡检程序经假 `hc`（`tests/support/fake_hc.py`）起：不打桩 `orc.base.terminal.run_ephemeral`，结论看假 `hc` 记下的
  `run`、`rm` 和它给的输出。只有「同一项目最多一个在跑」和「超时上限」两条用一个会卡住的 `run_ephemeral_fn` 替身：
  假 `hc` 的 `wait` 不会挡住，摆不出「还在跑」。两个请求同时到的那条，再让 `available_models_fn` 在一个
  `Barrier(2)` 上等，两个请求都过了开头的「已在跑」检查才一起放行。
- 唤醒走真的 `send_lead_wake` → 发件箱 → 假 `hc` 里的领队终端；数据库和发话记录在临时目录里。
- 一层指标的输入用真的 `collect.lead_metrics.collect_project_metrics` 现读临时协调目录。
- 看板重启用「新建一个 `LeadMonitor`，数据库关掉再打开」来摆：新实例只能从唤醒台账里找回叫醒时刻。
- 看板取数那条路（`BoardPathTest`）：假 `hc` 摆两个没有仓库的项目，`orc.base.terminal.snapshot()` 读出真快照，
  真的 `board.build_board` 算出看板，装进一个只有 `lock`、`board`、`snap`、`facts`、`tracker` 的 poller 替身。
- 后台巡检的结束靠反复看 `view`（上限放宽、间隔接近 0），不靠睡固定时长。
- 用例里的名字、账号、路径都是编的；路径和邮箱在运行时拼，不以整串出现在文件里。

今天每条都不通过：`act/lead_monitor.py` 还没有。
"""

from __future__ import annotations

import copy
import importlib
import inspect
import json
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from act import outbox, sendlog
import board
from collect import lead_metrics
from common.dispatch_pause import read_dispatch_paused
from domain.workers import NO_FACTS
import lead_questions
from orc.base import _hc as hc_backend
from orc.base import terminal
import readonly
import store.db as store_db
import store.state
from store.tracker import Tracker
from tests.support import clock, run
from tests.support import fake_hc as fhc
from tools import contract_check

ROOT = Path(__file__).resolve().parents[1]
BOARD_SCHEMAS = ROOT / "docs" / "contract" / "schemas" / "board"

# 编出来的两个项目。
ACCOUNT = "fernhollow"
REPO_NAME = "harbor-ledger"
SLUG = f"{ACCOUNT}/{REPO_NAME}"
OTHER_ACCOUNT = "quietpine"
OTHER_REPO = "lantern-roster"
OTHER_SLUG = f"{OTHER_ACCOUNT}/{OTHER_REPO}"

T0 = 1_750_000_000  # 2025-06-15T15:06:40Z；放在过去，用真时钟记唤醒的实现会在「复查转红」那一步露出来
T0_Z = "2025-06-15T15:06:40Z"

# 两个没有仓库的项目在看板上显示的名字（工作区标签），和检出目录名、工作区 id、领队名都不同。
BOARD_LABEL = "Brambleford"
OTHER_BOARD_LABEL = "Copperwick"

CLAUDE_LEAD = {"name": "lead-demo", "pane": "t1", "kind": "claude", "model": "opus"}
OTHER_LEAD = {"name": "lead-roster", "pane": "t2", "kind": "claude", "model": "sonnet"}

CLAUDE_ONLY = [
    {"id": "claude:haiku", "provider": "claude", "name": "Haiku"},
    {"id": "claude:opus", "provider": "claude", "name": "Opus"},
]
WITH_CODEX = CLAUDE_ONLY + [{"id": "codex:gpt-5", "provider": "codex", "name": "gpt-5"}]

CONCLUSION = "巡检结论：近三张单都跳过了首轮评审，建议先停派单再拆小"
FINISH = {"screen": f"{CONCLUSION}\n", "state": "finished", "exit_code": 0}

WAIT_CEILING = 60 * clock.SCALE


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def users_path(*parts):
    """一条 macOS 用户目录下的路径，运行时拼。"""
    return "/".join(["", "Users", ACCOUNT, *parts])


def home_path(*parts):
    """一条 Linux 用户目录下的路径，运行时拼。"""
    return "/".join(["", "home", ACCOUNT, *parts])


class _Api:
    """`act.lead_monitor` 的公开名字。还没有的一用到，就判这条用例失败并写明缺哪个。"""

    def __init__(self, case, module):
        self._case = case
        self._module = module

    def __getattr__(self, name):
        if not hasattr(self._module, name):
            self._case.fail(f"act/lead_monitor.py 还没有 {name}")
        return getattr(self._module, name)


def monitor_api(case):
    try:
        module = importlib.import_module("act.lead_monitor")
    except ModuleNotFoundError as exc:
        if exc.name != "act.lead_monitor":
            raise
        case.fail("act/lead_monitor.py 还没有：二层巡检工没做")
    return _Api(case, module)


def mentions(text, phrase):
    """text 里有没有 phrase：原样的，或者按 JSON 转义（\\uXXXX）写的。"""
    return phrase in text or json.dumps(phrase)[1:-1] in text


def files_under(root):
    """root 下所有文件（不含 .git）的 {相对路径: 内容}。"""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file() and ".git" not in path.relative_to(root).parts:
            out[str(path.relative_to(root))] = path.read_bytes()
    return out


def requests_doc(rows):
    return {
        "version": 1,
        "lead": {"name": "lead-demo", "pane": "t1", "updated_at": "2025-06-15T10:00:00+00:00"},
        "updated_at": "2025-06-15T10:00:00+00:00",
        "requests": rows,
    }


def request_row(rid, title, issues, planned):
    return {
        "id": rid, "said": "tidy the meeting room ledger", "said_at": "2025-06-15T08:00:00+00:00",
        "state": "doing", "title": title, "now": "dispatching", "next": "review", "issues": issues,
        "planned_count": planned,
    }


class _Recorder:
    """交接服务的替身：只记下被要求交接的项目，回一个固定的结果。"""

    def __init__(self):
        self.calls = []

    def request_handover(self, project, **kwargs):
        self.calls.append(project)
        return {"ok": True, "status": "triggered", "project": project}


class _HoldingRun:
    """`run_ephemeral_fn` 的替身：记下每次调用，挡到 release 才回一个正常结束的结果。"""

    def __init__(self, output=f"{CONCLUSION}\n"):
        self.calls = []
        self.release = threading.Event()
        self._output = output
        self._lock = threading.Lock()

    def __call__(self, argv, **kwargs):
        with self._lock:
            self.calls.append((list(argv), dict(kwargs)))
        self.release.wait(WAIT_CEILING)
        return terminal.EphemeralResult(output=self._output, exit_code=0, reason="exit")

    def count(self):
        with self._lock:
            return len(self.calls)


class InspectorCase(unittest.TestCase):
    """两个编出来的项目，各有检出目录、协调目录和假 `hc` 里的领队终端；数据库、发话记录、监控状态都在临时目录。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.m = monitor_api(self)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-monitor-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state_dir = self.tmp / "monitor-state"
        self.lead_state = self.tmp / "lead-state"
        self.lead_state.mkdir()

        self.checkout = self.tmp / "ws" / REPO_NAME
        self.coord = self.checkout / ".scratch" / "coord"
        self.other_checkout = self.tmp / "ws" / OTHER_REPO
        self.other_coord = self.other_checkout / ".scratch" / "coord"
        for root, coord, rows in (
            (self.checkout, self.coord, [request_row("R1", "活动室台账", [11, 12], 2),
                                         request_row("R2", "借还登记", [13], 2)]),
            (self.other_checkout, self.other_coord, [request_row("R1", "灯笼清点", [5, 6], 3),
                                                     request_row("R2", "花圃浇水记录", [7], 1)]),
        ):
            coord.mkdir(parents=True)
            (root / "README.md").write_text("# 台账\n\n活动室的借还记录。\n", encoding="utf-8")
            (coord / "requests.json").write_text(json.dumps(requests_doc(rows), ensure_ascii=False), encoding="utf-8")
            (coord / "decisions.md").write_text("- 先核对计划数再拆单\n- 评审连续失败时先停派单\n", encoding="utf-8")

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        for tid, root, lead in (("t1", self.checkout, CLAUDE_LEAD), ("t2", self.other_checkout, OTHER_LEAD)):
            fhc.add_terminal(
                self.hc, str(root), tid=tid, name=lead["name"], template="claude", status="idle",
                fg_name="claude", fg_argv=["claude"], fg_pid=4194601 + int(tid[1:]) * 2,
                pid=4194600 + int(tid[1:]) * 2, argv=["zsh"], screen="lead idle\n",
            )
        env = mock.patch.dict(os.environ, run.fake_env())
        env.start()
        self.addCleanup(env.stop)
        terminal._reset_hc_cooldown()
        hc_backend.forget_caches()
        self._isolate_store()

        # 每个项目这一轮的输入，用例改它；projects_fn 每轮现算。
        self.world = {
            "demo": {"checkout": self.checkout, "coord": self.coord, "repo": SLUG, "lead": dict(CLAUDE_LEAD),
                     "metrics": {}, "batch_issues": [], "merged": []},
            "other": {"checkout": self.other_checkout, "coord": self.other_coord, "repo": OTHER_SLUG,
                      "lead": dict(OTHER_LEAD), "metrics": {}, "batch_issues": [], "merged": []},
        }

    def _isolate_store(self):
        saved = (store.state.STATE_PATH, sendlog.SEND_LOG, readonly.ENABLED, outbox._last_prune,
                 outbox._recovered_generation)

        def restore():
            store_db.close_db()
            (store.state.STATE_PATH, sendlog.SEND_LOG, readonly.ENABLED, outbox._last_prune,
             outbox._recovered_generation) = saved

        store_db.close_db()
        board_state = self.tmp / "board-state"
        board_state.mkdir()
        store.state.STATE_PATH = board_state / "state.json"
        sendlog.SEND_LOG = board_state / "sends.jsonl"
        readonly.ENABLED = False
        outbox._last_prune = 0.0
        outbox._recovered_generation = None
        store_db.open_db()
        self.addCleanup(restore)

    def projects(self):
        out = []
        for name, item in self.world.items():
            out.append({
                "project": name,
                "checkout": str(item["checkout"]),
                "coord_dir": str(item["coord"]),
                "repo": item["repo"],
                "lead": dict(item["lead"]),
                "metrics": lead_metrics.collect_project_metrics(
                    project=name, coord_dir=item["coord"], lead_state_dir=self.lead_state, **item["metrics"]),
                "batch_issues": list(item["batch_issues"]),
                "merged": list(item["merged"]),
            })
        return out

    def monitor(self, **kw):
        kw.setdefault("projects_fn", self.projects)
        kw.setdefault("available_models_fn", lambda: list(WITH_CODEX))
        kw.setdefault("state_dir", self.state_dir)
        kw.setdefault("inspect_timeout", 30.0)
        kw.setdefault("interval", 3600.0)
        return self.m.LeadMonitor(**kw)

    def settle(self, monitor, project):
        """等这个项目的巡检不在跑；回最后看到的 view。"""
        deadline = time.monotonic() + WAIT_CEILING
        while True:
            view = monitor.view(project)
            if view.get("inspect_status") != "running":
                return view
            if time.monotonic() > deadline:
                self.fail(f"{WAIT_CEILING} 秒内 {project} 的巡检没有结束")
            time.sleep(clock.POLL)

    def wait_for(self, what, probe):
        deadline = time.monotonic() + WAIT_CEILING
        while not probe():
            if time.monotonic() > deadline:
                self.fail(f"{WAIT_CEILING} 秒内没等到：{what}")
            time.sleep(clock.POLL)

    def launches(self):
        return fhc.launched(self.hc)

    @staticmethod
    def program(record):
        """假 hc 记下的一次 run 里真正要跑的程序名（run_ephemeral 外面包了一层 `sh -c <脚本> sh`）。"""
        return Path(record["argv"][4]).name

    def reasons(self, view):
        return [r.get("key") for r in view.get("reasons") or []]


# ═══ 脱敏与经验库（验收第 3 条） ═══════════════════════════════════════


class RedactTest(InspectorCase):
    def test_redact_strips_names_urls_paths_handles_emails_and_quotes(self):
        """每一行：要脱敏的话、给的名字、脱敏后不许再出现的东西（不分大小写）、必须留下的那半句。"""
        cases = (
            ("仓库全名", f"拆单前先核对计划数，参考 {SLUG} 的做法", [SLUG], [SLUG], "拆单前先核对计划数"),
            ("账号名", f"{ACCOUNT} 合入前没等评审", [ACCOUNT], [ACCOUNT], "合入前没等评审"),
            ("账号名换了大小写", f"{ACCOUNT.capitalize()} 合入前没等评审", [ACCOUNT], [ACCOUNT], "合入前没等评审"),
            ("https 网址", f"见 https://github.com/{SLUG}/pull/12 ，评审被跳过", [],
             ["https://", "github.com", ACCOUNT, REPO_NAME], "评审被跳过"),
            ("ssh 地址", f"远端是 git@github.com:{SLUG}.git ，推送前先跑检查", [],
             ["git@", "github.com", ACCOUNT, REPO_NAME], "推送前先跑检查"),
            ("macOS 用户目录", f"{users_path('code', REPO_NAME, '.scratch', 'coord', 'requests.json')} 里计划数没更新",
             [], ["/Users/", ACCOUNT, REPO_NAME, "requests.json"], "里计划数没更新"),
            ("Linux 用户目录", f"{home_path('src', REPO_NAME)} 下的交接文件过期", [],
             ["/home/", ACCOUNT, REPO_NAME], "下的交接文件过期"),
            ("家目录简写", f"~/code/{REPO_NAME}/HANDOFF.md 两天没更新", [], ["~/code", REPO_NAME, "HANDOFF.md"],
             "两天没更新"),
            ("邮箱", f"{ACCOUNT + '@' + 'example.com'} 收到了通知", [], [ACCOUNT, "example.com"], "收到了通知"),
            ("@用户名", f"@{OTHER_ACCOUNT} 批准后才合入", [], [OTHER_ACCOUNT], "批准后才合入"),
            ("直角引号里的原话", "领队转述「先把三张单合并成一张再派」以后照做了", [], ["先把三张单合并成一张再派"],
             "以后照做了"),
            ("弯引号里的原话", "评审意见写着“这个改动太大”所以退回", [], ["这个改动太大"], "所以退回"),
        )
        for label, text, names, gone, kept in cases:
            with self.subTest(case=label):
                out = self.m.redact(text, names=names)
                self.assertIsInstance(out, str)
                for value in gone:
                    self.assertNotIn(value.lower(), out.lower(), f"{label}：脱敏后还带着 {value!r}：{out!r}")
                self.assertIn(kept, out, f"{label}：脱敏把不该去的也去了：{out!r}")

    def test_redact_leaves_a_clean_lesson_as_it_is(self):
        """没有可去的内容时原样返回：过滤器不能把话整句吞掉。"""
        clean = "评审连续三轮未通过时先暂停派单，把单拆小再派"
        self.assertEqual(self.m.redact(clean, names=[SLUG, ACCOUNT, REPO_NAME]), clean)
        self.assertEqual(self.m.redact("首轮评审失败率过半时先补测试", names=()), "首轮评审失败率过半时先补测试")


class LessonLibraryTest(InspectorCase):
    def test_remember_lesson_redacts_before_storing_and_writes_only_to_the_monitor_dir(self):
        """两个项目各存一条：经验库里读回的是脱敏后的话；监控目录下任何文件都不带原来的名字、网址、路径、原话；
        检出和协调目录一个字节都没变。state_dir 不给时落在 ORCBOARD_LEAD_MONITOR_DIR。"""
        before = {root: files_under(root) for root in (self.checkout, self.other_checkout)}
        raw_one = (f"在 {SLUG} 里拆单前先核对计划数；见 https://github.com/{SLUG}/pull/12 ；"
                   f"{users_path('code', REPO_NAME)} 下领队转述「先合并再说」")
        raw_two = f"{OTHER_ACCOUNT} 的 {OTHER_REPO} 评审连续失败时先停派单；{home_path('src', OTHER_REPO)} 两天没更新"
        with mock.patch.dict(os.environ, {"ORCBOARD_LEAD_MONITOR_DIR": str(self.state_dir)}):
            self.m.remember_lesson(raw_one, names=[SLUG, ACCOUNT, REPO_NAME], now=T0)
            self.m.remember_lesson(raw_two, names=[OTHER_SLUG, OTHER_ACCOUNT, OTHER_REPO], now=T0 + 60)
            stored = self.m.lessons()

        self.assertEqual(len(stored), 2, stored)
        self.assertIn("拆单前先核对计划数", stored[0])
        self.assertIn("评审连续失败时先停派单", stored[1])
        forbidden = (ACCOUNT, REPO_NAME, OTHER_ACCOUNT, OTHER_REPO, "https://", "/Users/", "/home/", "先合并再说")
        for entry in stored:
            for value in forbidden:
                self.assertNotIn(value, entry, f"经验库里还带着 {value!r}：{entry!r}")
        written = files_under(self.state_dir)
        self.assertTrue(written, "经验库没写进 ORCBOARD_LEAD_MONITOR_DIR")
        for name, data in written.items():
            text = data.decode("utf-8", "replace")
            for value in forbidden:
                self.assertFalse(mentions(text, value), f"监控目录下的 {name} 带着 {value!r}")
        for root, files in before.items():
            self.assertEqual(files_under(root), files, f"{root.name} 的检出或协调目录被改了")


# ═══ 跨家族挑模型（验收第 2 条） ═══════════════════════════════════════


class PickModelTest(InspectorCase):
    def test_pick_inspector_model_picks_another_family_or_none(self):
        """每一行：领队、可用模型、挑中的 id 只能在哪几个里（None 表示一个都不能挑）。"""
        agy_claude = {"id": "agy:claude-sonnet-4-5", "provider": "agy", "name": "Claude Sonnet 4.5"}
        agy_gemini = {"id": "agy:gemini-3-pro", "provider": "agy", "name": "Gemini 3 Pro"}
        codex = {"id": "codex:gpt-5", "provider": "codex", "name": "gpt-5"}
        sonnet = {"id": "claude:sonnet", "provider": "claude", "name": "Sonnet"}
        opus = {"id": "claude:opus", "provider": "claude", "name": "Opus"}
        cases = (
            ("Claude 领队：别的提供方下的 Claude 也不算", {"kind": "claude", "model": "opus"},
             [opus, sonnet, agy_claude, codex], {"codex:gpt-5"}),
            ("Claude 领队：没写模型名时按种类认", {"kind": "claude", "model": None},
             [sonnet, agy_gemini], {"agy:gemini-3-pro"}),
            ("Codex 领队", {"kind": "codex", "model": "gpt-5"}, [codex, sonnet, opus], {"claude:sonnet", "claude:opus"}),
            ("Codex 领队：没写模型名", {"kind": "codex", "model": None}, [codex, opus], {"claude:opus"}),
            ("agy 里跑 Gemini 的领队", {"kind": "agy", "model": "gemini-3-pro"}, [agy_gemini, sonnet],
             {"claude:sonnet"}),
            ("agy 里跑 Claude 的领队", {"kind": "agy", "model": "claude-sonnet-4-5"}, [opus, agy_claude, agy_gemini],
             {"agy:gemini-3-pro"}),
            ("只有同家族的", {"kind": "claude", "model": "opus"}, [opus, sonnet, agy_claude], None),
            ("什么都没有", {"kind": "codex", "model": "gpt-5"}, [], None),
        )
        for label, lead, available, allowed in cases:
            with self.subTest(case=label):
                picked = self.m.pick_inspector_model(lead, list(available))
                if allowed is None:
                    self.assertIsNone(picked, f"{label}：不该挑出 {picked!r}")
                else:
                    self.assertIsNotNone(picked, f"{label}：该挑出一个")
                    self.assertIn(picked.get("id"), allowed, f"{label}：挑了同家族的 {picked!r}")


# ═══ 巡检：只读一次性启动、去向、注入（验收第 2、3 条） ═══════════════════


class InspectRunTest(InspectorCase):
    def test_manual_inspect_runs_one_read_only_cross_family_terminal_and_removes_it(self):
        """立即巡检：假 hc 恰好起了一个不带 --rm、不挂父终端、不等的一次性终端，跑的是 codex（领队是 Claude），
        带 read-only 沙箱；结束后它被显式删掉，状态是 done。"""
        fhc.add_reaction(self.hc, on="run", who=None, then=[FINISH])
        monitor = self.monitor()
        res = monitor.request_inspect("demo", now=T0)
        self.assertTrue(res.get("started"), res)
        self.assertIn(res.get("inspect_status"), ("running", "done"), res)
        view = self.settle(monitor, "demo")
        self.assertEqual(view.get("inspect_status"), "done", view)

        runs = self.launches()
        self.assertEqual(len(runs), 1, runs)
        rec = runs[0]
        self.assertFalse(rec["rm"], "巡检终端带了有竞态的 --rm")
        self.assertTrue(rec["no_parent"], "巡检终端没加 --no-parent")
        self.assertFalse(rec["wait"], "巡检终端不该用 hc run 自己的等待")
        self.assertEqual(self.program(rec), "codex", rec["argv"])
        self.assertTrue(any("read-only" in part for part in rec["argv"][5:]), f"codex 没带只读沙箱：{rec['argv']}")
        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [rec["tid"]], "巡检终端结束后没删掉")

    def test_conclusion_stays_in_the_monitor_dir_and_lessons_are_redacted(self):
        """巡检输出里带着这个项目的仓库全名、网址、本机路径和原话：结论存进监控目录；检出和协调目录一个字节都没变；
        经验库多了规律，但不带这些。"""
        output = (f"{CONCLUSION}\n"
                  f"规律：在 {SLUG} 里，https://github.com/{SLUG}/pull/12 的首轮评审被跳过；"
                  f"{users_path('code', REPO_NAME, '.scratch', 'coord', 'HANDOFF.md')} 两天没更新；"
                  f"领队转述「先合并再说」\n")
        fhc.add_reaction(self.hc, on="run", who=None, then=[dict(FINISH, screen=output)])
        before = {root: files_under(root) for root in (self.checkout, self.other_checkout)}
        monitor = self.monitor()
        monitor.request_inspect("demo", now=T0)
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")

        stored = [data.decode("utf-8", "replace") for data in files_under(self.state_dir).values()]
        self.assertTrue(any(mentions(text, CONCLUSION) for text in stored), "巡检结论没存进监控目录")
        for root, files in before.items():
            self.assertEqual(files_under(root), files, f"巡检往 {root.name} 的检出或协调目录里写了东西")
        learned = self.m.lessons(state_dir=self.state_dir)
        self.assertTrue(learned, "巡检完经验库里没有规律")
        for entry in learned:
            for value in (ACCOUNT, REPO_NAME, "https://", "/Users/", "先合并再说"):
                self.assertNotIn(value, entry, f"经验库里还带着 {value!r}：{entry!r}")

    def test_lessons_reach_the_prompt_only_after_redaction(self):
        """经验库里有一条没去干净别的项目名字的规律（存的时候没给名字），还有一条正常的：巡检 demo 的提示词里有
        这两条规律的内容，但没有另一个项目的仓库名和账号名。"""
        self.m.remember_lesson(f"在 {OTHER_REPO} 里拆单前先核对计划数", names=(), state_dir=self.state_dir, now=T0)
        self.m.remember_lesson("首轮评审失败率过半时先补测试", names=(), state_dir=self.state_dir, now=T0 + 1)
        holding = _HoldingRun()
        holding.release.set()
        monitor = self.monitor(run_ephemeral_fn=holding)
        monitor.request_inspect("demo", now=T0 + 10)
        self.settle(monitor, "demo")

        self.assertEqual(holding.count(), 1, holding.calls)
        argv, kwargs = holding.calls[0]
        shown = "\n".join(argv) + "\n" + "\n".join(str(v) for v in (kwargs.get("env") or {}).values())
        self.assertIn("拆单前先核对计划数", shown, "经验库里的规律没进提示词（提示词要放在命令行参数里）")
        self.assertIn("首轮评审失败率过半时先补测试", shown)
        for value in (OTHER_REPO, OTHER_ACCOUNT):
            self.assertNotIn(value, shown, f"提示词里带着别的项目的 {value!r}")

    def test_timeout_fails_the_inspection_kills_the_terminal_and_frees_the_slot(self):
        """巡检程序一直不结束：run_ephemeral 超时，终端被删掉，状态是 failed；同一项目马上可以再开一次。"""
        fhc.add_reaction(self.hc, on="run", who=None, then=[{"status": "working"}, FINISH])
        monitor = self.monitor(inspect_timeout=5.0)
        self.assertTrue(monitor.request_inspect("demo", now=T0).get("started"))
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "failed")
        first = self.launches()[0]
        self.assertIn(first["tid"], [r["tid"] for r in fhc.removed(self.hc)], "超时的巡检终端没删掉")

        again = monitor.request_inspect("demo", now=T0 + 60)
        self.assertTrue(again.get("started"), f"超时以后同一项目开不了新巡检：{again}")
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")
        self.assertEqual(len(self.launches()), 2)

    def test_one_inspection_per_project_at_a_time_with_the_configured_ceiling(self):
        """demo 的巡检还挡着：再要立即巡检、或者批量新单触发，都不再开；other 照样能开；超时上限就是 inspect_timeout。"""
        holding = _HoldingRun()
        self.addCleanup(holding.release.set)
        monitor = self.monitor(run_ephemeral_fn=holding, inspect_timeout=42.0)
        self.assertTrue(monitor.request_inspect("demo", now=T0).get("started"))
        self.wait_for("demo 的巡检起来", lambda: holding.count() == 1)
        self.assertEqual(monitor.view("demo").get("inspect_status"), "running")

        second = monitor.request_inspect("demo", now=T0 + 1)
        self.assertFalse(second.get("started"), f"同一项目开了第二个巡检：{second}")
        self.assertEqual(second.get("inspect_status"), "running")
        self.world["demo"]["batch_issues"] = [61, 62, 63]
        monitor.run_once(now=T0 + 2)
        self.assertTrue(monitor.request_inspect("other", now=T0 + 3).get("started"), "别的项目被挡住了")
        self.wait_for("other 的巡检起来", lambda: holding.count() == 2)

        holding.release.set()
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")
        self.assertEqual(self.settle(monitor, "other").get("inspect_status"), "done")
        self.assertEqual(holding.count(), 2, [c[0][:1] for c in holding.calls])
        for _argv, kwargs in holding.calls:
            self.assertEqual(kwargs.get("timeout"), 42.0, "巡检的超时上限不是 inspect_timeout")

    def test_two_simultaneous_requests_for_one_project_start_one_inspection(self):
        """两个线程同时对 demo 要立即巡检：取可用模型那一步用 Barrier(2) 卡住，两边都进来了才一起放行。
        结果只有一个 started=True（另一个回 running），假巡检只起一次。"""
        holding = _HoldingRun()
        self.addCleanup(holding.release.set)
        gate = threading.Barrier(2, timeout=WAIT_CEILING)
        self.addCleanup(gate.abort)

        def models():
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                pass  # 实现若在锁里取模型，第二个请求进不来；放行，结论照样看下面的断言
            return list(WITH_CODEX)

        monitor = self.monitor(run_ephemeral_fn=holding, available_models_fn=models)
        results, errors = [None, None], []

        def ask(i):
            try:
                results[i] = monitor.request_inspect("demo", now=T0 + i)
            except Exception as exc:  # 线程里的异常带回主线程判失败
                errors.append(exc)

        threads = [threading.Thread(target=ask, args=(i,), daemon=True) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT_CEILING)
            self.assertFalse(t.is_alive(), f"{WAIT_CEILING} 秒内 request_inspect 没返回")
        self.assertEqual(errors, [])

        started = [bool(r.get("started")) for r in results]
        self.assertEqual(sorted(started), [False, True], f"同一项目同时开了 {started.count(True)} 个巡检：{results}")
        refused = results[started.index(False)]
        self.assertEqual(refused.get("inspect_status"), "running", refused)

        self.wait_for("demo 的巡检起来", lambda: holding.count() >= 1)
        holding.release.set()
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")
        self.assertEqual(holding.count(), 1, f"假巡检跑了 {holding.count()} 次")

    def test_no_other_family_means_no_inspection(self):
        """可用模型全是领队那一家：不开巡检，假 hc 一个终端也没起。"""
        monitor = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY))
        res = monitor.request_inspect("demo", now=T0)
        self.assertFalse(res.get("started"), res)
        self.settle(monitor, "demo")
        self.assertEqual(self.launches(), [])


# ═══ 四类触发（验收第 1 条） ═════════════════════════════════════════


class TriggerTest(InspectorCase):
    def setUp(self):
        super().setUp()
        fhc.add_reaction(self.hc, on="run", who=None, then=[FINISH] * 8)
        self.mon = self.monitor()

    def step(self, offset, expected_total, what):
        self.mon.run_once(now=T0 + offset)
        self.settle(self.mon, "demo")
        self.assertEqual(len(self.launches()), expected_total, f"{what}：巡检次数不对")

    def test_three_new_issues_in_one_batch_trigger_once(self):
        steps = (
            ([], 0, "还没有新单"),
            ([41, 42], 0, "一批里两张新单"),
            ([41, 42, 43], 1, "一批里三张新单"),
            ([41, 42, 43], 1, "同一批没变"),
            ([41, 42, 43, 44], 1, "同一批只多了一张"),
            ([51, 52, 53], 2, "新的一批三张"),
        )
        for index, (batch, total, what) in enumerate(steps):
            self.world["demo"]["batch_issues"] = batch
            self.step(index * 60, total, what)

    def test_level_rising_to_amber_or_red_triggers(self):
        stale_pr = [{"number": 31, "state": "OPEN", "title": "台账导出", "updated_at": iso(T0 - 7200)}]
        fails = [{"project": "demo", "round": 2, "verdict": "FAIL", "timestamp": iso(T0 - 300 + 100 * i), "issue": 11 + i}
                 for i in range(3)]
        self.step(0, 0, "一切正常")
        self.world["demo"]["metrics"] = {"open_prs": stale_pr}
        self.step(60, 1, "刚进琥珀（PR 久无进展）")
        self.assertEqual(self.mon.view("demo").get("level"), "amber")
        self.step(120, 1, "还在琥珀")
        (self.lead_state / "review-stats.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in fails), encoding="utf-8")
        self.step(180, 2, "从琥珀进红（连续三轮评审未通过）")
        self.assertEqual(self.mon.view("demo").get("level"), "red")

    def test_ten_merges_since_the_last_inspection_trigger(self):
        steps = (
            ([], 0, "还没有合入"),
            (list(range(1, 10)), 0, "合入 9 个"),
            (list(range(1, 11)), 1, "合入满 10 个"),
            (list(range(1, 20)), 1, "上次巡检后又合入 9 个"),
            (list(range(1, 21)), 2, "上次巡检后又满 10 个"),
        )
        for index, (merged, total, what) in enumerate(steps):
            self.world["demo"]["merged"] = merged
            self.step(index * 60, total, what)

    def test_manual_inspect_needs_no_other_condition(self):
        self.step(0, 0, "一切正常")
        res = self.mon.request_inspect("demo", now=T0 + 30)
        self.assertTrue(res.get("started"), res)
        self.assertEqual(self.settle(self.mon, "demo").get("inspect_status"), "done")
        self.assertEqual(len(self.launches()), 1)
        self.step(60, 1, "手动巡检以后一切正常")


# ═══ 20 分钟统一唤醒（验收第 1 条） ═════════════════════════════════════


class WakeTest(InspectorCase):
    def test_wake_once_at_twenty_minutes_through_lead_wake_and_red_when_no_reply(self):
        """demo 和 other 都卡在等待上：差 1 秒到 20 分钟不叫；满 20 分钟经 send_lead_wake 叫一次（领队终端收到一条
        自动消息，唤醒台账多一条）；之后不重复叫。demo 叫过以后 10 分钟没回应转红；other 叫过以后回了话，不转红。"""
        self.world["demo"]["metrics"] = {"waiting_blocked": True, "waiting_since": iso(T0 - 1199)}
        self.world["other"]["metrics"] = {"waiting_blocked": True, "waiting_since": iso(T0 - 1199)}
        monitor = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY))

        monitor.run_once(now=T0)
        self.assertEqual(fhc.received(self.hc, "t1"), [], "不到 20 分钟就叫了领队")
        self.assertEqual(fhc.received(self.hc, "t2"), [])

        monitor.run_once(now=T0 + 1)
        for pane, project in (("t1", "demo"), ("t2", "other")):
            got = fhc.received(self.hc, pane)
            self.assertEqual(len(got), 1, f"{project} 满 20 分钟该叫一次：{got}")
            self.assertTrue(got[0].startswith("【看板自动消息】"), got)
            self.assertEqual(len(store_db.lead_wake_recent(project)), 1,
                             f"{project} 的唤醒没经 send_lead_wake（台账里没有记录）")

        self.world["other"]["metrics"]["last_response_at"] = iso(T0 + 31)
        monitor.run_once(now=T0 + 61)
        monitor.run_once(now=T0 + 601)
        self.assertEqual(len(fhc.received(self.hc, "t1")), 1, "叫过以后又叫了")
        self.assertEqual(len(fhc.received(self.hc, "t2")), 1, "叫过以后又叫了")
        demo = monitor.view("demo")
        self.assertEqual(demo.get("level"), "red", demo)
        self.assertIn("wake_unresponsive", self.reasons(demo))
        self.assertEqual(demo.get("checked_at"), "2025-06-15T15:16:41Z")
        self.assertNotIn("wake_unresponsive", self.reasons(monitor.view("other")), "回过话的领队也转红了")

    def test_after_a_restart_the_wake_ledger_still_turns_an_unanswered_lead_red(self):
        """demo 和 other 等满 20 分钟，第一个实例叫醒一次；随后看板重启（换一个实例，数据库关掉再打开）。新实例不再叫，
        按唤醒台账里的叫醒时刻复查：叫醒后差 1 秒到 10 分钟 demo 还不红，满 10 分钟没回话转红；other 叫醒后回过话，不转红。"""
        self.world["demo"]["metrics"] = {"waiting_blocked": True, "waiting_since": iso(T0 - 1200)}
        self.world["other"]["metrics"] = {"waiting_blocked": True, "waiting_since": iso(T0 - 1200)}
        first = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY))
        first.run_once(now=T0)
        for pane, project in (("t1", "demo"), ("t2", "other")):
            self.assertEqual(len(fhc.received(self.hc, pane)), 1, f"{project} 满 20 分钟该叫一次")
            self.assertEqual(len(store_db.lead_wake_recent(project)), 1, f"{project} 的唤醒台账里该有一条")

        store_db.close_db()
        store_db.open_db()
        self.world["other"]["metrics"]["last_response_at"] = iso(T0 + 30)
        second = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY))

        second.run_once(now=T0 + 599)
        demo = second.view("demo")
        self.assertNotEqual(demo.get("level"), "red", f"叫醒后还没满 10 分钟就转红了：{demo}")
        self.assertNotIn("wake_unresponsive", self.reasons(demo))

        second.run_once(now=T0 + 600)
        demo = second.view("demo")
        self.assertEqual(demo.get("level"), "red", f"重启后叫醒满 10 分钟没回话，没有转红：{demo}")
        self.assertIn("wake_unresponsive", self.reasons(demo))
        self.assertEqual(demo.get("checked_at"), "2025-06-15T15:16:40Z")
        self.assertNotIn("wake_unresponsive", self.reasons(second.view("other")), "叫醒后回过话的领队也转红了")
        for pane, project in (("t1", "demo"), ("t2", "other")):
            self.assertEqual(len(fhc.received(self.hc, pane)), 1, f"重启后 {project} 又被叫了一次")
            self.assertEqual(len(store_db.lead_wake_recent(project)), 1, f"重启后 {project} 的唤醒台账多了记录")


# ═══ 四个监控动作和只读实例（验收第 4、5 条） ═══════════════════════════


class ActionTest(InspectorCase):
    def setUp(self):
        super().setUp()
        stale_pr = [{"number": 31, "state": "OPEN", "title": "台账导出", "updated_at": iso(T0 - 7200)},
                    {"number": 32, "state": "OPEN", "title": "借还登记", "updated_at": iso(T0 - 7300)}]
        self.world["demo"]["metrics"] = {"open_prs": stale_pr}
        self.handover = _Recorder()
        self.mon = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY), handover=self.handover)

    def test_view_after_one_round(self):
        self.mon.run_once(now=T0)
        view = self.mon.view("demo")
        self.assertEqual(view.get("level"), "amber", view)
        self.assertEqual(self.reasons(view), ["stale_pr"])
        self.assertIs(view.get("dispatch_paused"), False)
        self.assertIs(view.get("merge_paused"), False)
        self.assertEqual(view.get("inspect_status"), "idle")
        self.assertEqual(view.get("checked_at"), T0_Z)
        other = self.mon.view("other")
        self.assertEqual((other.get("level"), self.reasons(other)), ("normal", []))

    def test_pause_and_resume_write_the_brake_file(self):
        self.mon.run_once(now=T0)
        self.mon.act("demo", "pause", pause_merge=True, now=T0 + 10)
        brake = read_dispatch_paused(self.coord)
        self.assertEqual((brake["paused"], brake["pause_merge"], brake["error"]), (True, True, None), brake)
        self.mon.run_once(now=T0 + 60)
        view = self.mon.view("demo")
        self.assertEqual((view.get("dispatch_paused"), view.get("merge_paused")), (True, True), view)
        self.assertFalse(read_dispatch_paused(self.other_coord)["paused"], "别的项目也被停了")

        self.mon.act("demo", "resume", now=T0 + 120)
        brake = read_dispatch_paused(self.coord)
        self.assertEqual((brake["paused"], brake["pause_merge"], brake["error"]), (False, False, None), brake)
        self.mon.run_once(now=T0 + 180)
        view = self.mon.view("demo")
        self.assertEqual((view.get("dispatch_paused"), view.get("merge_paused")), (False, False), view)

        self.mon.act("demo", "pause", now=T0 + 240)
        brake = read_dispatch_paused(self.coord)
        self.assertEqual((brake["paused"], brake["pause_merge"]), (True, False), "没勾「一并暂停自动合并」也停了合入")

    def test_ignore_silences_the_reason_and_survives_a_restart(self):
        self.mon.run_once(now=T0)
        self.mon.act("demo", "ignore", reason_key="stale_pr", now=T0 + 10)
        self.mon.run_once(now=T0 + 60)
        view = self.mon.view("demo")
        self.assertEqual((view.get("level"), self.reasons(view)), ("normal", []), view)

        again = self.monitor(available_models_fn=lambda: list(CLAUDE_ONLY), handover=self.handover)
        again.run_once(now=T0 + 120)
        view = again.view("demo")
        self.assertEqual((view.get("level"), self.reasons(view)), ("normal", []), "换一个实例忽略就不算数了")

    def test_handover_goes_to_the_handover_service(self):
        res = self.mon.act("demo", "handover", now=T0)
        self.assertEqual(self.handover.calls, ["demo"])
        self.assertEqual(res.get("status"), "triggered", res)

    def test_unknown_action_or_project_is_refused_and_changes_nothing(self):
        with self.assertRaises(ValueError):
            self.mon.act("demo", "explode", now=T0)
        with self.assertRaises(KeyError):
            self.mon.act("nope", "pause", now=T0)
        with self.assertRaises(KeyError):
            self.mon.request_inspect("nope", now=T0)
        self.assertFalse((self.coord / "dispatch-paused.json").exists())
        self.assertEqual(self.handover.calls, [])

    def test_readonly_instance_refuses_actions_and_sends_nothing(self):
        """先在可写的时候跑一轮（一切正常，什么都不开）；再到只读实例上：领队等了一小时（够叫醒），这一批新开了 3 张单
        （够开巡检），有不同家族的模型可用。动作被拒；这一轮不叫领队、不开巡检。"""
        self.world["demo"]["metrics"] = {}
        mon = self.monitor(handover=self.handover)
        mon.run_once(now=T0 - 60)
        self.assertEqual(self.launches(), [], "一切正常的一轮不该开巡检")

        self.world["demo"]["metrics"] = {"waiting_blocked": True, "waiting_since": iso(T0 - 3600)}
        self.world["demo"]["batch_issues"] = [61, 62, 63]
        with mock.patch.object(readonly, "ENABLED", True):
            with self.assertRaises(readonly.ReadOnlyRefused):
                mon.act("demo", "pause", pause_merge=True, now=T0)
            with self.assertRaises(readonly.ReadOnlyRefused):
                mon.request_inspect("demo", now=T0)
            mon.run_once(now=T0)
            self.assertEqual(mon.view("demo").get("inspect_status"), "idle", "只读实例开了巡检")
        self.assertFalse((self.coord / "dispatch-paused.json").exists(), "只读实例写了刹车文件")
        self.assertEqual(fhc.received(self.hc, "t1"), [], "只读实例叫了领队")
        self.assertEqual(store_db.lead_wake_recent("demo"), [])
        self.assertEqual(self.launches(), [], "只读实例开了巡检")
        self.assertEqual(self.handover.calls, [])



# ═══ 看板取数路径上的显示名脱敏（验收第 3 条） ═══════════════════════════


class BoardPathTest(InspectorCase):
    """不给 projects_fn：`LeadMonitor(poller)` 从看板现取项目表。两个没有仓库的项目，看板上显示的名字是工作区标签
    （BOARD_LABEL、OTHER_BOARD_LABEL），和检出目录名、工作区 id、领队名都不同。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"LEAD_STATE_DIR": str(self.lead_state)})
        env.start()
        self.addCleanup(env.stop)
        for tid, folder, label, lead_name, rows in (
            ("t3", "orchard-notes", BOARD_LABEL, "lead-orchard",
             [request_row("R1", "果园巡查记录", [21, 22], 2), request_row("R2", "工具借用表", [23], 1)]),
            ("t4", "millpond-log", OTHER_BOARD_LABEL, "lead-millpond",
             [request_row("R1", "水位日志", [8, 9], 2), request_row("R2", "闸门检修排班", [10], 2)]),
        ):
            root = self.tmp / "ws" / folder
            coord = root / ".scratch" / "coord"
            coord.mkdir(parents=True)
            (root / "README.md").write_text("# 记录\n\n日常巡查的记录。\n", encoding="utf-8")
            (coord / "requests.json").write_text(json.dumps(requests_doc(rows), ensure_ascii=False), encoding="utf-8")
            (coord / "decisions.md").write_text("- 先核对计划数再拆单\n- 评审连续失败时先停派单\n", encoding="utf-8")
            n = int(tid[1:])
            fhc.add_terminal(
                self.hc, str(root), tid=tid, name=lead_name, template="claude", status="idle",
                fg_name="claude", fg_argv=["claude"], fg_pid=4194601 + n * 2, pid=4194600 + n * 2, argv=["zsh"],
                screen="lead idle\n", labels={"orc.project": label},
            )
        hc_backend.forget_caches()
        snap = terminal.snapshot()
        self.poller = types.SimpleNamespace(
            lock=threading.Lock(), snap=snap, facts=None, tracker=Tracker(),
            board=board.build_board(snap, Tracker(), T0, None),
        )
        shown = {p.get("name"): p for p in self.poller.board.get("projects") or ()}
        for label, folder in ((BOARD_LABEL, "orchard-notes"), (OTHER_BOARD_LABEL, "millpond-log")):
            self.assertIn(label, shown, f"夹具没摆出看板上叫 {label} 的项目：{sorted(map(str, shown))}")
            self.assertIsNone(shown[label].get("repo"), f"{label} 该是没有仓库的项目")
            self.assertNotIn(label.lower(), (shown[label]["id"] + folder).lower(), "显示名和工作区 id、检出目录名撞了")
        self.ids = {label: shown[label]["id"] for label in (BOARD_LABEL, OTHER_BOARD_LABEL)}

    def board_monitor(self):
        return self.m.LeadMonitor(
            self.poller, available_models_fn=lambda: list(WITH_CODEX), state_dir=self.state_dir,
            inspect_timeout=30.0, interval=3600.0,
        )

    def test_lesson_learned_on_the_board_path_drops_the_board_display_name(self):
        """巡检 BOARD_LABEL 那个项目，输出里的规律带着它在看板上显示的名字：经验库里留下规律本身，不带这个名字。"""
        output = f"{CONCLUSION}\n规律：{BOARD_LABEL} 这类项目先核对计划数再拆单\n"
        fhc.add_reaction(self.hc, on="run", who=None, then=[dict(FINISH, screen=output)])
        monitor = self.board_monitor()
        project = self.ids[BOARD_LABEL]
        res = monitor.request_inspect(project, now=T0)
        self.assertTrue(res.get("started"), res)
        self.assertEqual(self.settle(monitor, project).get("inspect_status"), "done")
        self.assertEqual(len(self.launches()), 1, self.launches())

        learned = self.m.lessons(state_dir=self.state_dir)
        self.assertTrue(any("先核对计划数再拆单" in entry for entry in learned), f"规律没进经验库：{learned}")
        for entry in learned:
            self.assertNotIn(BOARD_LABEL.lower(), entry.lower(), f"经验库里还带着看板上的项目名：{entry!r}")

    def test_prompt_on_the_board_path_drops_other_projects_display_names(self):
        """经验库里有一条带着 OTHER_BOARD_LABEL 的规律（存的时候没给名字）：巡检 BOARD_LABEL 那个项目时，提示词里有这条
        规律的内容，但没有另一个项目在看板上显示的名字。"""
        self.m.remember_lesson(f"{OTHER_BOARD_LABEL} 这类项目评审连续失败时先停派单", names=(),
                               state_dir=self.state_dir, now=T0)
        self.assertTrue(any(OTHER_BOARD_LABEL in entry for entry in self.m.lessons(state_dir=self.state_dir)),
                        "夹具：这条规律存的时候不该去掉名字")
        fhc.add_reaction(self.hc, on="run", who=None, then=[FINISH])
        monitor = self.board_monitor()
        project = self.ids[BOARD_LABEL]
        self.assertTrue(monitor.request_inspect(project, now=T0 + 10).get("started"))
        self.assertEqual(self.settle(monitor, project).get("inspect_status"), "done")

        runs = self.launches()
        self.assertEqual(len(runs), 1, runs)
        shown = "\n".join(runs[0]["argv"][5:])  # run_ephemeral 外面那层 `sh -c <脚本> sh <程序>` 之后的参数
        self.assertIn("评审连续失败时先停派单", shown, "经验库里的规律没进提示词")
        self.assertNotIn(OTHER_BOARD_LABEL.lower(), shown.lower(), "提示词里带着别的项目在看板上显示的名字")

    def test_recent_lead_messages_reach_the_prompt_redacted(self):
        """#284：看板的 facts 里有这个项目领队最近说的话（leads）：巡检提示词里有它的脱敏摘要，引号里的原话去掉。"""
        said = "已派出三张单，正在等评审结果；领队转述「先别合」，所以合入先放着"
        wid = self.ids[BOARD_LABEL]
        facts = copy.deepcopy(NO_FACTS)
        facts["leads"] = {wid: {
            "fp": None, "last_you_at": iso(T0 - 900), "last_exchange": None, "pane": "t3",
            "last_lead": {"text": said, "at": iso(T0 - 300)},
            "messages": [{"text": "今天先把借还登记的单拆好", "at": iso(T0 - 1800)}, {"text": said, "at": iso(T0 - 300)}],
        }}
        with self.poller.lock:
            self.poller.facts = facts
            self.poller.board = board.build_board(self.poller.snap, Tracker(), T0, facts)
        fhc.add_reaction(self.hc, on="run", who=None, then=[FINISH])
        monitor = self.board_monitor()
        self.assertTrue(monitor.request_inspect(wid, now=T0).get("started"))
        self.assertEqual(self.settle(monitor, wid).get("inspect_status"), "done")
        runs = self.launches()
        self.assertEqual(len(runs), 1, runs)
        shown = "\n".join(runs[0]["argv"][5:])
        self.assertIn("已派出三张单，正在等评审结果", shown, "领队最近说的话没进提示词")
        self.assertNotIn("先别合", shown, "领队转述的原话没脱敏就进了提示词")
        self.assertNotIn(OTHER_BOARD_LABEL.lower(), shown.lower())



# ═══ #284：二层巡检上下文、定级汇入、板面字段、红灯推送、冷启动游标、看板取数的 20 分钟唤醒 ═══════════════
#
# 这一节定下的名字和格式（实现照这个来；其余见文件开头）：
#
# - 巡检程序的输出按行认，每行一个字段（行首可带 `- `）：`定级：normal|amber|red`、`结论：<一句话>`、
#   `依据：<一条事实>`（2–3 行）、`纠偏草稿：<给领队的一段话>`（可没有）、`规律：<跨项目规律>`（可没有、可多行）。
#   巡检提示词里要求它这样写（提示词里出现 `定级`、`结论`、`依据`、`纠偏草稿`、`规律：` 这几个字段名）。
# - 经验库只收 `规律：` 开头的行（`经验：`、`教训：`、`Lesson:`、没有前缀的整段都不收），最多存 50 条，超出时
#   先存的先丢；注入提示词的只有最近 10 条。
# - 巡检提示词还要带上：本项目 requests.json 的需求标题和进度（不带需求原话 `said`）、协调目录里 `lead.md` 和
#   `decisions.md` 的内容（引号里的原话照样脱敏去掉）、领队最近说的话的脱敏摘要（看板取数时来自 facts 的 leads），
#   以及一段以含「全机其他项目」的一行开头、中间没有空行的摘要：其他项目的进行中需求和阻塞情况，不带它们的项目名、
#   仓库名、看板显示名。
# - 最近一次巡检定级是 red/amber 时，`level` 至少升到这一级，`reasons` 里多一条 `key` 为 `direction_drift`、
#   `level` 同定级的原因；`act(project, "ignore", reason_key="direction_drift")` 能静音它，直到下一次巡检给出
#   不同的结论。`view` 多四个字段：`last_inspect_at`（巡检完成时刻，UTC `YYYY-MM-DDTHH:MM:SSZ`，取实例的 `clock`）、
#   `inspect_summary`（`结论：` 那一行）、`inspect_reasons`（`依据：` 各行，照原顺序）、`draft_nudge`（`纠偏草稿：`
#   那一行，经 `redact` 去掉项目的名字、网址、路径和引号里的原话）。巡检结果存在 `state_dir` 里，换一个实例照样有。
# - `LeadMonitor(..., send_push_fn=<可调用>)`：红灯推送的出口，调法和 `act.web_push_runner.send_urgent_push` 一样
#   （`send_push_fn(title, body)`）；不给时用 `send_urgent_push`。项目第一次（或因为新的原因、新的指纹）进红灯时推一次；
#   同一个红灯不再推，去重记在 `state_dir` 里，换一个实例也不重推。琥珀不推。
# - 冷启动：一个项目在 `state_dir` 里还没有巡检记录时，第一轮只把现有的 `batch_issues`、`merged` 记作基准并马上存下，
#   不把它们当新增去开巡检；换一个实例接着用这份基准。


DRIFT_SUMMARY = "方向偏离：最近三张单都在改导出模板，需求里的借还登记两天没有推进"
DRIFT_FACTS = ["第 41、42、43 号单都只改了导出模板", "借还登记那条需求两天没有新单"]
DRIFT_NUDGE = "先停下导出相关的单，回到借还登记需求，拆成两张单再派"
DRIFT_RULE = "连续三张单落在需求以外的模块时先回看需求清单"


def verdict(level, summary, facts, nudge=None, rules=()):
    """巡检程序照约定写出的结论。"""
    lines = [f"定级：{level}", f"结论：{summary}", *(f"依据：{fact}" for fact in facts)]
    if nudge is not None:
        lines.append(f"纠偏草稿：{nudge}")
    lines.extend(f"规律：{rule}" for rule in rules)
    return "\n".join(lines) + "\n"


def finished(output):
    return {"screen": output, "state": "finished", "exit_code": 0}


def monitor_validator():
    """看板 `lead.health.monitor` 的约定（严格：多出没登记的字段也算错）。"""
    return contract_check.Validator(
        {"$ref": "lead.json#/$defs/lead/properties/health/properties/monitor"}, base_dir=BOARD_SCHEMAS, strict=True)


class _PushRecorder:
    """红灯推送的替身（`send_push_fn`）：记下每次的 (title, body)，回一个发成功的结果。"""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, title, body, *args, **kwargs):
        with self._lock:
            self.calls.append((title, body))
        return {"sent": 1, "total": 1, "removed": 0}

    def count(self):
        with self._lock:
            return len(self.calls)


class PushCase(InspectorCase):
    def pushing_monitor(self, push, **kw):
        if "send_push_fn" not in inspect.signature(self.m.LeadMonitor.__init__).parameters:
            self.fail("LeadMonitor 还没有 send_push_fn 注入钩子：红灯推送没法在隔离状态下验证")
        return self.monitor(send_push_fn=push, **kw)

    def prompt_of(self, holding, index=-1):
        argv, kwargs = holding.calls[index]
        return "\n".join(argv) + "\n" + "\n".join(str(v) for v in (kwargs.get("env") or {}).values())


# ─── 经验库：只收 `规律：`、上限 50、注入最近 10 条（验收第 3 条） ───


class LessonRulesTest(PushCase):
    def test_only_rule_lines_reach_the_lesson_library(self):
        """每一行：巡检输出、经验库里该有的规律（各用一个新的监控目录）。"""
        rows = (
            ("没有前缀的短结论", "某单项目无前缀结论：首轮评审被跳过了\n", []),
            ("经验、教训、Lesson 前缀", "经验：评审前先核对计划数\n教训：别跳过首轮评审\nLesson: split large tickets\n", []),
            ("结构化结论里的规律行", verdict("amber", "首轮评审被跳过", DRIFT_FACTS, rules=[DRIFT_RULE]), [DRIFT_RULE]),
            ("带列表符号的规律行", "巡检结论：一切正常\n- 规律：评审连续失败时先停派单\n规律：拆单前先核对计划数\n",
             ["评审连续失败时先停派单", "拆单前先核对计划数"]),
        )
        fhc.add_reaction(self.hc, on="run", who=None, then=[finished(output) for _, output, _ in rows])
        for index, (label, _output, expected) in enumerate(rows):
            with self.subTest(case=label):
                state_dir = self.tmp / f"lessons-{index}"
                monitor = self.monitor(state_dir=state_dir)
                self.assertTrue(monitor.request_inspect("demo", now=T0 + index).get("started"))
                self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")
                self.assertEqual(self.m.lessons(state_dir=state_dir), expected, label)

    def test_the_library_keeps_the_latest_fifty(self):
        for n in range(1, 56):
            self.m.remember_lesson(f"巡检规律样本{n:02d}：评审前先核对计划数", state_dir=self.state_dir, now=T0 + n)
        stored = self.m.lessons(state_dir=self.state_dir)
        self.assertEqual(stored, [f"巡检规律样本{n:02d}：评审前先核对计划数" for n in range(6, 56)],
                         "经验库要按先进先出留最近 50 条")

    def test_the_prompt_carries_only_the_latest_ten_lessons(self):
        for n in range(1, 13):
            self.m.remember_lesson(f"巡检规律样本{n:02d}：评审前先核对计划数", state_dir=self.state_dir, now=T0 + n)
        holding = _HoldingRun()
        holding.release.set()
        monitor = self.monitor(run_ephemeral_fn=holding)
        self.assertTrue(monitor.request_inspect("demo", now=T0 + 60).get("started"))
        self.settle(monitor, "demo")
        prompt = self.prompt_of(holding)
        for n in range(3, 13):
            self.assertIn(f"巡检规律样本{n:02d}", prompt, f"最近 10 条里的第 {n} 条没进提示词")
        for n in (1, 2):
            self.assertNotIn(f"巡检规律样本{n:02d}", prompt, f"第 {n} 条不在最近 10 条里，却进了提示词")


# ─── 巡检提示词的上下文（验收第 3 条） ───


class PromptContextTest(PushCase):
    def setUp(self):
        super().setUp()
        (self.coord / "lead.md").write_text(
            "# 领队章程\n\nGoal: 把活动室借还登记做成可查的台账\n\nStanding answers:\n"
            "- 评审通过后的合并：领队转述「通过了就直接合进去」（2026-11-30）\n",
            encoding="utf-8",
        )
        (self.coord / "decisions.md").write_text(
            "- 2026-12-01 借还登记先做查询再做导出\n- 2026-12-02 导出模板等需求定了再动\n", encoding="utf-8")

    def inspect_prompt(self):
        holding = _HoldingRun()
        holding.release.set()
        monitor = self.monitor(run_ephemeral_fn=holding)
        self.assertTrue(monitor.request_inspect("demo", now=T0).get("started"))
        self.settle(monitor, "demo")
        self.assertEqual(holding.count(), 1)
        return self.prompt_of(holding)

    @staticmethod
    def other_projects_section(prompt):
        found = [part for part in prompt.split("\n\n") if "全机其他项目" in part]
        return found[0] if found else None

    def test_prompt_carries_requests_charter_decisions_and_asks_for_the_structured_verdict(self):
        prompt = self.inspect_prompt()
        for phrase, what in (
            ("活动室台账", "本项目 requests.json 的需求标题"),
            ("借还登记", "本项目 requests.json 的需求标题"),
            ("把活动室借还登记做成可查的台账", "lead.md"),
            ("借还登记先做查询再做导出", "decisions.md"),
            ("导出模板等需求定了再动", "decisions.md"),
        ):
            self.assertIn(phrase, prompt, f"提示词里没有{what}：{phrase}")
        self.assertNotIn("tidy the meeting room ledger", prompt, "需求原话进了提示词")
        self.assertNotIn("通过了就直接合进去", prompt, "lead.md 里引号中的原话进了提示词")
        for field in ("定级", "结论", "依据", "纠偏草稿", "规律："):
            self.assertIn(field, prompt, f"提示词没要求巡检写出「{field}」")

    def test_prompt_summarises_other_projects_without_their_names(self):
        busy = self.inspect_prompt()
        section_busy = self.other_projects_section(busy)
        self.assertIsNotNone(section_busy, "提示词里没有「全机其他项目」那段摘要")
        for value in (OTHER_REPO, OTHER_ACCOUNT, OTHER_LEAD["name"], str(self.other_checkout)):
            self.assertNotIn(value, busy, f"提示词里带着别的项目的 {value!r}")

        rows = [dict(request_row("R1", "灯笼清点", [5, 6], 3), state="done"),
                dict(request_row("R2", "花圃浇水记录", [7], 1), state="done")]
        (self.other_coord / "requests.json").write_text(json.dumps(requests_doc(rows), ensure_ascii=False),
                                                        encoding="utf-8")
        quiet = self.inspect_prompt()
        section_quiet = self.other_projects_section(quiet)
        self.assertIsNotNone(section_quiet, "提示词里没有「全机其他项目」那段摘要")
        self.assertNotEqual(section_busy, section_quiet, "别的项目的需求都做完了，摘要却没变")


# ─── 二层定级汇入、板面字段、忽略、换实例（验收第 4 条） ───


class DirectionDriftTest(PushCase):
    """巡检判出方向偏离：等级升红、原因里有 direction_drift、view 带四个新字段并合约定、推一次红灯。
    巡检开完就把可用模型换成只有 Claude 的，免得等级上升又自动开一轮巡检。"""

    def setUp(self):
        super().setUp()
        self.models = [list(WITH_CODEX)]
        self.now = [T0 + 30]
        self.push = _PushRecorder()
        self.mon = self.drift_monitor(self.push)

    def drift_monitor(self, push):
        return self.pushing_monitor(push, available_models_fn=lambda: list(self.models[0]),
                                    clock=lambda: self.now[0])

    def inspect(self, monitor, at):
        self.models[0] = list(WITH_CODEX)
        self.assertTrue(monitor.request_inspect("demo", now=at).get("started"))
        self.assertEqual(self.settle(monitor, "demo").get("inspect_status"), "done")
        self.models[0] = list(CLAUDE_ONLY)

    def red_nudge(self):
        return (f"{DRIFT_NUDGE}；参考 {SLUG} 在 {users_path('code', REPO_NAME)} 下的做法，"
                "领队转述「先别合」")

    def test_drift_turns_the_monitor_red_with_the_locked_fields(self):
        fhc.add_reaction(self.hc, on="run", who=None, then=[
            finished(verdict("red", DRIFT_SUMMARY, DRIFT_FACTS, nudge=self.red_nudge(), rules=[DRIFT_RULE]))])
        self.mon.run_once(now=T0)
        self.assertEqual(self.mon.view("demo").get("level"), "normal")
        self.inspect(self.mon, T0 + 10)
        self.mon.run_once(now=T0 + 60)
        view = self.mon.view("demo")

        self.assertEqual(view.get("level"), "red", view)
        drift = [r for r in view.get("reasons") or [] if r.get("key") == "direction_drift"]
        self.assertEqual(len(drift), 1, view)
        self.assertEqual(drift[0].get("level"), "red", drift)
        self.assertEqual(view.get("last_inspect_at"), "2025-06-15T15:07:10Z", "last_inspect_at 要是巡检完成的时刻")
        self.assertEqual(view.get("inspect_summary"), DRIFT_SUMMARY)
        self.assertEqual(view.get("inspect_reasons"), DRIFT_FACTS)
        nudge = view.get("draft_nudge") or ""
        self.assertIn(DRIFT_NUDGE, nudge, f"纠偏草稿没带出来：{view}")
        for value in (SLUG, ACCOUNT, REPO_NAME, "/Users/", "先别合"):
            self.assertNotIn(value, nudge, f"纠偏草稿没脱敏，还带着 {value!r}")
        self.assertEqual([p for p in monitor_validator().validate(view) if p[0] == "error"], [],
                         "monitor 那一块不合 board/lead.json 的约定")
        self.assertEqual(self.m.lessons(state_dir=self.state_dir), [DRIFT_RULE], "结构化结论里只有规律行能进经验库")

        self.wait_for("方向偏离亮红灯推一次", lambda: self.push.count() >= 1)
        self.mon.run_once(now=T0 + 120)
        self.mon.run_once(now=T0 + 180)
        self.assertEqual(self.push.count(), 1, "同一个红灯推了不止一次")
        title, body = self.push.calls[0]
        self.assertTrue(str(title).strip() and str(body).strip(), self.push.calls)

    def test_drift_red_and_its_push_survive_a_restart(self):
        fhc.add_reaction(self.hc, on="run", who=None, then=[
            finished(verdict("red", DRIFT_SUMMARY, DRIFT_FACTS, nudge=DRIFT_NUDGE))])
        self.mon.run_once(now=T0)
        self.inspect(self.mon, T0 + 10)
        self.mon.run_once(now=T0 + 60)
        self.wait_for("方向偏离亮红灯推一次", lambda: self.push.count() >= 1)

        push_again = _PushRecorder()
        again = self.drift_monitor(push_again)
        again.run_once(now=T0 + 120)
        view = again.view("demo")
        self.assertEqual(view.get("level"), "red", f"换一个实例方向偏离的红灯就没了：{view}")
        self.assertIn("direction_drift", self.reasons(view))
        self.assertEqual((view.get("inspect_summary"), view.get("inspect_reasons"), view.get("last_inspect_at")),
                         (DRIFT_SUMMARY, DRIFT_FACTS, "2025-06-15T15:07:10Z"), "换一个实例巡检结果没了")
        again.run_once(now=T0 + 180)
        self.assertEqual(push_again.count(), 0, "换一个实例又推了一次同一个红灯")
        self.assertEqual(self.push.count(), 1)

    def test_ignore_silences_drift_until_a_different_verdict(self):
        second = "方向偏离：借还登记的查询改成了批量导入，和需求不符"
        fhc.add_reaction(self.hc, on="run", who=None, then=[
            finished(verdict("red", DRIFT_SUMMARY, DRIFT_FACTS, nudge=DRIFT_NUDGE)),
            finished(verdict("red", second, ["第 44 号单把查询改成了批量导入", "需求里只要求按日期查询"],
                             nudge="先把第 44 号单退回，按需求只做按日期查询")),
        ])
        self.mon.run_once(now=T0)
        self.inspect(self.mon, T0 + 10)
        self.mon.run_once(now=T0 + 60)
        self.wait_for("方向偏离亮红灯推一次", lambda: self.push.count() >= 1)

        self.mon.act("demo", "ignore", reason_key="direction_drift", now=T0 + 120)
        self.mon.run_once(now=T0 + 180)
        view = self.mon.view("demo")
        self.assertEqual((view.get("level"), self.reasons(view)), ("normal", []), f"忽略以后方向偏离还亮着：{view}")

        self.now[0] = T0 + 330
        self.inspect(self.mon, T0 + 300)
        self.mon.run_once(now=T0 + 360)
        view = self.mon.view("demo")
        self.assertEqual(view.get("level"), "red", f"新的巡检结论又判方向偏离，忽略却还压着：{view}")
        self.assertIn("direction_drift", self.reasons(view))
        self.assertEqual(view.get("inspect_summary"), second)
        self.wait_for("新的方向偏离再推一次", lambda: self.push.count() >= 2)
        self.mon.run_once(now=T0 + 420)
        self.assertEqual(self.push.count(), 2)

    def test_amber_verdict_is_amber_without_a_push_and_normal_clears_it(self):
        amber = "方向有点偏：导出模板的单比计划多了一张"
        calm = "方向正常：三张单都在借还登记需求里"
        fhc.add_reaction(self.hc, on="run", who=None, then=[
            finished(verdict("amber", amber, ["计划两张导出单，实际开了三张", "多出的那张还没开始做"])),
            finished(verdict("normal", calm, ["三张单都挂在借还登记需求下", "评审都一轮通过"])),
        ])
        self.mon.run_once(now=T0)
        self.inspect(self.mon, T0 + 10)
        self.mon.run_once(now=T0 + 60)
        view = self.mon.view("demo")
        self.assertEqual(view.get("level"), "amber", view)
        drift = [r for r in view.get("reasons") or [] if r.get("key") == "direction_drift"]
        self.assertEqual([r.get("level") for r in drift], ["amber"], view)
        self.assertEqual(view.get("inspect_summary"), amber)
        self.assertIsNone(view.get("draft_nudge"), "没写纠偏草稿时 draft_nudge 是 null")

        self.now[0] = T0 + 330
        self.inspect(self.mon, T0 + 300)
        self.mon.run_once(now=T0 + 360)
        view = self.mon.view("demo")
        self.assertEqual((view.get("level"), self.reasons(view)), ("normal", []), view)
        self.assertEqual(view.get("inspect_summary"), calm)
        self.assertEqual(view.get("inspect_reasons"), ["三张单都挂在借还登记需求下", "评审都一轮通过"])
        self.assertEqual([p for p in monitor_validator().validate(view) if p[0] == "error"], [])
        self.assertEqual(self.push.count(), 0, "琥珀和正常都不该推红灯")


# ─── 一层红灯的推送去重（验收第 4 条） ───


class RedPushTest(PushCase):
    def test_first_red_pushes_once_and_the_same_red_never_again(self):
        """先琥珀（PR 久无进展）不推；连续三轮评审未通过进红推一次；之后几轮、换一个实例都不再推。"""
        stale_pr = [{"number": 31, "state": "OPEN", "title": "台账导出", "updated_at": iso(T0 - 7200)}]
        self.world["demo"]["metrics"] = {"open_prs": stale_pr}
        push = _PushRecorder()
        mon = self.pushing_monitor(push, available_models_fn=lambda: list(CLAUDE_ONLY))
        mon.run_once(now=T0)
        self.assertEqual(mon.view("demo").get("level"), "amber")
        self.assertEqual(push.count(), 0, "琥珀不该推红灯")

        fails = [{"project": "demo", "round": 2, "verdict": "FAIL", "timestamp": iso(T0 - 300 + 100 * i),
                  "issue": 11 + i} for i in range(3)]
        (self.lead_state / "review-stats.jsonl").write_text("".join(json.dumps(r) + "\n" for r in fails),
                                                            encoding="utf-8")
        mon.run_once(now=T0 + 60)
        self.assertEqual(mon.view("demo").get("level"), "red")
        self.wait_for("进红推一次", lambda: push.count() >= 1)
        mon.run_once(now=T0 + 120)
        mon.run_once(now=T0 + 180)
        self.assertEqual(push.count(), 1, "同一个红灯推了不止一次")

        push_again = _PushRecorder()
        again = self.pushing_monitor(push_again, available_models_fn=lambda: list(CLAUDE_ONLY))
        again.run_once(now=T0 + 240)
        self.assertEqual(again.view("demo").get("level"), "red")
        self.assertEqual(push_again.count(), 0, "换一个实例又推了一次同一个红灯")


# ─── 冷启动基准游标（验收第 4 条） ───


class ColdStartBaselineTest(InspectorCase):
    def test_backlog_at_boot_is_a_baseline_kept_across_restarts(self):
        """看板刚起：demo 这一批已有 3 张单、已合入 12 个。第一轮不开巡检；重启后这份基准还在：这一批再多 3 张新单才开
        一次；再重启，已合入再多 10 个又开一次。"""
        fhc.add_reaction(self.hc, on="run", who=None, then=[FINISH] * 4)
        self.world["demo"]["batch_issues"] = [41, 42, 43]
        self.world["demo"]["merged"] = list(range(1, 13))
        first = self.monitor()
        first.run_once(now=T0)
        self.settle(first, "demo")
        self.assertEqual(self.launches(), [], "冷启动第一轮把开机前就有的积压当新增，开了巡检")

        self.world["demo"]["batch_issues"] = [41, 42, 43, 51, 52, 53]
        second = self.monitor()
        second.run_once(now=T0 + 60)
        self.settle(second, "demo")
        self.assertEqual(len(self.launches()), 1, "重启后基准没了（又当一次冷启动），或新增的三张单没开巡检")

        self.world["demo"]["merged"] = list(range(1, 23))
        third = self.monitor()
        third.run_once(now=T0 + 120)
        self.settle(third, "demo")
        self.assertEqual(len(self.launches()), 2, "重启后已合入的基准没了，或新合入满 10 个没开巡检")


# ─── 看板取数的 20 分钟唤醒（验收第 2 条） ───

IDLE_FROM = T0 - 1199  # 领队从这一刻起空闲


class BoardWaitWakeTest(PushCase):
    """不给 projects_fn：`LeadMonitor(poller)` 从看板现取。快照、Tracker、看板都是真的（假 hc 摆终端，
    `terminal.snapshot()`、`Tracker.observe`、`board.build_board` 照看板每轮的做法算），项目表里不注 `waiting_since`。
    一个项目（看板上叫 BOARD_LABEL）：requests.json 里有进行中需求，领队在 IDLE_FROM 从干活变成空闲，此后一直空闲；
    没有待答问题和审批，没有在跑的工人和接力。文件开头那两个项目的领队一直在干活。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"LEAD_STATE_DIR": str(self.lead_state)})
        env.start()
        self.addCleanup(env.stop)
        for tid in ("t1", "t2"):
            fhc.set_status(self.hc, tid, "working")
        self.root = self.tmp / "ws" / "orchard-notes"
        self.board_coord = self.root / ".scratch" / "coord"
        self.board_coord.mkdir(parents=True)
        (self.root / "README.md").write_text("# 记录\n\n日常巡查的记录。\n", encoding="utf-8")
        self.write_requests("doing")
        (self.board_coord / "decisions.md").write_text("- 先核对计划数再拆单\n", encoding="utf-8")
        fhc.add_terminal(
            self.hc, str(self.root), tid="t3", name="lead-orchard", template="claude", status="working",
            fg_name="claude", fg_argv=["claude"], fg_pid=4194607, pid=4194606, argv=["zsh"],
            screen="lead working\n", labels={"orc.project": BOARD_LABEL},
        )
        self.facts = None
        self.tracker = Tracker()
        self.poller = types.SimpleNamespace(lock=threading.Lock(), snap=None, facts=None, tracker=self.tracker,
                                            board=None)
        self.clock_now = [IDLE_FROM - 600]
        self.refresh(IDLE_FROM - 600)
        fhc.set_status(self.hc, "t3", "idle")
        self.refresh(IDLE_FROM)
        found = [p["id"] for p in self.poller.board.get("projects") or ()
                 if (p.get("lead") or {}).get("name") == "lead-orchard"]
        self.assertEqual(len(found), 1, "夹具没摆出 lead-orchard 那个项目")
        self.project = found[0]

    def write_requests(self, state):
        rows = [dict(request_row("R1", "果园巡查记录", [21, 22], 2), state=state),
                dict(request_row("R2", "工具借用表", [23], 1), state=state)]
        (self.board_coord / "requests.json").write_text(json.dumps(requests_doc(rows), ensure_ascii=False),
                                                        encoding="utf-8")

    def refresh(self, now):
        """照看板每轮的做法重算一遍：读快照、记状态变化、建看板。"""
        hc_backend.forget_caches()
        snap = terminal.snapshot()
        self.tracker.observe(snap, now)
        with self.poller.lock:
            self.poller.snap = snap
            self.poller.facts = self.facts
            self.poller.board = board.build_board(snap, self.tracker, now, self.facts)
        self.clock_now[0] = now

    def board_monitor(self, push=None):
        """看板上那样建的监控（只给 poller）。push 给了就经 send_push_fn 接住红灯推送。"""
        kw = {}
        if push is not None:
            if "send_push_fn" not in inspect.signature(self.m.LeadMonitor.__init__).parameters:
                self.fail("LeadMonitor 还没有 send_push_fn 注入钩子：红灯推送没法在隔离状态下验证")
            kw["send_push_fn"] = push
        return self.m.LeadMonitor(
            self.poller, available_models_fn=lambda: list(CLAUDE_ONLY), state_dir=self.state_dir,
            inspect_timeout=30.0, interval=3600.0, clock=lambda: self.clock_now[0], **kw,
        )

    def step(self, monitor, now):
        self.refresh(now)
        monitor.run_once(now=now)
        return monitor.view(self.project) or {}

    def board_lead(self):
        for project in self.poller.board.get("projects") or ():
            if project.get("id") == self.project:
                return project.get("lead") or {}
        return {}

    def test_idle_lead_with_open_work_is_woken_once_at_twenty_minutes(self):
        mon = self.board_monitor()
        self.step(mon, T0)
        self.assertEqual(fhc.received(self.hc, "t3"), [], "空闲差 1 秒到 20 分钟就叫了领队")
        self.assertEqual(self.board_lead().get("status"), "idle", "夹具：领队该是空闲")

        self.step(mon, T0 + 1)
        got = fhc.received(self.hc, "t3")
        self.assertEqual(len(got), 1, f"有进行中需求、领队空闲满 20 分钟，该叫一次：{got}")
        self.assertTrue(got[0].startswith("【看板自动消息】"), got)
        self.assertEqual(len(store_db.lead_wake_recent(self.project)), 1, "唤醒没经 send_lead_wake（台账里没有记录）")
        for pane in ("t1", "t2"):
            self.assertEqual(fhc.received(self.hc, pane), [], "在干活的领队也被叫了")
        self.step(mon, T0 + 300)
        self.assertEqual(len(fhc.received(self.hc, "t3")), 1, "叫过以后又叫了")

    def test_unanswered_wake_turns_red_at_thirty_minutes_and_pushes_once(self):
        push = _PushRecorder()
        mon = self.board_monitor(push)
        self.step(mon, T0)
        self.step(mon, T0 + 1)
        self.assertEqual(len(fhc.received(self.hc, "t3")), 1, "空闲满 20 分钟该叫一次")

        view = self.step(mon, T0 + 600)
        self.assertNotEqual(view.get("level"), "red", f"叫醒后还没满 10 分钟就转红了：{view}")
        self.assertEqual(push.count(), 0)

        view = self.step(mon, T0 + 601)
        self.assertEqual(view.get("level"), "red", f"空闲满 30 分钟、叫醒后没推进，没有转红：{view}")
        self.assertIn("wake_unresponsive", self.reasons(view))
        self.wait_for("转红推一次", lambda: push.count() >= 1)
        self.step(mon, T0 + 700)
        self.assertEqual(push.count(), 1, "同一个红灯推了不止一次")
        self.assertEqual(len(fhc.received(self.hc, "t3")), 1, "叫过以后又叫了")

        store_db.close_db()
        store_db.open_db()
        push_again = _PushRecorder()
        again = self.board_monitor(push_again)
        view = self.step(again, T0 + 760)
        self.assertEqual(view.get("level"), "red", view)
        self.assertEqual(push_again.count(), 0, "换一个实例又推了一次同一个红灯")
        self.assertEqual(len(fhc.received(self.hc, "t3")), 1, "换一个实例又叫了一次")

    def assert_held_until_cleared(self, what, clear):
        """挡着的时候（空闲 20 分钟到 40 分钟多）一次也不叫；挡着的那件事一解除，就照常叫一次（对照：同一个夹具，
        只差这件事）。解除后再走 20 分钟，免得实现从解除那一刻重新计时。"""
        push = _PushRecorder() if "send_push_fn" in inspect.signature(self.m.LeadMonitor.__init__).parameters else None
        mon = self.board_monitor(push)
        for offset in (1, 700, 1300):
            view = self.step(mon, T0 + offset)
            self.assertNotIn("wake_unresponsive", self.reasons(view), what)
        self.assertEqual(fhc.received(self.hc, "t3"), [], f"{what}，不该当成失联叫领队")
        self.assertEqual(store_db.lead_wake_recent(self.project), [], what)

        clear()
        for offset in (1301, 2501):
            self.step(mon, T0 + offset)
        got = fhc.received(self.hc, "t3")
        self.assertEqual(len(got), 1, f"对照：{what}这件事解除以后，空闲满 20 分钟的领队该叫一次：{got}")
        self.assertEqual(len(store_db.lead_wake_recent(self.project)), 1, what)

    def test_lead_waiting_on_an_open_question_card_is_not_woken(self):
        self.facts = copy.deepcopy(NO_FACTS)
        self.facts["hook_asks"] = {"t3": {"id": "q1", "questions": [
            {"question": "先合并哪一张？", "options": [{"label": "先合第 21 号"}, {"label": "先合第 22 号"}]}]}}
        self.refresh(T0)
        self.assertEqual(self.board_lead().get("open_asks"), 1, "夹具：领队该有一张待答问题卡")

        def answered():
            self.facts = None

        self.assert_held_until_cleared("领队在等 Owner 回答问题", answered)

    def write_questions(self, status):
        """领队的 questions.json：一道题，状态是 status。照看板读这个文件的做法（`lead_questions.load`、
        `lead_questions.cards`，条目的样子同 `jobs/lead_reads.py` 的 `_questions_file_of`）放进 facts 的
        `lead_questions`；不摆 `hook_asks`，所以没有终端对话框。"""
        doc = {
            "version": lead_questions.VERSION,
            "lead": {"name": "lead-orchard", "pane": "t3"},
            "updated_at": iso(IDLE_FROM),
            "questions": [{
                "id": "Q1", "title": "先合并哪一张？", "reply": "choice", "status": status,
                "options": [{"key": "A", "label": "先合第 21 号"}, {"key": "B", "label": "先合第 22 号"}],
                "recommended": "A", "reason": "改动小", "asked_at": iso(IDLE_FROM),
            }],
        }
        path = self.board_coord / "questions.json"
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        parsed, error = lead_questions.load(path)
        self.assertIsNone(error, f"夹具：questions.json 该读得懂：{error}")
        self.facts = copy.deepcopy(NO_FACTS)
        self.facts["lead_questions"] = {self.project: {
            "present": True, "error": None, "path": str(path), "lead_pane": (parsed.lead or {}).get("pane"),
            "updated_at": parsed.updated_at, "cards": lead_questions.cards(parsed),
        }}

    def test_lead_waiting_on_an_open_question_in_its_questions_file_is_not_woken(self):
        """领队用 questions.json 问 Owner（现在的标准问法），没有终端对话框：挡住唤醒的只有看板领队那一行的
        `open_asks`（项目那一层没有这个字段）。"""
        self.write_questions("open")
        self.refresh(T0)
        lead = self.board_lead()
        self.assertEqual(lead.get("open_asks"), 1, "夹具：questions.json 里那道待答的题该算一道待答问题")
        self.assertFalse(lead.get("dialog"), "夹具：不该有终端对话框，挡住唤醒的得是 questions.json 里的题")
        self.assertNotIn("hook_asks", self.facts, "夹具：不该摆终端问题卡")

        push = _PushRecorder()
        mon = self.board_monitor(push)
        for offset in (1, 700, 1300):  # 空闲满 20 分钟、叫醒后本该转红的时刻、空闲 40 分钟多
            view = self.step(mon, T0 + offset)
            self.assertEqual(self.board_lead().get("open_asks"), 1, "夹具：题还没答")
            self.assertNotEqual(view.get("level"), "red", f"领队在等 Owner 答题，不该转红：{view}")
            self.assertNotIn("wake_unresponsive", self.reasons(view), "领队在等 Owner 答题，不该算失联")
        self.assertEqual(fhc.received(self.hc, "t3"), [], "领队在等 Owner 答题，不该当成失联叫领队")
        self.assertEqual(store_db.lead_wake_recent(self.project), [], "领队在等 Owner 答题，唤醒台账里不该有记录")
        self.assertEqual(push.count(), 0, f"领队在等 Owner 答题，不该推红灯：{push.calls}")

        self.write_questions("answered")
        for offset in (1301, 2501):  # 题答完后再空闲 20 分钟，免得实现从答完那一刻重新计时
            self.step(mon, T0 + offset)
        self.assertEqual(self.board_lead().get("open_asks"), 0, "夹具：题答完后不该再有待答问题")
        got = fhc.received(self.hc, "t3")
        self.assertEqual(len(got), 1, f"对照：题答完以后，空闲满 20 分钟的领队该叫一次：{got}")
        self.assertEqual(len(store_db.lead_wake_recent(self.project)), 1, "对照：唤醒该经 send_lead_wake")

    def test_lead_waiting_on_an_approval_is_not_woken(self):
        relay = {
            "issue": 21, "step": "woken", "woken_from": "merging", "pr": 57,
            "stage_times": {"wakes": [{"reason": "awaiting-approval", "woken_at": iso(IDLE_FROM), "resumed_at": None}]},
        }
        path = self.board_coord / "relay-21.json"
        path.write_text(json.dumps(relay), encoding="utf-8")
        self.assert_held_until_cleared("接力在等 Owner 批准合入", path.unlink)

    def test_lead_with_a_running_worker_is_not_woken(self):
        fhc.add_terminal(
            self.hc, str(self.root), tid="t5", name="orc-x21", template="claude", status="working",
            fg_name="claude", fg_argv=["claude"], fg_pid=4194611, pid=4194610, argv=["zsh"],
            screen="working\n", labels={"orc.project": BOARD_LABEL},
        )
        self.refresh(T0)
        workers = [a.get("name") for p in self.poller.board.get("projects") or () if p.get("id") == self.project
                   for a in p.get("all_agents") or () if a.get("status") == "working"]
        self.assertEqual(workers, ["orc-x21"], "夹具：项目里该有一个在干活的工人")
        self.assert_held_until_cleared("项目里还有工人在干活", lambda: fhc.set_status(self.hc, "t5", "done"))

    def test_lead_without_open_requests_is_not_woken(self):
        self.write_requests("done")
        self.assert_held_until_cleared("需求都做完了", lambda: self.write_requests("doing"))

if __name__ == "__main__":
    unittest.main()
