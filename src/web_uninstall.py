"""让浏览器自己卸载网页应用。仅操作本次请求专用的单标签窗口。"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from background_browser import BrowserInUse, background_browser, check_isolation, run_isolated
from browser_window import BrowserWindow, verified_browser
from catalog import USER_APPLICATIONS, _load_desktop
from operations import (
    desktop_directory, plan_web_removal, standard_web_launcher, web_browser_command,
    web_management_url, web_profile_path,
)


def _approval(entry, plan):
    return json.dumps([entry.desktop_id, entry.name, asdict(plan)], default=os.fspath, sort_keys=True)


def _absent(path):
    # 权限错误和悬空链接不等于文件已移除。
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def uninstall_web_app(entry, plan) -> str | None:
    """GTK 主程序在后台调用。无障碍接口和 X11 连接都隔离在短生命周期的子进程内。"""
    if not standard_web_launcher(entry) or plan.warning or plan_web_removal(entry, desktop_directory()) != plan:
        raise OSError("入口发生变化或桌面文件归属不明，请重新确认")
    run_isolated(entry.web_app, Path(__file__).resolve(), _approval(entry, plan))
    if not _absent(plan.launcher.path):
        raise OSError("未能核实浏览器的卸载结果，请刷新后再试")
    if plan.shortcut:
        try:
            if not _absent(plan.shortcut.path):
                return "同名桌面文件仍在，管家已保留"
        except OSError:
            return "未能核实桌面快捷方式是否已移除"
    return None


def _read_request(request):
    name, _, _ = json.loads(request)
    if not name.endswith(".desktop") or name != Path(name).name:
        raise ValueError("启动器文件名无效")
    entry = _load_desktop(USER_APPLICATIONS / name, {})
    if not entry or not standard_web_launcher(entry):
        raise OSError("网页应用入口已变化，请先刷新")
    plan = plan_web_removal(entry, desktop_directory())
    if plan.warning or _approval(entry, plan) != request:
        raise OSError("网页应用或桌面快捷方式已变化，已停止卸载")
    return entry


def _wait(check, seconds, message):
    deadline = time.monotonic() + seconds
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise OSError(message)
        time.sleep(.075)


def _children(node):
    return [c for i in range(node.get_child_count()) if (c := node.get_child_at_index(i))]


def _walk(root, *, stop=()):
    """外层只看浏览器控件。通过 URI 校验后才遍历指定的内部页面。"""
    todo = [root]
    seen = 0
    while todo:
        node = todo.pop()
        seen += 1
        if seen > 1200:
            raise OSError("浏览器界面与预期不符，已停止")
        yield node
        if node.get_role() not in stop:
            todo.extend(_children(node))


def _only(nodes):
    items = list(nodes)
    return items[0] if len(items) == 1 else None


def _state(node, state):
    return node.get_state_set().contains(state)


def _button(nodes, names):
    return _only(n for n in nodes if n.get_role() == Role.PUSH_BUTTON and n.get_name().strip() in names)


def _press(button):
    if (not button or not all(_state(button, s) for s in (State.ENABLED, State.SHOWING, State.VISIBLE))
            or not button.get_n_actions() or button.get_action_name(0) != "press" or not button.do_action(0)):
        raise OSError("无法确认浏览器中的按钮，已停止操作")


def _scope(frame):
    controls = list(_walk(frame, stop=(Role.DOCUMENT_WEB, Role.DIALOG)))
    tab = _only(n for n in controls if n.get_role() == Role.PAGE_TAB)
    # Chrome 也会把地址栏的自动补全浮层暴露为一份独立文档。
    doc = _only(n for n in controls if n.get_role() == Role.DOCUMENT_WEB
                and n.get_document_attribute_value("URI") != "chrome://omnibox-popup.top-chrome/")
    bar = _only(n for n in controls if n.get_role() == Role.ENTRY
                and n.get_attributes().get("class") == "OmniboxViewViews")
    if not tab or not doc or not bar or tab.get_attributes().get("setsize") != "1":
        return None
    return tab, doc, bar


@dataclass(frozen=True)
class _Tab:
    """跟踪无障碍对象本身，防止把同一窗口内后来打开的标签当成原标签。"""
    frame: object
    tab: object
    bar: object

    def document(self):
        parts = _scope(self.frame)
        if not parts or parts[0] != self.tab or parts[2] != self.bar:
            return None
        return parts[1]

    def has_dialog(self):
        return any(n.get_role() == Role.DIALOG for n in _children(self.frame))

    def navigate(self, window, origin, url):
        def original_page():
            doc = self.document()
            return doc and doc.get_document_attribute_value("URI") == origin and not self.has_dialog()

        if not original_page():
            raise OSError("管家打开的页面已变化，未继续")
        window.select_address_bar()
        def address_focused():
            return _state(self.bar, State.FOCUSED) and self.tab.get_attributes().get("setsize") == "1"

        _wait(address_focused, 1.5, "地址栏未获得焦点，已停止操作")
        window.type_management_url(url, address_focused)

        def address_matches():
            return address_focused() and self.bar.get_text(0, -1) == url

        _wait(address_matches, 1.5, "管理地址校验失败，已停止操作")
        if not original_page() or not address_matches():
            raise OSError("操作窗口或地址栏已变化，未继续")
        window.submit()


def _find_frame(pid, marker, uri):
    desktop = Atspi.get_desktop(0)
    for app in _children(desktop):
        if app.get_process_id() != pid:
            continue
        for frame in _children(app):
            if frame.get_role() != Role.FRAME or marker not in frame.get_name():
                continue
            if frame.get_attributes().get("class") != "BrowserRootView":
                continue
            parts = _scope(frame)
            if parts and parts[1].get_document_attribute_value("URI") == uri:
                return _Tab(frame, parts[0], parts[2])
    return None


def _check_profile(tab, uri, profile):
    # SingletonLock 对同一浏览器下的所有配置共享。由当前标签确认实际配置目录。
    doc = tab.document()
    if (not doc or doc.get_document_attribute_value("URI") != uri
            or tab.bar.get_text(0, -1).removesuffix("/") != uri.removesuffix("/")):
        return False
    field = _only(n for n in _walk(doc) if n.get_attributes().get("id") == "profile_path")
    if not field or not field.get_name():
        return False
    if field.get_attributes().get("tag") != "td" or field.get_name() != str(profile):
        raise OSError("浏览器打开了其他用户配置，已停止卸载")
    return True


def _open_page(window, command, profile, browser, url):
    marker = "Manager-" + secrets.token_hex(12)
    with tempfile.TemporaryDirectory(prefix="ubuntu-app-manager-") as tmp:
        page = Path(tmp) / "uninstall.html"
        page.write_text(
            '<!doctype html><meta charset="utf-8"><title>应用管家 · ' + marker + '</title>'
            '<body style="font:18px sans-serif;text-align:center;margin:20vh auto">'
            '应用管家正在核对网页应用，请稍候…</body>', encoding="utf-8"
        )
        if not verified_browser(profile, browser, window.pid):
            raise OSError("后台浏览器已退出，未继续卸载")
        result = subprocess.run(
            [*command[:-1], "--ozone-platform=x11", page.as_uri()], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6,
        )
        if result.returncode:
            raise OSError("无法创建专用管理页面")
        _wait(lambda: window.identify(marker, profile, browser), 10,
              "未能核实后台浏览器窗口，未执行卸载")
        tab = _wait(lambda: _find_frame(window.pid, marker, page.as_uri()), 6,
                    "无法识别浏览器的单标签窗口，未执行卸载")
        version = "edge://version/" if browser == "msedge" else "chrome://version/"
        tab.navigate(window, page.as_uri(), version)
        _wait(lambda: _check_profile(tab, version, profile), 4, "无法核实浏览器用户配置，已停止卸载")
        tab.navigate(window, version, url)
        return tab


def _management_document(tab, url):
    doc = tab.document()
    if not doc:
        return None
    uri, address = doc.get_document_attribute_value("URI"), tab.bar.get_text(0, -1)
    if uri == "chrome-error://chromewebdata/" and address == url:
        raise _UnavailablePage("浏览器拦截了应用详情页，无法确认应用仍在。没有卸载或清理入口。")
    if url.startswith("edge://") and uri == "edge://apps/" and address.removesuffix("/") == "edge://apps":
        raise _UnavailablePage("Edge 返回了应用列表，没有找到该应用的详情。未执行卸载。")
    return doc if uri == url and address == url else None


class _UnavailablePage(OSError):
    """浏览器没有显示目标应用，允许关闭这次创建的错误页。"""


_UNINSTALL = {"卸载", "Uninstall"}
_DELETE_DATA = {
    "chrome": {"从 Chrome 中移除此应用的数据", "Remove this app's data from Chrome"},
    "chromium": {"从 Chromium 中移除此应用的数据", "Remove this app's data from Chromium"},
    "msedge": {"删除应用历史记录和数据", "Delete app history and data"},
}


def _uninstall_button(tab, url, name):
    doc = _management_document(tab, url)
    if not doc:
        return None
    nodes = list(_walk(doc))
    if not any(n.get_role() == Role.HEADING and n.get_name().strip() == name
               and n.get_attributes().get("level") == ("3" if url.startswith("edge://") else "1")
               for n in nodes):
        return None
    button = _button(nodes, _UNINSTALL)
    if not button:
        return None
    attrs = button.get_attributes()
    if url.startswith("edge://"):
        return button if attrs.get("tag") == "fluent-button" else None
    return button if attrs.get("id") == "uninstallButton" else None


def _confirmation(frame, name, browser):
    # 仅接受该窗口直接拥有的原生对话框，不接受网页模拟的确认按钮。
    dialog = _only(n for n in _children(frame) if n.get_role() == Role.DIALOG)
    if not dialog or dialog.get_attributes().get("class") != "RootView":
        return None
    if not any(word in dialog.get_name().casefold() for word in ("卸载", "uninstall")):
        return None
    nodes = list(_walk(dialog))
    if not any(n.get_role() == Role.STATIC and n.get_name().strip() == name for n in nodes):
        return None
    check = _only(n for n in nodes if n.get_role() == Role.CHECK_BOX)
    if (not check or check.get_name().strip() not in _DELETE_DATA.get(browser, ())
            or not all(_state(check, s) for s in (State.ENABLED, State.SHOWING, State.VISIBLE))):
        return None
    if _state(check, State.CHECKED) or _state(check, State.INDETERMINATE):
        raise OSError("浏览器选中了清除数据，管家已停止，未确认卸载")
    button = _button(nodes, _UNINSTALL)
    if (not button or button.get_attributes().get("class") != "MdTextButton"
            or not _state(button, State.IS_DEFAULT) or not _button(nodes, {"取消", "Cancel"})):
        return None
    return button


def _close_return_page(tab, window, url):
    """仅关闭专用标签内的错误页，或 Edge 返回的应用列表。"""
    doc = tab.document()
    if not doc or tab.has_dialog():
        return False
    uri, address = doc.get_document_attribute_value("URI"), tab.bar.get_text(0, -1)
    edge = url.startswith("edge://")
    if not ((uri == "chrome-error://chromewebdata/" and address == url)
            or (edge and uri == "edge://apps/" and address.removesuffix("/") == "edge://apps")):
        return False
    close_class = "EdgeTabCloseButton" if edge else "TabCloseButton"
    button = _only(n for n in _walk(tab.tab) if n.get_role() == Role.PUSH_BUTTON
                   and n.get_attributes().get("class") == close_class)
    window.require_focus()
    _press(button)
    return True


def _run(request, original_network):
    global Atspi, Role, State
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    Role, State = Atspi.Role, Atspi.StateType

    entry = _read_request(request)
    app = entry.web_app
    command = web_browser_command(app)
    profile = web_profile_path(app)
    if not command or not profile:
        raise OSError("当前浏览器配置不支持后台卸载")
    check_isolation(profile, original_network)
    Atspi.init()
    Atspi.set_timeout(1200, 3500)
    with background_browser(app, profile, command[0]) as pid:
        _remove(request, entry, profile, command, BrowserWindow(pid))


def _remove(request, entry, profile, command, window):
    from gi.repository import GLib
    app = entry.web_app
    url = web_management_url(app)
    tab = _open_page(window, command, profile, app.browser, url)
    try:
        button = _wait(lambda: _uninstall_button(tab, url, entry.name), 6,
                       "未找到匹配的卸载按钮。若应用已不存在，可仅清理本机入口。")
    except _UnavailablePage:
        try:
            _close_return_page(tab, window, url)
        except (GLib.Error, OSError):
            pass
        raise
    if tab.has_dialog():
        raise OSError("浏览器已有其他弹窗，未继续")
    resources = profile / "Web Applications" / "Manifest Resources" / app.app_id
    had_resources = resources.is_dir()
    window.require_focus()
    _press(button)
    approved_button = _wait(lambda: _confirmation(tab.frame, entry.name, app.browser),
                            3, "未找到匹配的确认窗口，未替你确认卸载")
    # 等待原生确认框完成显示动画，再核验文件、会话、应用和数据选项。
    time.sleep(.8)
    _read_request(request)
    if not verified_browser(profile, app.browser, window.pid) or not _management_document(tab, url):
        raise OSError("浏览器或应用页面已改变，未确认卸载")
    confirm = _confirmation(tab.frame, entry.name, app.browser)
    if not confirm or confirm != approved_button:
        raise OSError("已取消或确认窗口发生了变化，未继续卸载")
    window.require_focus()
    _press(confirm)
    _wait(lambda: _absent(entry.desktop_path) and (not had_resources or _absent(resources)),
          6, "浏览器尚未完成移除，请刷新后核对")
    if app.browser == "msedge":
        try:
            _wait(lambda: _close_return_page(tab, window, url), 1.5, "保留浏览器窗口")
        except (GLib.Error, OSError):
            pass


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--isolated":
        sys.exit(2)
    try:
        _run(sys.stdin.read(16384), int(sys.argv[2]))
    except BrowserInUse:
        print("browser-busy")
        sys.exit(3)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("error:" + str(exc))
        sys.exit(1)
    except Exception:
        print("error:无法核实浏览器的操作状态，请刷新后检查。不会自动清理文件")
        sys.exit(1)
    print("removed")
