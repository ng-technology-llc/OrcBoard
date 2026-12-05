"""命令入口路由表：组名到对应模块路径的映射。"""

from __future__ import annotations

GROUPS: dict[str, str] = {
    "term": "orc.base.cli",
    "skills": "orc.entry.skills",
}
