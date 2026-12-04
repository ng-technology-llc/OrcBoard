"""导入时保证产品检出已在 sys.path 上，使 `import orc` 可用（#121）。

要用底座（`orc.base`）的领队脚本按这个次序导入：

    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import _product  # noqa: E402
    from orc.base import ...  # noqa: E402

两条限制：
1. 钩子脚本（`lead-guard.py`）不许在顶层 `import _product`：直接跑领队脚本时，
   找不到检出会退出 2，而 PreToolUse 钩子退出 2 会拦下每一次工具调用，
   违背钩子「出任何错都放行」的规矩。
2. 一个领队脚本被同目录的另一个领队脚本按路径加载时（如 `wake.py` 按路径
   加载 `roles.py`），`__main__` 与 `_product.py` 仍在同一个目录，找不到检出
   会直接退出 2，加载它的那一方 `except Exception` 接不住。

只用标准库，不起子进程，不写文件；找到或已可导入时什么都不打印，仅把检出
根目录追加到 `sys.path` 末尾。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

_ERROR_MESSAGE = "error: 找不到 OrcBoard 检出：设 ORCBOARD_HOME 或装 orcboard 链接"


def _is_checkout(path: Path) -> bool:
    """当且仅当目录下存在 `orc/base/__init__.py` 文件时视为产品检出。"""
    return (path / "orc" / "base" / "__init__.py").is_file()


def _resolve_checkout(path: Path) -> Path | None:
    """解析路径；如果是产品检出则返回解析后的目录，否则返回 None。"""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    return resolved if _is_checkout(resolved) else None


def _checkout_from_link(link_path: str | Path) -> Path | None:
    """解析命令或链接的真实路径，若其所在目录为产品检出则返回之。"""
    try:
        candidate = Path(os.path.realpath(link_path)).parent
    except (OSError, RuntimeError):
        return None
    return candidate if _is_checkout(candidate) else None


def _find_checkout() -> Path | None:
    """按既定顺序寻找产品检出，命中第一个即返回。"""
    # 1. 自己所在的检出：<checkout>/skills/lead/scripts/_product.py
    try:
        resolved_self = Path(__file__).resolve()
    except (OSError, RuntimeError):
        resolved_self = None
    if resolved_self is not None and len(resolved_self.parents) > 3:
        own_checkout = resolved_self.parents[3]
        if _is_checkout(own_checkout):
            return own_checkout

    # 2. 环境变量 ORCBOARD_HOME：非空串时只认它，不算检出则停止继续查找。
    env_home = os.environ.get("ORCBOARD_HOME", "")
    if env_home:
        return _resolve_checkout(Path(env_home).expanduser())

    # 3. PATH 上 orcboard 的真实路径所在目录。
    which_bin = shutil.which("orcboard")
    if which_bin:
        found = _checkout_from_link(which_bin)
        if found is not None:
            return found

    # 4. ~/.local/bin/orcboard 的真实路径所在目录。
    local_bin = Path.home() / ".local" / "bin" / "orcboard"
    if local_bin.is_file():
        return _checkout_from_link(local_bin)

    return None


def _is_direct_script() -> bool:
    """`__main__` 是与 `_product.py` 同目录的真实脚本文件时返回 True。"""
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if not isinstance(main_file, str) or not main_file or main_file == "<stdin>":
        return False
    try:
        main_dir = Path(main_file).resolve().parent
        product_dir = Path(__file__).resolve().parent
    except (OSError, RuntimeError):
        return False
    return main_dir == product_dir


def _ensure_product_on_path() -> None:
    if importlib.util.find_spec("orc") is not None:
        return
    checkout = _find_checkout()
    if checkout is None:
        if _is_direct_script():
            sys.stderr.write(f"{_ERROR_MESSAGE}\n")
            raise SystemExit(2)
        raise ImportError(_ERROR_MESSAGE)
    checkout_str = str(checkout)
    if checkout_str not in sys.path:
        sys.path.append(checkout_str)


_ensure_product_on_path()
