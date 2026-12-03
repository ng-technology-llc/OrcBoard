"""看板经领队命令改角色表（POST /api/roles，#2440，拆自 #2184）。

表留在领队技能里（Q65 答 A）：看板不打开、不写任何角色表文件，只校验正文、拼 argv（列表，不经 shell），
跑 roles_view.get_roles_script() 指的同一个 roles.py，按它的退出码和 stderr 前缀回包。每次写都带页面读到的
sha256（--expect-sha256），表在这期间被别处改过时 roles.py 拒写，页面重读，不重试覆盖。

正文按 op 分六种，每种都带 expect_sha256（64 位十六进制或 none）：
  set           role（非 relay）；risk 可选；agent、model、effort 至少一个
  reset         role
  agent-add     name；kind、family、args 可选
  agent-remove  name
  top-set       key（LOCAL_TOP_KEYS 之一）；value 任意 JSON，null 为恢复默认
  apply         changes（1–40 项，每项为 {role, reset: true} 或 role 加 risk?/agent?/model?/effort?/fallback?）
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from typing import Any

import readonly
import roles_view

logger = logging.getLogger("orcboard.roles_edit")

# 名字类字段不许以 - 开头，免得被 roles.py 当成命令行选项
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,99}$")
SHA = re.compile(r"^(?:[0-9a-f]{64}|none)$")
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "none")
RISKS = ("high", "normal", "low")
LOCAL_TOP_KEYS = ("claude_usage_threshold", "max_working_workers", "check_budget", "github_quota_per_worker_hour")
OPS = ("set", "reset", "agent-add", "agent-remove", "top-set", "apply")
MAX_ARGS = 32
MAX_ARG_LEN = 200
MAX_CHANGES = 40
MAX_FALLBACK = 2
APPLY_RESET_KEYS = frozenset({"role", "reset"})
APPLY_SET_KEYS = frozenset({"role", "risk", "agent", "model", "effort", "fallback"})
# roles.py 等锁默认 10 秒，留出余量
TIMEOUT_SECONDS = 20

CONFLICT_ERROR = "表已被改过"  # copy-ok: 页面据此重读
BUSY_ERROR = "表正被别处修改，稍后再试"  # copy-ok: 人话
MISSING_ERROR = "没有找到领队技能"  # copy-ok: 与 roles_view 同一句


class BadBody(ValueError):
    """正文不合法：看板先拦，不调 roles.py。"""


def _bad(message: str) -> tuple[int, dict[str, Any]]:
    return 400, {"error": message, "code": "BadRequest"}


def _name(body: dict[str, Any], key: str, *, required: bool) -> str | None:
    value = body.get(key)
    if value is None:
        if required:
            raise BadBody(f"缺少 {key}")
        return None
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise BadBody(f"{key} 的写法不对")
    return value


def _role(body: dict[str, Any]) -> str:
    role = _name(body, "role", required=True)
    if role not in roles_view.ROLE_NAMES:
        raise BadBody("没有这个角色")
    if role == "relay":
        raise BadBody("relay 不能改")
    return role


def _choice(body: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise BadBody(f"{key} 只能是 {'、'.join(allowed)}")
    return value


def _args(body: dict[str, Any]) -> list[str] | None:
    value = body.get("args")
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_ARGS:
        raise BadBody(f"args 必须是最多 {MAX_ARGS} 项的字符串数组")
    for item in value:
        if not isinstance(item, str) or not 1 <= len(item) <= MAX_ARG_LEN:
            raise BadBody(f"args 每项必须是 1–{MAX_ARG_LEN} 字的字符串")
    # roles.py 会去掉 args 开头的一个 --（实测），开头是 -- 就写不进原样
    if value and value[0] == "--":
        raise BadBody("args 第一项不能是 --")
    return list(value)


def _fallback(body: dict[str, Any]) -> list[str] | None:
    value = body.get("fallback")
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_FALLBACK:
        raise BadBody(f"fallback 必须是最多 {MAX_FALLBACK} 项的数组")
    for item in value:
        if not isinstance(item, str) or not NAME.fullmatch(item):
            raise BadBody("fallback 里的 agent 写法不对")
    return list(value)


def _clean_apply_item(item: Any) -> dict[str, Any]:
    """校验 apply 的单条改动并只保留校验过的字段。"""
    if not isinstance(item, dict):
        raise BadBody("changes 每项必须是 JSON 对象")
    role = _role(item)
    if "reset" in item:
        if set(item) != APPLY_RESET_KEYS:
            raise BadBody("reset 项只能包含 role 和 reset")
        if item["reset"] is not True:
            raise BadBody("reset 只能是 true")
        return {"role": role, "reset": True}
    extra = set(item) - APPLY_SET_KEYS
    if extra:
        raise BadBody(f"changes 项包含不支持的键：{'、'.join(sorted(extra))}")
    risk = _choice(item, "risk", RISKS)
    agent = _name(item, "agent", required=False)
    model = _name(item, "model", required=False)
    effort = _choice(item, "effort", EFFORTS)
    fallback = _fallback(item)
    if agent is None and model is None and effort is None and fallback is None:
        raise BadBody("agent、model、effort、fallback 至少给一个")
    clean: dict[str, Any] = {"role": role}
    if risk is not None:
        clean["risk"] = risk
    if agent is not None:
        clean["agent"] = agent
    if model is not None:
        clean["model"] = model
    if effort is not None:
        clean["effort"] = effort
    if fallback is not None:
        clean["fallback"] = fallback
    return clean


def build_argv(body: Any) -> list[str]:
    """正文 → roles.py 的参数（不含解释器和脚本路径）。不合法抛 BadBody。"""
    if not isinstance(body, dict):
        raise BadBody("正文必须是 JSON 对象")
    op = body.get("op")
    if op not in OPS:
        raise BadBody(f"op 只能是 {'、'.join(OPS)}")
    sha = body.get("expect_sha256")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise BadBody("expect_sha256 必须是 64 位十六进制或 none")

    if op == "set":
        role = _role(body)
        agent = _name(body, "agent", required=False)
        model = _name(body, "model", required=False)
        effort = _choice(body, "effort", EFFORTS)
        risk = _choice(body, "risk", RISKS)
        if agent is None and model is None and effort is None:
            raise BadBody("agent、model、effort 至少给一个")
        argv = ["set", role]
        if agent is not None:
            argv.append(agent)
        if model is not None:
            argv += ["--model", model]
        if effort is not None:
            argv += ["--effort", effort]
        if risk is not None:
            argv += ["--risk", risk]
        return argv + ["--expect-sha256", sha]

    if op == "reset":
        return ["reset", _role(body), "--expect-sha256", sha]

    if op == "agent-add":
        name = _name(body, "name", required=True)
        kind = _name(body, "kind", required=False)
        family = _name(body, "family", required=False)
        args = _args(body)
        argv = ["agent", "add", name]
        if kind is not None:
            argv += ["--kind", kind]
        if family is not None:
            argv += ["--family", family]
        argv += ["--expect-sha256", sha]
        if args is not None:
            # --args 放最后，后面跟 --：以 - 开头的值（--model 这类）不会被当成 roles.py 的选项或缩写，
            # 一律原样进 agent 的 args（用真实 roles.py 实测过）
            argv += ["--args", "--", *args] if args else ["--args"]
        return argv

    if op == "agent-remove":
        return ["agent", "remove", _name(body, "name", required=True), "--expect-sha256", sha]

    if op == "apply":
        changes = body.get("changes")
        if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CHANGES:
            raise BadBody(f"changes 必须是 1–{MAX_CHANGES} 项的数组")
        cleaned = [_clean_apply_item(item) for item in changes]
        return ["apply", "--expect-sha256", sha, "--changes", json.dumps(cleaned, ensure_ascii=False)]

    # top-set
    key = body.get("key")
    if key not in LOCAL_TOP_KEYS:
        raise BadBody(f"key 只能是 {'、'.join(LOCAL_TOP_KEYS)}")
    if "value" not in body:
        raise BadBody("缺少 value")
    # -- 之后是位置参数：值是负数（-1e5 这类）时也不会被当成选项
    return ["top", "set", "--expect-sha256", sha, "--", key, json.dumps(body["value"], ensure_ascii=False)]


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:120]
    return ""


def apply(body: Any) -> tuple[int, dict[str, Any]]:
    """处理 POST /api/roles 的正文，返回 (状态码, 回包)。只读实例由 readonly.check_exec 抛 ReadOnlyRefused。"""
    try:
        args = build_argv(body)
    except BadBody as exc:
        return _bad(str(exc))

    script = roles_view.get_roles_script()
    if not script.is_file():
        return 503, {"error": MISSING_ERROR}
    cmd = [sys.executable, str(script), *args]
    readonly.check_exec(cmd)  # 只读实例在 POST 入口就被拒，这里是兜底
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("roles.py %s timeout after %ss", args[0], TIMEOUT_SECONDS)
        return 504, {"error": f"领队技能 {TIMEOUT_SECONDS} 秒没有回应"}  # copy-ok: 人话失败原因
    except OSError as exc:
        logger.warning("roles.py %s OSError: %s", args[0], exc)
        return 503, {"error": MISSING_ERROR}

    stderr = proc.stderr or ""
    if proc.returncode == 3:
        if stderr.lstrip().startswith("conflict:"):
            return 409, {"error": CONFLICT_ERROR}
        if stderr.lstrip().startswith("busy:"):
            return 503, {"error": BUSY_ERROR}
    if proc.returncode in (2, 4):
        return _bad(f"领队技能没有接受这次修改：{_first_line(stderr)}")  # copy-ok: 人话失败原因
    if proc.returncode != 0:
        logger.warning("roles.py %s exit %s: %s", args[0], proc.returncode, _first_line(stderr))
        return 500, {"error": f"领队技能出错了（退出码 {proc.returncode}）"}  # copy-ok: 人话失败原因

    roles_view.invalidate()
    snap = roles_view.snapshot()
    if "roles" not in snap or snap.get("error"):
        # 已经写进表，只是重读失败（带 error 的是旧快照，不能当写入后的表回 200）：页面重读时会拿到新表
        return 500, {"error": f"已经改好，重读表时出错：{snap.get('error', '')}"}  # copy-ok: 人话失败原因
    return 200, snap


def _role_target_kind(
    row: dict[str, Any],
    risk: Any,
    agent_override: str | None,
    agents: dict[str, Any],
) -> str | None:
    """按目标 agent（请求指定优先，否则取该角色或风险档当前配置的 agent）解析 agent kind。"""
    if agent_override is not None:
        agent_info = agents.get(agent_override)
        return agent_info.get("kind") if isinstance(agent_info, dict) else None
    tiers = row.get("by_risk") if isinstance(row.get("by_risk"), dict) else {}
    tier = tiers.get(risk) if isinstance(risk, str) and isinstance(tiers.get(risk), dict) else row
    current = tier.get("agent") or row.get("agent")
    agent_info = agents.get(current) if isinstance(current, str) else None
    return agent_info.get("kind") if isinstance(agent_info, dict) else (tier.get("kind") or row.get("kind"))


def _model_defined_for_kind(model: Any, kind: str | None, options: dict[str, Any]) -> bool:
    if model == "none":
        return True
    if not isinstance(model, str) or not model:
        return False
    allowed = options.get(kind) if isinstance(kind, str) else None
    return isinstance(allowed, list) and model in allowed


def _snapshot_tables() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """返回当前快照里的 (roles, agents, model_options)，快照读不到时返回 None。"""
    snap = roles_view.snapshot()
    roles = snap.get("roles")
    if snap.get("error") or not isinstance(roles, dict):
        return None
    agents = snap.get("agents") if isinstance(snap.get("agents"), dict) else {}
    options = snap.get("model_options") if isinstance(snap.get("model_options"), dict) else {}
    return roles, agents, options


def _remote_set_defined(body: dict[str, Any]) -> bool:
    """#2601: 远程 set 的 model 必须是 none 或目标 agent 所属 kind 的 model_options 里已有的。"""
    model = body.get("model")
    if model is None or model == "none":
        return True
    if not isinstance(model, str) or not model:
        return False
    tables = _snapshot_tables()
    if tables is None:
        return False
    roles, agents, options = tables
    role, risk = body.get("role"), body.get("risk")
    row = roles.get(role) if isinstance(role, str) else None
    if not isinstance(row, dict):
        return False
    if "agent" in body:
        agent_val = body.get("agent")
        kind = _role_target_kind(row, risk, agent_val, agents) if isinstance(agent_val, str) else None
    else:
        kind = _role_target_kind(row, risk, None, agents)
    return _model_defined_for_kind(model, kind, options)


def _remote_apply_item_ok(
    item: Any,
    roles: dict[str, Any],
    agents: dict[str, Any],
    options: dict[str, Any],
    pending_agents: dict[tuple[str, str | None], str],
) -> bool:
    """核对远程 apply 的单条改动：agent 与 fallback 都在 agents 里，model 在目标 agent 所属类的可选里。"""
    if not isinstance(item, dict):
        return False
    role = item.get("role")
    row = roles.get(role) if isinstance(role, str) else None
    if not isinstance(row, dict):
        return False
    if "reset" in item:
        if set(item) != APPLY_RESET_KEYS or item["reset"] is not True:
            return False
        for key in [k for k in pending_agents if k[0] == role]:
            del pending_agents[key]
        return True

    risk = item.get("risk")
    if risk is not None and (not isinstance(risk, str) or risk not in RISKS):
        return False
    risk_key = risk if isinstance(risk, str) else None

    agent_val = item.get("agent")
    if agent_val is not None:
        if not isinstance(agent_val, str) or not agent_val or agent_val not in agents:
            return False
        pending_agents[(role, risk_key)] = agent_val

    fallback_val = item.get("fallback")
    if fallback_val is not None:
        if not isinstance(fallback_val, list) or any(
            not isinstance(fb, str) or not fb or fb not in agents for fb in fallback_val
        ):
            return False

    model_val = item.get("model")
    if model_val is None or model_val == "none":
        return True
    tiers = row.get("by_risk") if isinstance(row.get("by_risk"), dict) else {}
    target_agent = agent_val or pending_agents.get((role, risk_key))
    if target_agent is None and risk_key is not None and not isinstance(tiers.get(risk_key), dict):
        target_agent = pending_agents.get((role, None))
    kind = _role_target_kind(row, risk_key, target_agent, agents)
    return _model_defined_for_kind(model_val, kind, options)


def _remote_apply_defined(body: dict[str, Any]) -> bool:
    """#2673: 远程 apply 逐项核对已定义选项；读不到快照或任一项不合规都拒写。"""
    tables = _snapshot_tables()
    if tables is None:
        return False
    changes = body.get("changes")
    if not isinstance(changes, list):
        return False
    roles, agents, options = tables
    pending_agents: dict[tuple[str, str | None], str] = {}
    return all(_remote_apply_item_ok(item, roles, agents, options, pending_agents) for item in changes)


def remote_options_defined(body: dict[str, Any]) -> bool:
    """#2601/#2673: 远程 POST /api/roles 只许选本机已定义的选项。"""
    op = body.get("op")
    if op == "set":
        return _remote_set_defined(body)
    if op == "apply":
        return _remote_apply_defined(body)
    return True
