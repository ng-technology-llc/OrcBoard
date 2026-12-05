#!/usr/bin/env python3
"""orcboard doctor: say whether this machine can run the board end to end.

    orcboard doctor

Read-only: it writes no config, creates no file, starts and stops no service, and
never prints a secret value — the key lookup (keychain on macOS, Vault on Linux) is
judged by its exit code alone.
That is why the account pool is only checked for presence: `pool.py status` itself
writes a state directory and a lock file. Each check
prints one line starting with `ok:`, `missing:`, or `warn:`; any `missing:` makes
the command exit 1, and `warn:` never does.

The platform decides the autostart checks: macOS reads the launchd plist, Linux the
systemd user unit and linger (#2161). `ORCBOARD_PLATFORM` (`darwin` or `linux`)
pins it for tests that run doctor in a child process; otherwise the host decides.
"""

import getpass
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from common import lead_paths  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 or older: the python check reports it
    tomllib = None

MIN_PYTHON = (3, 11)
MIN_HERDR = (0, 9, 5)
TIMEOUT = 20
LAUNCHD_PLIST = Path("Library/LaunchAgents/orcboard.plist")
SYSTEMD_UNIT = Path(".config/systemd/user/orcboard.service")  # 和 #2160 的 orcboard autostart 同一个文件
PLATFORMS = ("darwin", "linux")
LINK = Path(".local/bin/orcboard")
SYNC_SOURCE = Path(".ng-skill-sync/sources")  # 技能仓库的副本在这下面，是带 tools/sync_skills.py 的那个目录
SETTINGS = Path(".claude/settings.json")  # Claude Code 的全机设置；答题钩子装在这里（#1385）
HOOK_MARK = "ask_card_hook.py"
HOOK_PATH_RE = re.compile(r'python3 "([^"]+)"')
CODEX_CONFIG = Path(".codex/config.toml")
CODEX_PROFILE = Path(".codex/modelproxy.config.toml")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
COMMANDS = (
    ("claude", "没在 PATH 上；装 Claude Code 后重开终端（docs/setup.md 第 1 步）"),
    ("gh", "没在 PATH 上；brew install gh（docs/setup.md 第 1 步）"),
    ("git", "没在 PATH 上；xcode-select --install（docs/setup.md 第 1 步）"),
    ("codex", "没在 PATH 上；装 Codex CLI 后重开终端（docs/setup.md 第 4 步）"),
)
LINUX_COMMANDS = (
    ("claude", "没在 PATH 上；装 Claude Code 后重开终端（docs/setup.md 第 1 步）"),
    ("gh", "不在 PATH 上；sudo apt install gh，或按 https://cli.github.com 安装（docs/setup.md 第 1 步）"),
    ("git", "不在 PATH 上；sudo apt install git（docs/setup.md 第 1 步）"),
    ("codex", "没在 PATH 上；装 Codex CLI 后重开终端（docs/setup.md 第 4 步）"),
)
HERDR_HINT = {
    "darwin": "没在 PATH 上；装 herdr 0.9.5 以上（或 hc）后重开终端（docs/setup.md 第 1 步）",
    "linux": "不在 PATH 上；按 https://herdr.dev 安装 herdr 0.9.5 以上（或装 hc）后重开终端（docs/setup.md 第 1 步）",
}


def _host_platform(variable, host):
    """`ORCBOARD_PLATFORM` when it names a known platform, else the host's (#2161)."""
    if variable in PLATFORMS:
        return variable
    return "darwin" if host == "darwin" else "linux"


# 模块级，测试可以覆盖；在调用时读，不当参数默认值写死
PLATFORM = _host_platform(os.environ.get("ORCBOARD_PLATFORM"), sys.platform)


@dataclass(frozen=True)
class Result:
    status: str
    name: str
    detail: str = ""

    def line(self):
        return f"{self.status}: {self.name}" + (f" — {self.detail}" if self.detail else "")


def ok(name, detail=""):
    return Result("ok", name, detail)


def missing(name, detail=""):
    return Result("missing", name, detail)


def warn(name, detail=""):
    return Result("warn", name, detail)


def which(name):
    return shutil.which(name)


def run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, **kwargs)


def _call(runner, cmd):
    """Run one probe; a broken executable or a timeout is a missing tool, not a crash."""
    try:
        return runner(cmd)
    except (OSError, subprocess.SubprocessError):
        return None


def run_quietly(cmd, timeout=None, cwd=None):
    """Run a command for its exit code alone: its output is never captured, so a key cannot be stored."""
    kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if cwd is not None:
        kwargs["cwd"] = cwd
    return subprocess.run([str(part) for part in cmd], **kwargs)


def _text(out):
    return (out.stdout or "") + (out.stderr or "")


def _first_line(out):
    lines = [line.strip() for line in _text(out).splitlines() if line.strip()]
    return lines[0] if lines else ""


def _version(text):
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in found.groups()) if found else None


def _join(version):
    return ".".join(str(part) for part in version)


def check_python(version_info):
    version = _join(tuple(version_info)[:3])
    if tuple(version_info)[:2] >= MIN_PYTHON:
        return ok("python", version)
    return missing("python", f"{version} 太旧，需要 3.11 以上（用到 tomllib）；装 3.11 后重开终端")


def _terminal():
    """Import orc.base.terminal on demand so standalone copies without orc/ can still run other checks."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from orc.base import terminal
    return terminal


def check_herdr(which_fn, runner=None, platform="darwin", *, health_fn=None, env=None):
    """herdr or hc present, new enough, and its server reachable. `runner` is unused: the base runs them."""
    herdr_path = which_fn("herdr")
    hc_path = which_fn("hc")
    if not herdr_path and not hc_path:
        return [missing("herdr", HERDR_HINT[platform])]
    try:
        terminal = _terminal()
    except ImportError:
        return [missing("herdr", "底座导入失败，无法检查 herdr")]
    health = (terminal.health if health_fn is None else health_fn)()
    version = _version(health.version)
    env_map = os.environ if env is None else env
    use_hc = bool(hc_path) and (
        not herdr_path
        or bool(env_map.get("HC_TERMINAL_ID"))
        or (bool(health.server_ok) and version is not None and version < MIN_HERDR)
    )
    if use_hc:
        if version is None:
            if health.detail == "readonly":
                return [warn("hc", "只读开关开着，没有查 hc 版本和服务")]
            reason = f"{hc_path} --version：{health.detail}" if health.detail else f"{hc_path} --version 没有 x.y.z"
            return [missing("hc", f"读不出 hc 版本（{reason}）；跑不起来就重装 hc")]
        found = ok("hc", _join(version))
        if health.server_ok:
            return [found, ok("hc server", "hc server status 连上了")]
        if health.detail == "readonly":
            return [found, warn("hc server", "只读开关开着，没有查 hc 服务")]
        return [
            found,
            missing(
                "hc server",
                f"hc server status 失败（{health.detail or '连不上'}），连不上服务；先运行 hc server start",
            ),
        ]

    if version is None:
        if health.detail == "readonly":
            return [warn("herdr", "只读开关开着，没有查 herdr 版本和服务")]
        reason = f"{herdr_path} --version：{health.detail}" if health.detail else f"{herdr_path} --version 没有 x.y.z"
        return [missing("herdr", f"读不出版本（{reason}）；需要 0.9.5 以上，跑不起来就重装")]
    if version < MIN_HERDR:
        return [missing("herdr", f"{_join(version)} 太旧，需要 0.9.5 以上；运行 herdr update")]
    found = ok("herdr", _join(version))
    if health.server_ok:
        return [found, ok("herdr server", "herdr status 连上了")]
    if health.detail == "readonly":
        return [found, warn("herdr server", "只读开关开着，没有查 herdr 服务")]
    return [found, missing("herdr server",
                           f"herdr status 失败（{health.detail or '连不上'}），连不上服务；先启动 Herdr（docs/setup.md 第 1 步）")]


def check_commands(which_fn, platform="darwin"):
    results = []
    for name, hint in (LINUX_COMMANDS if platform == "linux" else COMMANDS):
        path = which_fn(name)
        results.append(ok(name, str(path)) if path else missing(name, hint))
    return results


def check_node(repo, which_fn, runner):
    """Node.js present and version >= 20 when ui/package.json exists."""
    if not (repo / "ui" / "package.json").exists():
        return []
    path = which_fn("node")
    if not path:
        return [warn("node", "没在 PATH 上；装 Node.js 20 以上（https://nodejs.org）后重开终端")]
    out = _call(runner, [path, "--version"])
    if out is None:
        return [warn("node", f"{path} --version 跑不起来；重装 Node.js 20 以上")]
    if out.returncode != 0:
        return [warn("node", f"{path} --version 退出码 {out.returncode}；重装 Node.js 20 以上")]
    version = _version(_text(out))
    if version is None:
        return [warn("node", f"读不出版本（{path} --version 没有 x.y.z）；需要 20 以上")]
    if version[0] < 20:
        return [warn("node", f"{_join(version)} 太旧，需要 20 以上；升级 Node.js 后重开终端")]
    return [ok("node", _join(version))]


def check_ui_dist(repo, runner):
    """Check if compiled UI assets match HEAD:ui."""
    if not (repo / "ui" / "package.json").exists():
        return []
    out = _call(runner, ["git", "-C", str(repo), "rev-parse", "HEAD:ui"])
    if out is None or getattr(out, "returncode", 1) != 0:
        return []
    raw_stdout = getattr(out, "stdout", "") or ""
    if isinstance(raw_stdout, bytes):
        raw_stdout = raw_stdout.decode("utf-8", errors="replace")
    head_tree = raw_stdout.strip()
    if not head_tree:
        return []
    import web.ui_dist
    current_ver = web.ui_dist.current_version()
    if not current_ver:
        return [warn("ui dist", f"产物尚未生成，落后于 HEAD:ui（{head_tree[:7]}）；运行 orcboard ui-build 编译")]
    if current_ver != head_tree:
        return [warn("ui dist", f"产物（{current_ver[:7]}）落后于 HEAD:ui（{head_tree[:7]}）；运行 orcboard ui-build 编译")]
    return [ok("ui dist", f"产物版本与 HEAD:ui 一致（{head_tree[:7]}）")]


def _github():
    """Import orc.base.github on demand so standalone copies without orc/ can still run other checks."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from orc.base import github
    return github


def check_gh_auth(which_fn, gh_call=None):
    if not which_fn("gh"):
        return [missing("gh auth", "先装 gh，再 gh auth login")]
    try:
        github = _github()
    except ImportError:
        return [missing("gh auth", "底座导入失败，无法检查 gh auth status")]
    call = github.call if gh_call is None else gh_call
    try:
        out = call(["auth", "status"], timeout=TIMEOUT)
    except github.GitHubError as exc:
        if exc.kind == "readonly":
            return [warn("gh auth", "只读开关开着，没有查 gh 登录")]
        out = None
    if out is not None and out.returncode == 0:
        return [ok("gh auth", "gh auth status 通过")]
    code = "跑不起来" if out is None else f"退出码 {out.returncode}"
    return [missing("gh auth", f"gh auth status {code}；运行 gh auth login（docs/setup.md 第 5 步）")]


def git_common_dir(path, runner):
    """The shared Git directory of a checkout or worktree, or None outside Git."""
    out = _call(runner, ["git", "-C", str(path), "rev-parse", "--git-common-dir"])
    if out is None or out.returncode != 0:
        return None
    raw = Path(_first_line(out))
    return Path(os.path.realpath(raw if raw.is_absolute() else Path(path) / raw))


def check_link(home, repo, runner):
    """The command on PATH must start this repository, from any of its worktrees."""
    link = home / LINK
    target = repo / "orcboard"
    if not link.exists():
        return [missing("orcboard link", f"{link} 不存在；ln -s \"<本仓库>/orcboard\" {link}（docs/setup.md 第 2 步）")]
    linked = Path(os.path.realpath(link))
    if linked == Path(os.path.realpath(target)):
        return [ok("orcboard link", str(link))]
    ours = git_common_dir(repo, runner)
    theirs = git_common_dir(linked.parent, runner) if linked.is_file() else None
    if ours is not None and ours == theirs:
        return [ok("orcboard link", f"{link} → {linked}（同一仓库的另一个检出）")]
    return [missing("orcboard link", f"{link} 指向 {linked}，不是本仓库的 {target}；改指过来")]


def check_path_orcboard(which_fn, repo, runner):
    """`orcboard` on PATH must resolve to this repository's main checkout, not a worktree."""
    path = which_fn("orcboard")
    if not path:
        return [warn("orcboard on PATH", "PATH 上找不到 orcboard；领队脚本会改去找家目录下的链接（docs/setup.md 第 2 步）")]
    found = Path(os.path.realpath(path)).parent
    ours = git_common_dir(repo, runner)
    if ours is None or ours.name != ".git":
        return [warn("orcboard on PATH", "算不出主检出")]
    main_checkout = ours.parent
    if found == main_checkout:
        return [ok("orcboard on PATH", str(found))]
    if git_common_dir(found, runner) == ours:
        return [warn("orcboard on PATH",
                     f"PATH 上的 orcboard 指向工作树 {found}，不是主检出 {main_checkout}；领队脚本会用这个工作树里的底座")]
    return [missing("orcboard on PATH", f"PATH 上的 orcboard 指向 {found}，不是本仓库")]


def check_hooks_path(repo, runner):
    """#2760: the board checkout must run the repository's hooks, or commits and pushes skip the privacy gate.

    A warning, not missing: the board runs without it and a fresh clone has it unset.
    """
    out = _call(runner, ["git", "-C", str(repo), "config", "--get", "core.hooksPath"])
    value = _first_line(out) if out is not None and out.returncode == 0 else ""
    if value == ".githooks":
        return [ok("git hooks", "core.hooksPath 是 .githooks")]
    state = f"core.hooksPath 是 {value}" if value else "core.hooksPath 没有设"
    return [warn("git hooks", f"{state}，提交和推送前的隐私扫描不会跑；在 {repo} 里运行 git config core.hooksPath .githooks")]


def check_launchd(home, repo, python, runner):
    plist = home / LAUNCHD_PLIST
    if not plist.is_file():
        return [missing("launchd plist", f"{plist} 不存在；orcboard autostart on 会写它")]
    out = _call(runner, [python, str(repo / "orcboard"), "status"])
    if out is None:
        return [ok("launchd plist", str(plist)), missing("board running", "orcboard status 跑不起来")]
    if out.returncode == 0 and _text(out).lstrip().startswith("在运行"):
        return [ok("launchd plist", str(plist)), ok("board running", _first_line(out))]
    return [ok("launchd plist", str(plist)),
            missing("board running", "没有在运行；orcboard start 起一次，常开用 orcboard autostart on")]


def check_systemd(home, repo, python, runner, which_fn):
    """Linux autostart: the user unit #2160 writes, linger so it starts without a login, and the board running.

    Read-only: it looks at the file, asks loginctl, and runs `orcboard status`; it never enables anything.
    """
    unit = home / SYSTEMD_UNIT
    if not unit.is_file():
        return [missing("systemd unit", f"{unit} 不存在；orcboard autostart on 会写它")] + check_linger(which_fn, runner)
    results = [ok("systemd unit", str(unit))] + check_linger(which_fn, runner)
    out = _call(runner, [python, str(repo / "orcboard"), "status"])
    if out is None:
        return results + [missing("board running", "orcboard status 跑不起来")]
    if out.returncode == 0 and _text(out).lstrip().startswith("在运行"):
        return results + [ok("board running", _first_line(out))]
    return results + [missing("board running", "不在运行；orcboard start 起一次，常开用 orcboard autostart on")]


def check_linger(which_fn, runner):
    """`loginctl show-user <user> -p Linger --value` must say yes, or the user unit stops at logout and after a reboot."""
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = ""
    path = which_fn("loginctl")
    if not path or not user:
        return [warn("linger", "loginctl 跑不起来，无法确定 linger；重启后看板可能不会自己起来")]
    out = _call(runner, [path, "show-user", user, "-p", "Linger", "--value"])
    if out is None or out.returncode != 0:
        code = "跑不起来" if out is None else f"退出码 {out.returncode}"
        return [warn("linger", f"loginctl show-user {code}，无法确定 linger；重启后看板可能不会自己起来")]
    if _first_line(out) == "yes":
        return [ok("linger", f"{user} 已开 linger")]
    return [missing("linger", f"{user} 未开 linger，重启或退出登录后看板不会自己起来；"
                              f"sudo loginctl enable-linger {user} 打开")]


def check_skills(home, *, repo=None, env=None, herdr_active=False):
    results = []
    lead_res = lead_paths.resolve_builtin_skill(
        lead_paths.SKILL_LEAD,
        "SKILL.md",
        repo_dir=repo,
        home=home,
        env=env,
    )
    if lead_res.found:
        results.append(ok("skill lead", str(lead_res.path)))
    else:
        results.append(
            missing(
                "skill lead",
                f"{lead_res.format_missing()}；在检出内运行或同步到 ~/.claude/skills、~/.codex/skills、~/.agents/skills（docs/setup.md 第 3 步）",
            )
        )

    if herdr_active:
        herdr_res = lead_paths.herdr_skill_resolution(home=home, env=env)
        if herdr_res.found:
            results.append(ok("skill herdr", str(herdr_res.path)))
        else:
            results.append(
                warn(
                    "skill herdr",
                    f"{herdr_res.format_missing()}；当前使用旧 herdr 环境，按需补齐或切到 hc 底座",
                )
            )

    pool_res = lead_paths.pool_script_resolution(home=home, env=env)
    if pool_res.found:
        results.append(ok("skill account-pool", str(pool_res.path)))
    else:
        results.append(
            missing(
                "skill account-pool",
                f"{pool_res.format_missing()}；同步到 ~/.claude/skills、~/.codex/skills、~/.agents/skills 或设 {lead_paths.ENV_POOL_PY}（docs/setup.md 第 3 步）",
            )
        )
    return results


def check_roles(home, python, runner, *, repo=None, env=None):
    res = lead_paths.resolve_builtin_skill(
        lead_paths.SKILL_LEAD,
        lead_paths.ROLES_REL,
        env_var=lead_paths.ENV_ROLES_PY,
        repo_dir=repo,
        home=home,
        env=env,
    )
    if not res.found or res.path is None:
        return [missing("lead roles", f"{res.format_missing()}；先检出或投递 lead 技能（docs/setup.md 第 3 步）")]
    script = res.path
    out = _call(runner, [python, str(script), "check"])
    if out is not None and out.returncode == 0:
        return [ok("lead roles", _first_line(out) or "roles.py check 通过")]
    code = "跑不起来" if out is None else f"退出码 {out.returncode}"
    return [missing("lead roles", f"roles.py check {code}；看 python3 {script} show 的输出")]


def _load_toml(path):
    """(data, error) — error is a one-line reason and never the file's contents."""
    if tomllib is None:
        return None, "这个 Python 没有 tomllib"
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle), ""
    except FileNotFoundError:
        return None, f"{path} 不存在"
    except (tomllib.TOMLDecodeError, OSError) as exc:
        return None, f"{path} 读不了：{type(exc).__name__}"


def _provider_conflicts(data):
    """Provider ids that set env_key and auth at once; Codex refuses to start on those."""
    providers = data.get("model_providers") or {}
    return [name for name, cfg in providers.items()
            if isinstance(cfg, dict) and "env_key" in cfg and "auth" in cfg]


def check_codex_config(home):
    data, error = _load_toml(home / CODEX_CONFIG)
    if data is None:
        return [missing("codex config", error + "；按 docs/setup.md 第 4 步写一份")]
    conflicts = _provider_conflicts(data)
    if conflicts:
        return [missing("codex config", f"model_providers.{conflicts[0]} 同时设了 env_key 和 auth，Codex 会拒绝启动；二选一")]
    provider = data.get("model_provider")
    providers = data.get("model_providers") or {}
    if not isinstance(provider, str) or not provider:
        return [missing("codex config", "没有设置 model_provider；按 docs/setup.md 第 4 步选一个 provider")]
    if provider not in providers:
        return [missing("codex config", f"默认 provider {provider} 在 model_providers 里没有定义")]
    return [ok("codex config", f"默认 provider {provider}")]


def check_codex_profile(home):
    path = home / CODEX_PROFILE
    data, error = _load_toml(path)
    if data is None:
        return [missing("codex modelproxy profile", error + "；worker 用它启动，按 docs/setup.md 第 4 步写")]
    conflicts = _provider_conflicts(data)
    if conflicts:
        return [missing("codex modelproxy profile", f"model_providers.{conflicts[0]} 同时设了 env_key 和 auth，Codex 会拒绝启动；二选一")]
    return [ok("codex modelproxy profile", str(path))]


def _provider_name(data):
    provider = data.get("model_provider")
    return provider if isinstance(provider, str) else ""


def _base_url_host(base_url):
    """The host of a provider base_url, written with or without a scheme."""
    if not isinstance(base_url, str) or not base_url.strip():
        return ""
    text = base_url.strip()
    if "://" not in text:
        text = "//" + text
    return (urllib.parse.urlsplit(text).hostname or "").lower()


def check_codex_default_provider(home):
    """config.toml's default provider must be the one the worker profile ends up with.

    CC Switch takes over Codex by rewriting `~/.codex/config.toml`; worker sessions start
    with `--profile modelproxy`, so `codex resume` on one then fails with
    `modelProviderMismatch`. A missing or unreadable profile is left to its own check.
    """
    data, _ = _load_toml(home / CODEX_CONFIG)
    if data is None:
        return []
    default = _provider_name(data)
    if not default:
        return []
    profile, _ = _load_toml(home / CODEX_PROFILE)
    if profile is None:
        return []
    worker = _provider_name(profile) or default
    if worker == default:
        return [ok("codex default provider", f"{default}，和 worker profile 一致")]
    detail = (f"默认是 {default}，worker 用的是 {worker}；恢复 worker 会话会报 modelProviderMismatch，"
              f"把默认改成 {worker}")
    providers = data.get("model_providers") or {}
    provider = providers.get(default) if isinstance(providers, dict) else None
    base_url = provider.get("base_url") if isinstance(provider, dict) else None
    if _base_url_host(base_url) in LOOPBACK_HOSTS:
        detail += "；base_url 指向本机，可能是 CC Switch 接管了 Codex"
    return [warn("codex default provider", detail)]


def resolve_auth_program(command, cwd, which_fn=which):
    """Resolve auth.command the way Codex does: absolute as is, a relative path against cwd, a bare name on PATH.

    Codex runs the command without a shell, so `~` is not expanded (codex-rs
    `resolve_provider_auth_program`). A leading `~` is therefore a configuration
    error, which this returns as `None` plus the reason.
    """
    text = str(command)
    if text.startswith("~"):
        return None, "Codex 不展开 ~，这里要写绝对路径"
    path = Path(text)
    if path.is_absolute():
        return path, ""
    if len(path.parts) > 1:
        return Path(cwd) / path, ""
    found = which_fn(text)
    return (Path(found), "") if found else (None, f"{text} 不在 PATH 上")


def check_codex_auth(home, runner, quiet_runner=run_quietly, which_fn=which, platform="darwin", *, env=None):
    """Run auth.command for its exit code only: its output is the key and stays unread."""
    data, error = _load_toml(home / CODEX_CONFIG)
    if data is None:
        return [missing("codex auth command", error + "；取不到 auth.command")]
    providers = data.get("model_providers") or {}
    wanted = [data.get("model_provider")]
    profile, _ = _load_toml(home / CODEX_PROFILE)
    if profile is not None:
        wanted.append(profile.get("model_provider"))
    auth = None
    for name in wanted:
        cfg = providers.get(name) if isinstance(name, str) else None
        if isinstance(cfg, dict) and isinstance(cfg.get("auth"), dict):
            auth = cfg["auth"]
            break
    if auth is None:
        return [warn("codex auth command", f"默认 provider {wanted[0]} 和 worker profile 都没有 auth.command；若它们靠别的凭据取 key，忽略这一行")]
    command = auth.get("command")
    if not command:
        return [warn("codex auth command", "provider 的 auth 没有 command；若它靠别的凭据取 key，忽略这一行")]
    cwd = lead_paths.expand_user_path(str(auth.get("cwd") or "."), home=home, env=env)
    program, reason = resolve_auth_program(command, cwd, which_fn)
    if program is None:
        return [missing("codex auth command", f"{reason}；按 docs/setup.md 第 4 步改成绝对路径")]
    if not program.exists():
        return [missing("codex auth command", f"{program} 不存在；检查 auth.command 指向的取 key 脚本")]
    extra = auth.get("args")
    cmd = [str(program)] + ([str(part) for part in extra] if isinstance(extra, list) else [])
    try:
        declared = float(auth.get("timeout_ms") or 5000)
    except (TypeError, ValueError):
        declared = 5000.0
    seconds = max(TIMEOUT, int(declared / 1000) + 5)
    try:
        result = quiet_runner(cmd, cwd=str(cwd), timeout=seconds)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None:
        return [missing("codex auth command", f"{program} 跑不起来；检查它有没有执行权限")]
    if result.returncode == 0:
        return [ok("codex auth command", f"{program} 退出 0（值不读取）")]
    if platform == "linux":
        vault_res = lead_paths.vault_script_resolution(home=home, env=env)
        vault_hint = (
            f"跑 python3 {vault_res.path} check-access 看原因"
            if vault_res.path is not None
            else f"{vault_res.format_missing()}，请按 vault-project-secrets 配置"
        )
        return [missing("codex auth command", f"auth.command 退出码 {result.returncode}；取 key 的脚本经 Vault 取值失败；"
                                              f"{vault_hint}（docs/setup.md 第 4 步）")]
    return [missing("codex auth command", f"auth.command 退出码 {result.returncode}；钥匙串里没有这个条目时按 docs/setup.md 第 4 步补")]


SELF_MANAGED_SKILLS = (lead_paths.SKILL_LEAD, lead_paths.SKILL_CATCHUP)


def _self_installed_skills(home):
    """Return [(root_rel_str, skill, project_commit)] for valid orcboard self-installed skills under home."""
    found = []
    for root_rel, root_dir in zip(lead_paths.INSTALLED_SKILL_ROOT_RELS, lead_paths.installed_skill_roots(home=home)):
        root_label = "/".join(root_rel)
        for skill in SELF_MANAGED_SKILLS:
            marker = root_dir / skill / ".ng-managed.json"
            if not marker.is_file():
                continue
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("managed_by") != "orcboard":
                continue
            commit = data.get("project_commit")
            if isinstance(commit, str) and commit.strip():
                found.append((root_label, skill, commit.strip()))
    return found


def _format_self_installed(self_installed):
    versions = sorted({commit[:7] for _root, _skill, commit in self_installed})
    roots = list(dict.fromkeys(f"~/{root}" for root, _skill, _commit in self_installed))
    return f"OrcBoard 自装托管（版本 {'、'.join(versions)}；位置：{'、'.join(roots)}）"


def check_skill_sync(home, python, runner):
    """Report self-installed orcboard skills and/or call the external skills repository's read-only check.

    `--repo` matters: run against a stale shared checkout, the same command reads an old
    catalog and reports skills as misplaced.
    """
    self_installed = _self_installed_skills(home)
    found = sorted(path for path in (home / SYNC_SOURCE).glob("*/tools/sync_skills.py") if path.is_file())
    if not found:
        if self_installed:
            return [ok("skill sync", _format_self_installed(self_installed))]
        return [warn("skill sync", f"{home / SYNC_SOURCE} 下没有带 tools/sync_skills.py 的目录，它由技能仓库提供；"
                                   "clone 技能仓库并跑 tools/sync_sources.py --prepare 后再查")]
    results = []
    if self_installed:
        results.append(ok("skill self-install", _format_self_installed(self_installed)))
    if len(found) > 1:
        names = "、".join(path.parent.parent.name for path in found)
        return results + [warn("skill sync", f"{home / SYNC_SOURCE} 下带 tools/sync_skills.py 的目录有 {len(found)} 个（{names}），"
                                   "不知道该用哪个；只留技能仓库那个后再查")]
    script = found[0]
    root = script.parent.parent
    out = _call(runner, [python, str(script), "--repo", str(root), "--home", str(home), "--check"])
    if out is not None and out.returncode == 0:
        return results + [ok("skill sync", "sync_skills.py --check 通过")]
    code = "跑不起来" if out is None else f"退出码 {out.returncode}"
    return results + [warn("skill sync", f"sync_skills.py --check {code}，由技能仓库负责；跑 python3 {script} --repo {root} --check 看详情")]


def check_account_pool(home, *, env=None):
    """Presence only: `pool.py status` is not read-only, it creates the state dir and a lock file.

    The pool itself is the skills repository's business; this line just says the lead has the
    tool it dispatches through.
    """
    res = lead_paths.pool_script_resolution(home=home, env=env)
    if not res.found:
        return [warn("account pool", f"{res.format_missing()}，由 account-pool 技能提供（docs/setup.md 第 3 步）")]
    return [ok("account pool", str(res.path))]


def check_answer_hook(home):
    """#1385: whether the answer-card hook is in the machine's Claude Code settings. Read-only.

    The same marker and path shape as `orcboard hooks` (which writes); this only reads. The file's
    contents never reach the output, because settings can hold secrets.
    """
    path = home / SETTINGS
    if not path.is_file():
        return [warn("answer hook", f"{path} 不存在；orcboard hooks on 装上（没装时提问只能在终端答，看板画不出原生卡）")]
    try:
        data = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
    except (OSError, ValueError):
        data = None
    hooks_value = data.get("hooks", {}) if isinstance(data, dict) else None
    groups = hooks_value.get("PermissionRequest", []) if isinstance(hooks_value, dict) else None
    if not isinstance(groups, list):
        return [warn("answer hook", f"{path} 读不懂，没改它；修好后跑 orcboard hooks status")]
    commands = [hook.get("command", "") for group in groups if isinstance(group, dict)
                for hook in (group.get("hooks") or []) if isinstance(hook, dict)]
    ours = [command for command in commands if HOOK_MARK in str(command)]
    if not ours:
        return [warn("answer hook", f"{path} 里没有答题钩子；orcboard hooks on 装上（没装时提问只能在终端答）")]
    found = HOOK_PATH_RE.search(str(ours[0]))
    script = Path(found.group(1)) if found else None
    if script is None:
        return [warn("answer hook", f"{path} 里的命令读不懂；在要用的检出里跑 orcboard hooks on 重装")]
    if not script.is_file():
        return [warn("answer hook", f"已装，但脚本不在 {script}；在要用的检出里跑 orcboard hooks on")]
    return [ok("answer hook", f"已装，指向 {script}")]


def _default_http_get(url, timeout=3):
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def _unit_environment(text):
    """Variable names a systemd unit sets: every `Environment=` line, one or more quoted `KEY=VALUE` each."""
    names = set()
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("Environment="):
            continue
        try:
            items = shlex.split(line[len("Environment="):])
        except ValueError:
            continue
        names.update(item.split("=", 1)[0] for item in items if "=" in item)
    return names


def check_readonly(home, http_get=None, platform="darwin", *, env=None):
    """Check that online service does not have read-only switch mistakenly turned on (#714)."""
    env_map = os.environ if env is None else env
    if http_get is None:
        http_get = _default_http_get
    unit = home / SYSTEMD_UNIT
    if platform == "linux" and unit.is_file():
        try:
            names = _unit_environment(unit.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            names = set()
        if "ORCBOARD_READONLY" in names:
            return [missing("readonly", f"{unit} 的 Environment= 带 ORCBOARD_READONLY，线上服务开着只读开关，发不出话；"
                                        "从单元移除这一行，systemctl --user daemon-reload 后重启服务")]
    plist = home / LAUNCHD_PLIST
    if platform != "linux" and plist.is_file():
        try:
            with open(plist, "rb") as f:
                data = plistlib.load(f)
            if isinstance(data, dict):
                plist_env = data.get("EnvironmentVariables") or {}
                if isinstance(plist_env, dict) and "ORCBOARD_READONLY" in plist_env:
                    return [missing("readonly", f"{plist} 的 EnvironmentVariables 带 ORCBOARD_READONLY，线上服务开着只读开关，发不出话；从 plist 移除该键并重启服务")]
        except Exception:
            pass
    # 和 `orcboard`、web/access.py 同一个取法：ORCBOARD_PORT，缺省 7788（#1861）
    url = f"http://127.0.0.1:{int(env_map.get('ORCBOARD_PORT', '7788'))}/api/board"
    try:
        raw = http_get(url, timeout=3)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("readonly"):
                return [missing("readonly", f"{url} 顶层 readonly 为真，线上服务开着只读开关，发不出话；检查环境变量并重启服务")]
    except Exception:
        pass
    return [ok("readonly", "线上服务未开启只读")]


def check_all(*, home, repo, which_fn, runner, python, version_info, quiet_runner=run_quietly, http_get=None,
              platform=None, env=None):
    env_map = os.environ if env is None else env
    if platform is None:
        platform = _host_platform(env_map.get("ORCBOARD_PLATFORM"), sys.platform) if env is not None else PLATFORM
    results = [check_python(version_info)]
    herdr_results = check_herdr(which_fn, platform=platform, env=env_map)
    results += herdr_results
    herdr_active = bool(which_fn("herdr")) and any(r.name.startswith("herdr") for r in herdr_results)
    results += check_commands(which_fn, platform)
    results += check_gh_auth(which_fn)
    results += check_link(home, repo, runner)
    results += check_path_orcboard(which_fn, repo, runner)
    results += check_hooks_path(repo, runner)
    if platform == "linux":
        results += check_systemd(home, repo, python, runner, which_fn)
    else:
        results += check_launchd(home, repo, python, runner)
    results += check_skills(home, repo=repo, env=env_map, herdr_active=herdr_active)
    results += check_roles(home, python, runner, repo=repo, env=env_map)
    results += check_codex_config(home)
    results += check_codex_profile(home)
    results += check_codex_default_provider(home)
    results += check_codex_auth(home, runner, quiet_runner, which_fn, platform, env=env_map)
    results += check_skill_sync(home, python, runner)
    results += check_account_pool(home, env=env_map)
    results += check_answer_hook(home)
    results += check_readonly(home, http_get=http_get, platform=platform, env=env_map)
    results += check_node(repo, which_fn, runner)
    results += check_ui_dist(repo, runner)
    return results


def main(argv=None, out=None, *, home=None, repo=None, env=None, which_fn=which, runner=run, python=None,
         version_info=None, quiet_runner=run_quietly, http_get=None, platform=None):
    out = out or sys.stdout
    env_map = os.environ if env is None else env
    if home is not None:
        home = Path(home)
    elif env is not None and env_map.get("HOME"):
        home = Path(env_map["HOME"])
    else:
        home = Path.home()
    repo = Path(repo) if repo is not None else Path(__file__).resolve().parent.parent
    results = check_all(home=home, repo=repo, which_fn=which_fn, runner=runner,
                        python=python or sys.executable, version_info=version_info or sys.version_info,
                        quiet_runner=quiet_runner, http_get=http_get, platform=platform, env=env_map)
    for result in results:
        print(result.line(), file=out)
    missing_count = sum(result.status == "missing" for result in results)
    warn_count = sum(result.status == "warn" for result in results)
    if missing_count:
        print(f"\n{missing_count} 项 missing、{warn_count} 项 warn：按上面的提示补齐后重跑 orcboard doctor", file=out)
        return 1
    if warn_count:
        print(f"\n没有 missing，{warn_count} 项 warn：能跑；warn 项按提示处理", file=out)
        return 0
    print("\n全部 ok。", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
