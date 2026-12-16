"""数据目录定位：绿色便携优先。

数据默认放在 exe 同级的 `StockFloater_data` 文件夹里，整个文件夹拷走就能在别的电脑继续用；
如果 exe 所在目录写不进去（比如放在 Program Files），退回 `%APPDATA%\\StockFloater`。
首次运行时把旧版本放在 `%APPDATA%` 或 exe 同级的 `portfolio.json` 复制过来（旧文件保留不动）。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional

DATA_DIR_NAME = "StockFloater_data"
CONFIG_NAME = "portfolio.json"
JOURNAL_NAME = "操作明细.csv"
ENV_OVERRIDE = "STOCKFLOATER_DATA_DIR"  # 测试/冒烟脚本用临时目录

_cached_dir: Optional[Path] = None


def app_dir() -> Path:
    """程序所在目录：打包后是 exe 所在目录，源码运行时是项目根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def legacy_appdata_dir() -> Path:
    base = os.environ.get("APPDATA")
    return (Path(base) / "StockFloater") if base else (Path.home() / ".stock_floater")


def _is_writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _migrate_legacy_config(target_dir: Path) -> None:
    target = target_dir / CONFIG_NAME
    if target.exists():
        return
    for src in (legacy_appdata_dir() / CONFIG_NAME, app_dir() / CONFIG_NAME):
        try:
            if src.exists() and src.resolve() != target.resolve():
                shutil.copy2(src, target)
                return
        except OSError:
            continue


def data_dir() -> Path:
    """返回（必要时创建）数据目录。"""
    global _cached_dir
    override = os.environ.get(ENV_OVERRIDE)
    if override:
        d = Path(override)
        d.mkdir(parents=True, exist_ok=True)
        return d
    if _cached_dir is not None:
        return _cached_dir

    portable = app_dir() / DATA_DIR_NAME
    d = portable if _is_writable(portable) else legacy_appdata_dir()
    d.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_config(d)
    _cached_dir = d
    return d


def replace_file(src: Path, dst: Path, tries: int = 8, delay: float = 0.06) -> None:
    """把写好的临时文件换成正式文件。杀毒软件、索引服务偶尔会短暂占着文件，失败就稍等再试几次。"""
    import time

    for i in range(tries):
        try:
            Path(src).replace(dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(delay * (i + 1))


def is_portable() -> bool:
    return data_dir().resolve() == (app_dir() / DATA_DIR_NAME).resolve()


def config_path() -> Path:
    return data_dir() / CONFIG_NAME


def journal_path() -> Path:
    return data_dir() / JOURNAL_NAME
