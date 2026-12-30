"""仅在管家的私有 X11 显示中操作经过核对的浏览器进程。"""
from __future__ import annotations

import ctypes as ct
import os
import re
import subprocess
from ctypes import c_int, c_long, c_uint, c_ulong, c_void_p
from pathlib import Path


class _Key(ct.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("window", c_ulong), ("root", c_ulong), ("subwindow", c_ulong), ("time", c_ulong),
        ("x", c_int), ("y", c_int), ("x_root", c_int), ("y_root", c_int),
        ("state", c_uint), ("keycode", c_uint), ("same_screen", c_int),
    ]


class _Event(ct.Union):
    _fields_ = [("key", _Key), ("pad", c_long * 24)]


_EXECUTABLES = {
    "chrome": ("/opt/google/chrome/chrome",),
    "msedge": ("/opt/microsoft/msedge/msedge",),
    "chromium": ("/usr/lib/chromium/chromium", "/usr/lib/chromium-browser/chromium-browser"),
}


def xvfb_directory() -> Path | None:
    from gi.repository import GLib
    private = Path(GLib.get_user_data_dir()) / "ubuntu-app-manager" / "xvfb"
    for directory in (Path("/usr/bin"), private):
        if all((directory / name).is_file() and os.access(directory / name, os.X_OK)
               for name in ("Xvfb", "xvfb-run")):
            return directory
    return None


def supports_window_control():
    if not xvfb_directory() or not all(os.access("/usr/bin/" + tool, os.X_OK)
                                      for tool in ("bwrap", "xprop", "xauth", "mcookie")):
        return False
    try:
        import gi
        gi.require_version("Atspi", "2.0")
    except (ImportError, ValueError):
        return False
    return True


def system_browser(browser: str, launcher: str) -> bool:
    """隔离前检查所有权。进入用户命名空间后系统文件的 UID 不再是 0。"""
    def trusted(path):
        try:
            info = Path(path).stat()
            return info.st_uid == 0 and not info.st_mode & 0o022 and os.access(path, os.X_OK)
        except OSError:
            return False
    return trusted(launcher) and any(trusted(p) for p in _EXECUTABLES.get(browser, ()))


def verified_browser(profile: Path, browser: str, pid: int) -> bool:
    """检查系统可执行文件和用户数据目录锁。同一实例下的具体配置由专用标签页核对。"""
    try:
        lock = os.readlink(profile.parent / "SingletonLock")
        executable = Path(f"/proc/{pid}/exe")
        return (lock == f"{os.uname().nodename}-{pid}" and pid > 1
                and executable.lstat().st_uid == os.getuid()
                and os.readlink(executable) in _EXECUTABLES.get(browser, ()))
    except OSError:
        return False


class BrowserWindow:
    """仅在短生命周期的卸载子进程中打开 X11 连接。"""

    def __init__(self, pid: int):
        lib = ct.CDLL("libX11.so.6")

        def bind(name, result, *args):
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = [c_void_p, *args], result
            return fn

        self.display = bind("XOpenDisplay", c_void_p)(None)
        if not self.display:
            raise OSError("无法连接当前显示会话")
        self.root = bind("XDefaultRootWindow", c_ulong)(self.display)
        self.focus = bind("XGetInputFocus", c_int, ct.POINTER(c_ulong), ct.POINTER(c_int))
        self.keycode = bind("XKeysymToKeycode", ct.c_ubyte, c_ulong)
        self.keysym = bind("XkbKeycodeToKeysym", c_ulong, ct.c_ubyte, c_int, c_int)
        self.send = bind("XSendEvent", c_int, c_ulong, c_int, c_long, ct.POINTER(_Event))
        self.sync = bind("XSync", c_int, c_int)
        self.pid = pid
        self.window = None

    def _focused(self):
        window = c_ulong()
        self.focus(self.display, ct.byref(window), ct.byref(c_int()))
        return window.value

    def identify(self, marker, profile, browser):
        # 新窗口的随机标识同时出现在本地页标题、窗口属性和无障碍树。
        window = self._focused()
        if window <= 1:
            return False
        result = subprocess.run(
            ["/usr/bin/xprop", "-notype", "-id", str(window), "_NET_WM_PID", "_NET_WM_NAME"],
            capture_output=True, text=True, errors="replace", timeout=2,
        )
        values = dict(line.partition(" = ")[::2] for line in result.stdout.splitlines())
        pid = values.get("_NET_WM_PID", "")
        if (pid != str(self.pid) or marker not in values.get("_NET_WM_NAME", "")
                or not verified_browser(profile, browser, self.pid)):
            return False
        self.window = window
        return True

    def require_focus(self):
        if not self.window or self._focused() != self.window:
            raise OSError("后台管理页面已变化，已停止操作")

    def _key(self, symbol, state=0):
        self.require_focus()
        code = self.keycode(self.display, symbol)
        if self.keysym(self.display, code, 0, 0) != symbol:
            if self.keysym(self.display, code, 0, 1) != symbol:
                raise OSError("当前键盘布局无法输入管理地址")
            state |= 1  # ShiftMask
        event = _Event()
        event.key = _Key(display=self.display, window=self.window, root=self.root,
                         state=state, keycode=code, same_screen=1)
        for kind, mask in ((2, 1), (3, 2)):  # KeyPress, KeyRelease
            event.key.type = kind
            if not self.send(self.display, self.window, False, mask, ct.byref(event)):
                raise OSError("无法操作管家打开的浏览器窗口")
        self.sync(self.display, False)

    def select_address_bar(self):
        self._key(ord("l"), 4)  # Ctrl+L

    def type_management_url(self, url, address_focused):
        if (url not in {"chrome://version/", "edge://version/"}
                and not re.fullmatch(r"(?:chrome://app-settings/|edge://apps/details/app/)[a-p]{32}", url)):
            raise ValueError("管理地址无效")
        for ch in url:
            if not address_focused():
                raise OSError("地址栏或标签页已切换，已停止输入")
            self._key(ord(ch))

    def submit(self):
        self._key(0xFF0D)  # Return
