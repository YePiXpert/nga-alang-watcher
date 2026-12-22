"""Windows 全局老板键监听与开机自启动工具（支持无 PySide6 环境的纯逻辑导入与测试）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
from typing import Callable, Optional, Tuple

try:
    from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal
except ImportError:  # 无 GUI 服务端/CI 环境兜底，确保 parse_hotkey / SingleInstanceGuard 可正常测试
    class QAbstractNativeEventFilter:  # type: ignore[no-redef]
        pass

    class QObject:  # type: ignore[no-redef]
        pass

    def Signal(*_args, **_kwargs):  # type: ignore[no-redef]
        return None


WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_SPECIAL_VK = {
    "SPACE": 0x20,
    "TAB": 0x09,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "BACKSPACE": 0x08,
    "DELETE": 0x2E,
    "INSERT": 0x2D,
    "HOME": 0x24,
    "END": 0x23,
    "PGUP": 0x21,
    "PGDN": 0x22,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "`": 0xC0,
    "~": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}
for _i in range(1, 13):
    _SPECIAL_VK[f"F{_i}"] = 0x6F + _i


def parse_hotkey(hotkey_str: str) -> Tuple[int, int]:
    """解析类似 `Alt+Q`、`Ctrl+Shift+H`、`F9` 的快捷键为 (modifiers, vk)。"""
    parts = [p.strip().upper() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        raise ValueError("快捷键不能为空")

    modifiers = 0
    key_token: Optional[str] = None
    for part in parts:
        if part in ("ALT", "OPTION"):
            modifiers |= MOD_ALT
        elif part in ("CTRL", "CONTROL"):
            modifiers |= MOD_CONTROL
        elif part == "SHIFT":
            modifiers |= MOD_SHIFT
        elif part in ("WIN", "META", "SUPER"):
            modifiers |= MOD_WIN
        else:
            if key_token is not None:
                raise ValueError(f"快捷键包含多个主键: {hotkey_str}")
            key_token = part

    if not key_token:
        raise ValueError(f"快捷键缺少主键: {hotkey_str}")

    if len(key_token) == 1 and ("A" <= key_token <= "Z" or "0" <= key_token <= "9"):
        vk = ord(key_token)
    elif key_token in _SPECIAL_VK:
        vk = _SPECIAL_VK[key_token]
    else:
        raise ValueError(f"不支持的按键: {key_token}")

    # 非功能键要求至少带一个修饰键，避免把普通打字键抢占掉
    if modifiers == 0 and not (key_token.startswith("F") and key_token[1:].isdigit()):
        raise ValueError("普通字母或数字快捷键必须配合 Alt/Ctrl/Shift 使用")

    return modifiers | MOD_NOREPEAT, vk


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    """基于 Windows RegisterHotKey 的零依赖全局热键管理器。"""

    def __init__(self, hotkey_id: int = 0x5346) -> None:
        super().__init__()
        self._hotkey_id = hotkey_id
        self._registered = False
        self._callback: Optional[Callable[[], None]] = None
        self._current_key: str = ""
        self._user32 = ctypes.windll.user32 if sys.platform == "win32" else None

    @property
    def current_key(self) -> str:
        return self._current_key

    def register(self, hotkey_str: str, callback: Callable[[], None]) -> Tuple[bool, str]:
        """注册或重新注册全局热键。返回 (是否成功, 提示消息)。"""
        self.unregister()
        self._callback = callback

        if sys.platform != "win32" or self._user32 is None:
            return False, "当前系统不支持 Windows 全局热键"

        try:
            modifiers, vk = parse_hotkey(hotkey_str)
        except ValueError as exc:
            return False, str(exc)

        ok = bool(self._user32.RegisterHotKey(None, self._hotkey_id, modifiers, vk))
        if ok:
            self._registered = True
            self._current_key = hotkey_str
            return True, f"已注册全局老板键: {hotkey_str}"

        return False, f"老板键 {hotkey_str} 可能已被其他软件占用，请换一个组合键"

    def unregister(self) -> None:
        if self._registered and self._user32 is not None:
            try:
                self._user32.UnregisterHotKey(None, self._hotkey_id)
            except Exception:
                pass
        self._registered = False
        self._current_key = ""

    def nativeEventFilter(self, event_type, message):  # type: ignore[override]
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = _MSG.from_address(int(message))
                if msg.message == WM_HOTKEY and msg.wParam == self._hotkey_id:
                    if self._callback is not None:
                        self._callback()
                    return True, 0
            except Exception:
                pass
        return False, 0


class SingleInstanceGuard:
    """Windows 单实例互斥锁（使用 Local\\ 命名空间 + 64 位 HANDLE 声明 + use_last_error=True）。"""

    def __init__(self, mutex_name: str = "Local\\StockFloaterAshareSingleInstanceMutex") -> None:
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None
        self._kernel32 = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = kernel32

        ERROR_ALREADY_EXISTS = 183
        ERROR_ACCESS_DENIED = 5
        handle = kernel32.CreateMutexW(None, False, self._mutex_name)
        last_err = ctypes.get_last_error()
        if not handle:
            if last_err == ERROR_ACCESS_DENIED:
                return False
            return True
        if last_err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                k32 = self._kernel32 or ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                k32.CloseHandle(wintypes.HANDLE(self._handle))
            except Exception:
                pass
            self._handle = None


_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_APP_NAME = "StockFloaterWidget"


def set_windows_autostart(enabled: bool) -> Tuple[bool, str]:
    """设置或取消 Windows 当前用户开机自启动（源码模式使用绝对路径与 pythonw.exe）。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持开机自启"
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                if getattr(sys, "frozen", False):
                    cmd = f'"{Path(sys.executable).resolve()}"'
                else:
                    script = str(Path(sys.argv[0]).resolve())
                    exe_path = Path(sys.executable).resolve()
                    pythonw = exe_path.with_name("pythonw.exe")
                    launcher = str(pythonw if pythonw.exists() else exe_path)
                    cmd = f'"{launcher}" "{script}"'
                winreg.SetValueEx(key, _RUN_APP_NAME, 0, winreg.REG_SZ, cmd)
                return True, "已开启开机自启"
            else:
                try:
                    winreg.DeleteValue(key, _RUN_APP_NAME)
                except FileNotFoundError:
                    pass
                return True, "已关闭开机自启"
    except Exception as exc:
        return False, f"修改开机自启失败: {exc}"


class HotkeySignalBridge(QObject):
    """把原生热键回调转发为 Qt 信号，确保安全在 UI 线程触发。"""

    triggered = Signal()
