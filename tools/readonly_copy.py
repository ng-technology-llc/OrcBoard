#!/usr/bin/env python3
"""Create a sanitized state and config copy for a read-only board instance (#714).

Usage:
    tools/readonly_copy.py <source_state.json> <target_dir>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import store.state  # noqa: E402


def make_readonly_copy(source_state_file: Path | str, target_directory: Path | str, port: int = 7790) -> dict[str, str]:
    src = Path(source_state_file).resolve()
    dst = Path(target_directory).resolve()

    if not src.is_file():
        raise FileNotFoundError(f"source state.json does not exist: {src}")

    dst.mkdir(parents=True, exist_ok=True)

    raw = store.state.read_saved(src)

    # auto_notify 改成 {"enabled": false, ...其余字段原样}，不能删键
    auto_notify = raw.get("auto_notify")
    if isinstance(auto_notify, dict):
        auto_notify["enabled"] = False
    else:
        raw["auto_notify"] = {"enabled": False}

    # 旧的暂存键不带过去（新发送链不读它；发件箱在下面的库副本里清空）
    raw.pop("compose_held", None)

    target_state = dst / "state.json"
    target_remote = dst / "remote.json"

    target_state.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    target_remote.write_text(json.dumps({"devices": [], "hosts": []}, indent=2) + "\n", encoding="utf-8")

    src_db = src.parent / "board.db"
    if src_db.is_file():
        import sqlite3
        src_conn = sqlite3.connect(src_db)
        dst_db = dst / "board.db"
        dst_conn = sqlite3.connect(dst_db)
        src_conn.backup(dst_conn)
        src_conn.close()
        try:
            # 只读实例不发字，发件箱里的话不带过去（#872）
            dst_conn.execute("DELETE FROM outbox")
            dst_conn.commit()
        except sqlite3.OperationalError:
            pass  # 源库还没有发件箱表
        dst_conn.close()

    env = {
        "ORCBOARD_READONLY": "1",
        "ORCBOARD_STATE": str(target_state),
        "ORCBOARD_REMOTE_CONFIG": str(target_remote),
        "ORCBOARD_PORT": str(port),
    }
    return env


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    if len(argv) < 2:
        sys.stderr.write("用法: tools/readonly_copy.py <源 state.json> <目标目录>\n")
        return 1

    src = Path(argv[0])
    dst = Path(argv[1])

    try:
        env = make_readonly_copy(src, dst)
    except Exception as exc:
        sys.stderr.write(f"readonly_copy 失败: {exc}\n")
        return 1

    print("环境变量：")
    for k, v in env.items():
        print(f"export {k}={v}")
    print()
    cmd = (
        f"ORCBOARD_READONLY={env['ORCBOARD_READONLY']} "
        f"ORCBOARD_STATE={env['ORCBOARD_STATE']} "
        f"ORCBOARD_REMOTE_CONFIG={env['ORCBOARD_REMOTE_CONFIG']} "
        f"ORCBOARD_PORT={env['ORCBOARD_PORT']} "
        f"python3 server.py"
    )
    print("启动命令：")
    print(cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
