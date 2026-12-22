"""进程内与原子落盘工具：唯一临时文件 + fsync + Windows 占用重试 + 权限保护（零第三方依赖）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def get_path_lock(path: Path) -> threading.RLock:
    """获取指定路径对应的进程内可重入互斥锁。"""
    key = str(Path(path).resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def replace_file_retry(src: Path, dst: Path, retries: int = 8) -> None:
    """原子替换目标文件，兼容 Windows 杀软/索引短暂占用。"""
    for i in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == retries - 1:
                raise
            time.sleep(0.05 * (i + 1))


def write_text_atomic(path: Path, text: str, *, mode: int | None = None) -> None:
    """使用唯一临时文件 + fsync + 原子替换写入文本，杜绝并发截断与半写文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = get_path_lock(target)
    with lock:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            if mode is not None and os.name != "nt":
                try:
                    os.fchmod(fd, mode)
                except OSError:
                    pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            replace_file_retry(tmp_path, target)
            if mode is not None and os.name != "nt":
                try:
                    os.chmod(target, mode)
                except OSError:
                    pass
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def write_json_atomic(
    path: Path,
    data: Any,
    *,
    indent: int | None = 2,
    mode: int | None = None,
) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    write_text_atomic(path, text, mode=mode)


def read_json_dict(path: Path) -> dict[str, Any]:
    target = Path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def append_lines_locked(path: Path, lines: list[str]) -> None:
    """线程安全地向 JSONL/Markdown 等文件追加多行（POSIX 下附加 advisory flock）。"""
    if not lines:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(ln if ln.endswith("\n") else (ln + "\n") for ln in lines)
    lock = get_path_lock(target)
    with lock:
        with target.open("a", encoding="utf-8") as f:
            if fcntl is not None:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                except OSError:
                    pass
            try:
                f.write(payload)
                f.flush()
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
