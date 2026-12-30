"""只在浏览器空闲时，以独立显示和临时标签页会话运行浏览器。"""
from __future__ import annotations

import os
import re
import secrets
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from browser_window import supports_window_control, system_browser, verified_browser, xvfb_directory
from operations import web_browser_command, web_profile_path


class BrowserInUse(OSError):
    """用户先打开了浏览器，不能向它转发带页面的启动命令。"""


def browser_in_use(app) -> bool:
    """只检查当前机器上该数据目录的进程锁。旧锁一律交给浏览器自己处理。"""
    profile = web_profile_path(app)
    if not profile:
        raise OSError("找不到对应的浏览器配置，请刷新后重试")
    try:
        owner = os.readlink(profile.parent / "SingletonLock")
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise OSError("无法核对浏览器是否在使用这个配置") from exc
    host, _, process = owner.rpartition("-")
    if host != os.uname().nodename or not re.fullmatch(r"[0-9]{1,9}", process) or int(process) < 2:
        raise OSError("浏览器配置可能正被其他设备使用，已停止操作")
    try:
        os.kill(int(process), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _environment(runtime):
    env = os.environ.copy()
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_ACTIVATION_TOKEN",
                "DESKTOP_STARTUP_ID", "DESKTOP_AUTOSTART_ID", "GTK_A11Y"):
        env.pop(key, None)
    env.update(PATH=f"{runtime}:/usr/bin:/bin", GDK_BACKEND="x11", XDG_SESSION_TYPE="x11",
               GTK_IM_MODULE="gtk-im-context-simple", TMPDIR="/tmp")
    return env


def _check_keyring():
    """登录密钥环锁定时中止，避免在用户桌面弹出解锁窗口。不读取任何密钥。"""
    if "GNOME" not in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
        return
    from gi.repository import Gio, GLib

    def call(path, interface, method, args):
        return bus.call_sync("org.freedesktop.secrets", path, interface, method, args, None,
                             Gio.DBusCallFlags.NO_AUTO_START, 1000, None).unpack()[0]

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        default = call("/org/freedesktop/secrets", "org.freedesktop.Secret.Service",
                       "ReadAlias", GLib.Variant("(s)", ("default",)))
        if default == "/" or call(default, "org.freedesktop.DBus.Properties", "Get",
                                  GLib.Variant("(ss)", ("org.freedesktop.Secret.Collection", "Locked"))):
            raise OSError("登录密钥环尚未解锁，已停止后台卸载。解锁后可重试")
    except GLib.Error as exc:
        raise OSError("无法核实登录密钥环状态，已停止后台卸载") from exc


def _isolated_command(app, script):
    profile = web_profile_path(app)
    browser = web_browser_command(app)
    runtime = xvfb_directory()
    if not runtime or not supports_window_control():
        raise OSError("缺少后台卸载组件，请更新应用管家。不会打开前台浏览器")
    if not profile or not browser or not system_browser(app.browser, browser[0]):
        raise OSError("无法核对浏览器程序或配置，请重新检查")
    if profile.resolve() != profile or not (profile / "Preferences").is_file():
        raise OSError("浏览器配置不完整或路径有变化，已停止卸载")
    # 网络命名空间也会隔开抽象 X11 套接字。用户的会话总线仍用于无障碍和密钥环。
    command = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-net", "--bind", "/", "/",
               "--dev", "/dev", "--tmpfs", "/tmp/.X11-unix"]
    for name in ("Sessions", "Session Storage"):
        path = profile / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise OSError("浏览器会话目录异常，已停止卸载")
        if name == "Sessions" or path.is_dir():
            command.extend(["--tmpfs", str(path)])
    command.extend([
        str(runtime / "xvfb-run"), "-a", "-n", str(200 + secrets.randbelow(5000)),
        "-s", "-screen 0 1360x900x24 -nolisten tcp -noreset",
        "/usr/bin/python3", str(script), "--isolated", str(os.stat("/proc/self/ns/net").st_ino),
    ])
    return command, _environment(runtime)


def run_isolated(app, script, approval):
    command, env = _isolated_command(app, script)
    if browser_in_use(app):
        raise BrowserInUse("浏览器正在运行")
    _check_keyring()
    proc = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    try:
        output, _ = proc.communicate(approval, timeout=55)
    except subprocess.TimeoutExpired as exc:
        # 只结束本次专用进程组，不触碰已在运行的用户浏览器。
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise OSError("后台操作超时，未能核实卸载结果，请刷新后检查") from exc
    # Ubuntu 的 xvfb-run 会把辅助程序的标准错误并入标准输出。
    result = output.rstrip().rpartition("\n")[2]
    if proc.returncode == 3 and result == "browser-busy":
        raise BrowserInUse("浏览器正在运行")
    if proc.returncode or result != "removed":
        reason = result.removeprefix("error:") if result.startswith("error:") else ""
        raise OSError(reason or "未能完成后台卸载，请检查隔离组件或刷新后重试")


def check_isolation(profile, original_network):
    """即使手动运行辅助程序也不能操作用户会话中的窗口。"""
    if (os.stat("/proc/self/ns/net").st_ino == original_network
            or not re.fullmatch(r":[0-9]+", os.environ.get("DISPLAY", ""))
            or os.environ.get("WAYLAND_DISPLAY")
            or not Path("/tmp/.X11-unix").is_mount()
            or not (profile / "Sessions").is_mount()):
        raise OSError("无法隔离桌面或浏览器会话，已停止操作")


@contextmanager
def background_browser(app, profile, executable):
    if browser_in_use(app):
        raise BrowserInUse("浏览器正在运行")
    # 先以不打开窗口的命令取得浏览器自己的锁。若用户这时打开浏览器，
    # 后台实例会退出，绝不向已经运行的实例转发管理页面。
    start = [executable, "--profile-directory=" + app.profile, "--ozone-platform=x11",
             "--no-startup-window", "--keep-alive-for-test", "--no-default-browser-check", "--no-first-run",
             "--disable-background-mode", "--disable-background-networking", "--disable-gpu",
             "--disable-notifications", "--mute-audio", "--force-renderer-accessibility"]
    proc = subprocess.Popen(start, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 9
        while True:
            if proc.poll() is not None:
                if browser_in_use(app):
                    raise BrowserInUse("浏览器已重新打开")
                raise OSError("浏览器不支持本次后台启动，未执行卸载")
            if verified_browser(profile, app.browser, proc.pid) and (profile.parent / "SingletonSocket").exists():
                break
            if time.monotonic() >= deadline:
                raise OSError("没有取得专用浏览器会话，未执行卸载")
            time.sleep(.07)
        yield proc.pid
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=7)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise OSError("后台浏览器未能正常退出，请刷新后检查")
