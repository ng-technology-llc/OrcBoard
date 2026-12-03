"""UI publishing background job and build runner.

Watches HEAD:ui in the git repository, exports via git archive, manages dependency caching
by package-lock hash, compiles via Vite into a hidden temporary folder, and performs an
atomic swap on UI_DIR/current.
"""

import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import readonly
import store.db

LOG = logging.getLogger("ui_publish")

DEFAULT_UI_DIR = Path("~/.cache/orcboard/ui")
DEFAULT_DEPS_DIR = Path("~/.cache/orcboard/ui-deps")
FORMAL_PORT = "7788"
FORMAL_STATE_PATH = Path("~/.local/state/orcboard/state.json")
BUILD_TIMEOUT_SECONDS = 120
POLL_INTERVAL_SECONDS = 10
# 产物目录里记认领它的实例 pid；同目录里后起的实例看到认领者还活着，就不发布、不翻 current（#1466）
OWNER_FILE = ".owner"

_status: Optional[Dict[str, Any]] = None
_status_lock = threading.Lock()
_publisher_thread: Optional["UiPublisherThread"] = None
_held_by: Optional[int] = None
# 每个检出最近一次成功的 git 查询结果，按当时 HEAD 指向的提交记；提交不变就直接用，不再起 git（#2686）
_HEX40 = re.compile(r"[0-9a-f]{40}")
_head_memo: Dict[str, Tuple[str, Dict[str, Any]]] = {}
_head_memo_lock = threading.Lock()


def _utc_z(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def default_ui_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """未设 ORCBOARD_UI_DIR 时的缺省产物目录（#1466）。

    正式看板（端口 7788，且 state 为正式路径）用 ~/.cache/orcboard/ui；
    其他实例按端口分开，用 ~/.cache/orcboard/ui-<端口>，免得和正式看板互相翻 current。
    """
    if env is None:
        env = os.environ
    port = (env.get("ORCBOARD_PORT") or "").strip() or FORMAL_PORT
    state_raw = (env.get("ORCBOARD_STATE") or "").strip()
    formal_state = not state_raw or (
        Path(state_raw).expanduser().resolve() == FORMAL_STATE_PATH.expanduser().resolve()
    )
    if port == FORMAL_PORT and formal_state:
        return DEFAULT_UI_DIR.expanduser()
    return DEFAULT_UI_DIR.expanduser().parent / f"ui-{port}"


def get_ui_dir() -> Path:
    raw = os.environ.get("ORCBOARD_UI_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return default_ui_dir().resolve()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def claim_ui_dir(ui_dir: Path) -> Optional[int]:
    """认领产物目录给本进程。目录已被另一个还活着的实例认领时，不动它，返回那个实例的 pid；否则写入本进程 pid 并返回 None。"""
    owner_path = ui_dir / OWNER_FILE
    try:
        owner = int(owner_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        owner = 0
    if owner and owner != os.getpid() and _pid_alive(owner):
        return owner
    if owner == os.getpid():
        # 已经是本进程认领的，不必每轮重写（#2686）
        return None
    ui_dir.mkdir(parents=True, exist_ok=True)
    owner_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    return None


def publish_round(git_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """发布器每轮做的事：目录被别的实例认领着就只记一行说明（每个认领者只记一次），否则照常 build_once。"""
    global _held_by
    ui_dir = get_ui_dir()
    owner = claim_ui_dir(ui_dir)
    if owner is not None:
        if owner != _held_by:
            LOG.warning(
                "UI 产物目录 %s 已被运行中的实例（pid %s）使用；本实例不发布、不翻 current。"
                "要各自发布，请给本实例设不同的 ORCBOARD_UI_DIR",
                ui_dir,
                owner,
            )
        _held_by = owner
        return None
    _held_by = None
    return build_once(git_dir=git_dir, ui_dir=ui_dir)


def get_deps_dir() -> Path:
    raw = os.environ.get("ORCBOARD_UI_DEPS_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return DEFAULT_DEPS_DIR.expanduser().resolve()


def current_version(ui_dir: Optional[Path] = None) -> str:
    if ui_dir is None:
        ui_dir = get_ui_dir()
    current = ui_dir / "current"
    try:
        if not current.exists():
            return ""
        real_current = Path(os.path.realpath(current))
        real_ui_dir = Path(os.path.realpath(ui_dir))
        if not real_current.is_relative_to(real_ui_dir) or real_current == real_ui_dir:
            return ""
        if not real_current.is_dir():
            return ""
        return real_current.name
    except (ValueError, OSError):
        return ""


def get_status() -> Optional[Dict[str, Any]]:
    with _status_lock:
        if _status is None:
            return None
        return dict(_status)


def set_status(status: Optional[Dict[str, Any]]) -> None:
    global _status
    with _status_lock:
        if status is None:
            _status = None
        else:
            _status = dict(status)


def _tail(text: str, max_chars: int = 2000, max_lines: int = 30) -> str:
    if not text:
        return ""
    lines = text.strip().splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    tail = "\n".join(lines)
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _head_commit(git_dir: Path) -> Optional[str]:
    """不起进程地读出 HEAD 指向的提交；读不出或读出的不是 40 位十六进制（如分支本身是符号引用）时回 None。"""
    commit = store.db.get_git_commit(Path(git_dir))
    if commit and _HEX40.fullmatch(commit):
        return commit
    return None


def _memo_get(git_dir: Path, key: str) -> Tuple[Optional[str], Any]:
    """回 (当前提交, 这个提交下记过的结果)；读不出提交或没记过时结果是 None。"""
    commit = _head_commit(git_dir)
    if commit is None:
        return None, None
    with _head_memo_lock:
        entry = _head_memo.get(str(git_dir))
        if entry is not None and entry[0] == commit:
            return commit, entry[1].get(key)
    return commit, None


def _memo_put(git_dir: Path, commit: Optional[str], key: str, value: Any) -> None:
    """只记成功的结果；commit 是起 git 之前读到的，HEAD 在这之间变了，下一轮对不上就会重查。"""
    if commit is None:
        return
    with _head_memo_lock:
        entry = _head_memo.get(str(git_dir))
        if entry is None or entry[0] != commit:
            entry = (commit, {})
            _head_memo[str(git_dir)] = entry
        entry[1][key] = value


def _get_head_tree(git_dir: Path) -> Optional[str]:
    commit, cached = _memo_get(git_dir, "tree")
    if cached is not None:
        return cached
    tree = _run_head_tree(git_dir)
    if tree:
        _memo_put(git_dir, commit, "tree", tree)
    return tree


def _run_head_tree(git_dir: Path) -> Optional[str]:
    try:
        res = subprocess.run(
            ["git", "-C", str(git_dir), "rev-parse", "HEAD:ui"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception as e:
        LOG.debug("git rev-parse HEAD:ui failed: %s", e)
    return None


def _has_package_json(git_dir: Path) -> bool:
    commit, cached = _memo_get(git_dir, "package_json")
    if cached:
        return True
    found = _run_has_package_json(git_dir)
    if found:
        _memo_put(git_dir, commit, "package_json", True)
    return found


def _run_has_package_json(git_dir: Path) -> bool:
    try:
        res = subprocess.run(
            ["git", "-C", str(git_dir), "cat-file", "-e", "HEAD:ui/package.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _extract_archive(git_dir: Path, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    # Prefer HEAD:ui so root files are placed directly in target_dir
    res = subprocess.run(
        ["git", "-C", str(git_dir), "archive", "HEAD:ui"],
        capture_output=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout:
        with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r|*") as tar:
            tar.extractall(path=target_dir)
        return

    # Fallback to HEAD ui
    res2 = subprocess.run(
        ["git", "-C", str(git_dir), "archive", "HEAD", "ui"],
        capture_output=True,
        check=False,
    )
    if res2.returncode == 0 and res2.stdout:
        with tarfile.open(fileobj=io.BytesIO(res2.stdout), mode="r|*") as tar:
            tar.extractall(path=target_dir)


def _prune_old_versions(ui_dir: Path, current_tree: str) -> None:
    """Retain only the current tree and the immediately previous tree."""
    try:
        candidates = []
        for p in ui_dir.iterdir():
            if p.is_symlink():
                continue
            if not p.is_dir():
                continue
            if p.name.startswith(".tmp-") or p.name.startswith(".src-"):
                shutil.rmtree(p, ignore_errors=True)
                continue
            if p.name.startswith("."):
                continue
            if p.name == current_tree:
                continue
            candidates.append(p)
        # Sort descending by modification time
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        # Keep index 0 (the previous version), remove index 1 onwards
        for p in candidates[1:]:
            shutil.rmtree(p, ignore_errors=True)
    except Exception as e:
        LOG.warning("Failed pruning old UI versions in %s: %s", ui_dir, e)


def build_once(
    git_dir: Optional[Path] = None,
    ui_dir: Optional[Path] = None,
    deps_dir: Optional[Path] = None,
    force: bool = False,
) -> Optional[Dict[str, Any]]:
    """Check HEAD:ui and build if changed. Return status dict or None if skipped."""
    if git_dir is None:
        git_dir = Path(__file__).resolve().parent.parent
    if ui_dir is None:
        ui_dir = get_ui_dir()
    if deps_dir is None:
        deps_dir = get_deps_dir()

    ui_dir = Path(ui_dir).resolve()
    deps_dir = Path(deps_dir).resolve()
    git_dir = Path(git_dir).resolve()

    # 1. If ui/package.json does not exist in HEAD, do not build and do not report failure
    if not _has_package_json(git_dir):
        return None

    tree = _get_head_tree(git_dir)
    if not tree:
        return None

    current_ver = current_version(ui_dir)
    last_status = get_status()

    # If tree has not changed and current points to it, skip build
    if not force and current_ver == tree:
        if last_status is None or last_status.get("tree") != tree or last_status.get("state") != "ok":
            status = {
                "state": "ok",
                "tree": tree,
                "at": _utc_z(time.time()),
                "seconds": 0.0,
                "error_tail": None,
            }
            set_status(status)
            return status
        return last_status

    # If tree has not changed and last build for this tree failed, do not rebuild unless forced
    if not force and last_status is not None and last_status.get("tree") == tree and last_status.get("state") == "failed":
        return last_status

    start_time = time.time()
    ui_dir.mkdir(parents=True, exist_ok=True)
    src_dir = ui_dir / f".src-{tree}"
    tmp_out = ui_dir / f".tmp-{tree}"
    dep_cache_tmp: Optional[Path] = None

    # Clean leftover temporary directories from previous crashed builds
    for p in ui_dir.iterdir():
        if (p.name.startswith(".src-") or p.name.startswith(".tmp-")) and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)

    try:
        # 2. Export git archive to .src-<tree>
        _extract_archive(git_dir, src_dir)

        app_dir = src_dir
        if (src_dir / "ui" / "package.json").exists() and not (src_dir / "package.json").exists():
            app_dir = src_dir / "ui"

        pkg_json = app_dir / "package.json"
        if not pkg_json.exists():
            return None

        # 3. Check lockfile hash
        lock_file = app_dir / "package-lock.json"
        if lock_file.exists():
            lock_bytes = lock_file.read_bytes()
        else:
            lock_bytes = pkg_json.read_bytes()
        lock_hash = hashlib.sha256(lock_bytes).hexdigest()[:16]

        dep_cache = deps_dir / lock_hash
        dep_modules = dep_cache / "node_modules"

        if not dep_modules.is_dir():
            dep_cache_tmp = deps_dir / f".tmp-{lock_hash}-{os.getpid()}"
            shutil.rmtree(dep_cache_tmp, ignore_errors=True)
            dep_cache_tmp.mkdir(parents=True, exist_ok=True)
            shutil.copy(pkg_json, dep_cache_tmp / "package.json")
            if lock_file.exists():
                shutil.copy(lock_file, dep_cache_tmp / "package-lock.json")

            install_cmd = ["npm", "ci"] if lock_file.exists() else ["npm", "install"]
            try:
                install_res = subprocess.run(
                    install_cmd,
                    cwd=str(dep_cache_tmp),
                    capture_output=True,
                    text=True,
                    timeout=BUILD_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                shutil.rmtree(dep_cache_tmp, ignore_errors=True)
                elapsed = round(time.time() - start_time, 2)
                status = {
                    "state": "failed",
                    "tree": tree,
                    "at": _utc_z(time.time()),
                    "seconds": elapsed,
                    "error_tail": f"npm install timed out after {BUILD_TIMEOUT_SECONDS}s",
                }
                set_status(status)
                return status

            if install_res.returncode != 0:
                shutil.rmtree(dep_cache_tmp, ignore_errors=True)
                elapsed = round(time.time() - start_time, 2)
                err = _tail(install_res.stderr or install_res.stdout)
                status = {
                    "state": "failed",
                    "tree": tree,
                    "at": _utc_z(time.time()),
                    "seconds": elapsed,
                    "error_tail": err or f"npm exited with code {install_res.returncode}",
                }
                set_status(status)
                return status

            shutil.rmtree(dep_cache, ignore_errors=True)
            os.rename(str(dep_cache_tmp), str(dep_cache))
            dep_cache_tmp = None

        # Link node_modules into app_dir
        app_modules = app_dir / "node_modules"
        if app_modules.exists() or app_modules.is_symlink():
            if app_modules.is_symlink() or app_modules.is_file():
                app_modules.unlink()
            else:
                shutil.rmtree(app_modules, ignore_errors=True)
        app_modules.symlink_to(dep_modules)

        # 4. Run Vite build with nice -n 10
        env = os.environ.copy()
        local_bin = str(app_dir / "node_modules" / ".bin")
        current_path = env.get("PATH", "")
        # If vite is not in PATH, include node_modules/.bin in PATH
        if shutil.which("vite", path=current_path) is None:
            env["PATH"] = f"{local_bin}:{current_path}"

        build_cmd = ["nice", "-n", "10", "vite", "build", "--outDir", str(tmp_out)]
        try:
            build_res = subprocess.run(
                build_cmd,
                cwd=str(app_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=BUILD_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as te:
            elapsed = round(time.time() - start_time, 2)
            status = {
                "state": "failed",
                "tree": tree,
                "at": _utc_z(time.time()),
                "seconds": elapsed,
                "error_tail": f"Build timed out after {BUILD_TIMEOUT_SECONDS}s",
            }
            set_status(status)
            return status

        if build_res.returncode != 0:
            elapsed = round(time.time() - start_time, 2)
            err = _tail(build_res.stderr or build_res.stdout)
            status = {
                "state": "failed",
                "tree": tree,
                "at": _utc_z(time.time()),
                "seconds": elapsed,
                "error_tail": err or f"vite build exited with code {build_res.returncode}",
            }
            set_status(status)
            return status

        # 5. Success: atomic rename and replace current symlink
        target_dir = ui_dir / tree
        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)
        os.rename(str(tmp_out), str(target_dir))

        current_sym = ui_dir / "current"
        tmp_sym = ui_dir / f".current_tmp_{os.getpid()}_{time.time_ns()}"
        if tmp_sym.exists() or tmp_sym.is_symlink():
            tmp_sym.unlink()
        tmp_sym.symlink_to(tree)
        os.replace(str(tmp_sym), str(current_sym))

        # 6. Retain current and previous directory only
        _prune_old_versions(ui_dir, tree)

        elapsed = round(time.time() - start_time, 2)
        status = {
            "state": "ok",
            "tree": tree,
            "at": _utc_z(time.time()),
            "seconds": elapsed,
            "error_tail": None,
        }
        set_status(status)
        return status
    finally:
        shutil.rmtree(src_dir, ignore_errors=True)
        shutil.rmtree(tmp_out, ignore_errors=True)
        if dep_cache_tmp is not None:
            shutil.rmtree(dep_cache_tmp, ignore_errors=True)


class UiPublisherThread(threading.Thread):
    def __init__(self, interval: float = POLL_INTERVAL_SECONDS, git_dir: Optional[Path] = None):
        super().__init__(name="ui_publish", daemon=True)
        self.interval = interval
        self.git_dir = git_dir or Path(__file__).resolve().parent.parent
        self._stop_event = threading.Event()

    def run(self) -> None:
        LOG.info("UI publisher thread started (interval=%ss)", self.interval)
        while not self._stop_event.is_set():
            try:
                publish_round(git_dir=self.git_dir)
            except Exception as e:
                LOG.error("UI publisher round failed: %s", e)
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()


def start_publisher(interval: float = POLL_INTERVAL_SECONDS) -> Optional[UiPublisherThread]:
    global _publisher_thread
    if readonly.ENABLED:
        LOG.info("Readonly mode enabled; UI publisher thread not started")
        return None
    if _publisher_thread is not None and _publisher_thread.is_alive():
        return _publisher_thread
    _publisher_thread = UiPublisherThread(interval=interval)
    _publisher_thread.start()
    return _publisher_thread


def stop_publisher() -> None:
    global _publisher_thread
    if _publisher_thread is not None:
        _publisher_thread.stop()
        _publisher_thread.join(timeout=2.0)
        _publisher_thread = None
