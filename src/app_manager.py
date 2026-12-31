#!/usr/bin/python3
"""应用管家 · Ubuntu 原生应用目录与桌面快捷方式管理。"""
from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import running_apps
import self_update
import steam_cleanup
from app_info import APPLICATION_ID, PROJECT_URL, VERSION
from catalog import APPLICATION_DIRS, AppEntry, _exec_argv, appimage_dirs, discover_apps
from cli_tools import apt_record_paths
from background_browser import BrowserInUse, browser_in_use
from browser_window import supports_window_control
from web_uninstall import uninstall_web_app
from local_apps import LocalRemoval, local_app_candidate, plan_local_removal, trash_local_app
from operations import (
    DesktopIndex, FileVersion, appimage_approval, appimage_selection_target, apt_removal_command, create_shortcut,
    desktop_directory, integrate_appimage, launcher_path, load_categories, load_favorites, load_view,
    open_application, plan_appimage_removal, plan_web_removal, preview_apt_removal,
    save_categories, save_favorites, save_view,
    run_cli_command, standard_web_launcher, trash_appimage, trash_cli, trash_shortcut,
    trash_web_launchers, uninstall_command, verify_package_removal, web_browser_command, web_resources_missing,
)

from ui_widgets import HERE, ICON, WindowMenus, accessible, action_button, app_icon, box, image_for, label, symbol
from deb_view import DebPanel
from storage_view import StoragePanel
from update_view import UpdatePanel
from updates import target_for

SOURCES = {
    "apt": ("APT / DEB", "package-x-generic"),
    "snap": ("Snap", "application-x-addon"),
    "flatpak": ("Flatpak", "system-software-install"),
    "appimage": ("AppImage", "application-x-executable"),
    "web": ("网页应用", "web-browser"),
    "other": ("其他来源", "folder"),
}
SECTIONS = {
    "personal": ("自己安装", "user-home"),
    "system": ("系统自带", "computer"),
    "cli": ("命令行工具", "utilities-terminal"),
    "all": ("全部应用", "view-grid"),
    "starred": ("我的收藏", "starred"),
    "desktop": ("已在桌面", "user-desktop"),
    "missing": ("未在桌面", "list-add"),
    "updates": ("应用更新", "software-update-available"),
    "deb": ("安装 DEB", "folder-download"),
    "storage": ("存储空间", "drive-harddisk"),
}
SECTION_HINTS = {
    "personal": "装好 Ubuntu 后添加的图形应用，包括随其他软件安装的工具和来源未明的应用。可在“…”中调整分类。",
    "system": "按本机初装清单和预装 Snap 识别。缺少记录时会参考已装桌面的默认组件。可在“…”中调整分类。",
    "cli": "用户命令和通过 APT 手动安装的命令行工具  Ctrl+7",
    "all": "包括自己安装的应用、系统自带的应用和命令行工具  Ctrl+1",
    "storage": "查看磁盘占用、隐藏目录分布、大文件与分级清理建议  Ctrl+8",
}
SORTS = ("名称 A–Z", "名称 Z–A", "最近更新")
ERRORS = (OSError, GLib.Error, ValueError)
SHORTCUTS = (
    ("搜索应用", "Ctrl + F"), ("打开匹配的应用或复制命令", "Enter"),
    ("刷新当前列表", "F5"), ("全选当前结果", "Ctrl + Shift + A"),
    ("关闭菜单、清空搜索或取消选择", "Esc"), ("全部应用 / 收藏 / 桌面 / 网页应用", "Ctrl + 1 / 2 / 3 / 4"),
    ("应用更新", "Ctrl + 5"), ("安装 DEB", "Ctrl + 6"), ("命令行工具", "Ctrl + 7"),
    ("存储空间", "Ctrl + 8"), ("选择 DEB 安装包", "Ctrl + O"),
    ("切换列表和网格", "Ctrl + G"), ("打开桌面文件夹", "Ctrl + D"),
)


def desktop_shortcut_path(entry: AppEntry) -> Path:
    return launcher_path(desktop_directory(), entry)


def create_desktop_shortcut(entry: AppEntry) -> Path:
    create_shortcut(entry, desktop_directory())
    return desktop_shortcut_path(entry)


def _exact_match(entry: AppEntry, term: str) -> bool:
    return entry.name.casefold() == term or bool(
        entry.cli and any(name.casefold() == term for name in entry.cli.aliases))


def subtitle(entry: AppEntry) -> str:
    if entry.cli:
        tool = entry.cli
        fields = [tool.command if tool.name != tool.command else "", tool.version, tool.manager]
        if tool.npm:
            fields.append(tool.npm.prefix.name)
        elif tool.package and tool.package != tool.command:
            fields.append(tool.package)
        elif not tool.version:
            fields.append(str(tool.entrypoint.parent).replace(str(Path.home()), "~", 1))
        return " · ".join(filter(None, fields))
    if entry.source == "appimage" and not entry.desktop_path:
        return "未加入应用菜单"
    if entry.web_app:
        return f"{entry.web_app.browser_name} · {entry.web_app.profile_label}"
    if entry.package:
        return entry.package
    if entry.comment and entry.comment.casefold() != entry.name.casefold():
        return " ".join(entry.comment.split())
    return entry.desktop_id


def category_description(entry: AppEntry) -> str:
    name = SECTIONS[entry.category][0]
    if entry.category_override:
        return name + "（手动分类）"
    if entry.desktop_default:
        return name + "（根据桌面默认组件推断）"
    if entry.preinstalled is None:
        return "初装记录未核实，暂列在“自己安装”"
    return name


def missing_program(entry):
    if entry.cli:
        return None if entry.cli.entrypoint.is_file() else str(entry.cli.entrypoint)
    if entry.appimage_path:
        return None
    command = _exec_argv(entry.exec_line)
    if command and not shutil.which(command[0]):
        return command[0]
    return None


class ConfirmDialog(Gtk.Dialog):
    def __init__(self, parent, title, message, confirm_label, *, destructive=False, detail=""):
        super().__init__(transient_for=parent, modal=True, title=title, destroy_with_parent=True)
        self.add_css_class("manager-dialog")
        self.set_default_size(440, -1)
        self.add_button("取消", Gtk.ResponseType.CANCEL)
        confirm = self.add_button(confirm_label, Gtk.ResponseType.OK)
        confirm.add_css_class("destructive-action" if destructive else "primary")
        self.set_default_response(Gtk.ResponseType.CANCEL)
        area = self.get_content_area()
        area.add_css_class("dialog-body")
        prompt = label(message, "dialog-message")
        prompt.set_wrap(True)
        prompt.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        prompt.set_max_width_chars(52)
        area.append(prompt)
        if detail:
            info = label(detail, "dialog-detail")
            info.set_wrap(True)
            info.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            info.set_selectable(True)
            info.set_max_width_chars(52)
            scroller = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=300)
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroller.set_child(info)
            area.append(scroller)


def row_controls(owner, entry):
    check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
    check.add_css_class("pick")
    accessible(check, f"选择 {entry.name}")
    check.connect("toggled", lambda button: owner.toggle_selection(entry, button.get_active()))
    star = action_button("", lambda: owner.toggle_favorite(entry), "star-button")
    if entry.cli:
        check.set_visible(False)
        check.set_sensitive(False)
        shortcut = action_button("复制命令", lambda: owner.copy_cli_command(entry), "desktop-action")
    else:
        shortcut = action_button("放到桌面", lambda: owner.toggle_shortcut(entry), "desktop-action")
    more = owner.menus.button(symbol("view-more-horizontal", 18), f"{entry.name} 的更多操作",
                             lambda: owner.row_menu(entry))
    return check, star, shortcut, more


def show_favorite(star, entry, saved):
    icon = "starred" if saved else "non-starred"
    if not isinstance(star.get_child(), Gtk.Image) or star.get_child().get_icon_name() != icon + "-symbolic":
        star.set_child(symbol(icon, 17))
        accessible(star, ("取消收藏 " if saved else "收藏 ") + entry.name)
        if saved:
            star.add_css_class("saved")
        else:
            star.remove_css_class("saved")


def show_desktop_status(button, entry, version, error, missing=None, stale=False):
    if entry.cli:
        button.set_label("复制命令")
        button.set_sensitive(True)
        accessible(button, f"复制命令 {entry.exec_line}")
        return
    button.set_sensitive(not error)
    if version:
        button.add_css_class("on-desktop")
        button.set_label("已在桌面 ✓ · 移除")
        accessible(button, f"{entry.name} 已在桌面，点击移除快捷方式。应用会保留。\n{version.path}")
    elif stale and not error:
        button.remove_css_class("on-desktop")
        button.set_label("未在桌面")
        button.set_sensitive(False)
        accessible(button, "未找到网页应用资源，暂不创建快捷方式")
    elif entry.web_app and missing and not error:
        button.remove_css_class("on-desktop")
        button.set_label("清理失效入口…")
        accessible(button, f"清理 {entry.name} 的 Ubuntu 菜单入口，保留浏览器中的应用")
    else:
        button.remove_css_class("on-desktop")
        button.set_label("同名文件" if error else "放到桌面")
        accessible(button, error or f"将 {entry.name} 放到桌面")


@dataclass
class AppState:
    entry: AppEntry
    modified: int
    missing: str | None
    stale: bool
    broken_web: bool
    can_uninstall: bool
    version: FileVersion | None = None
    error: str = ""

    def sync_shortcut(self, index: DesktopIndex):
        if self.entry.cli:
            self.version, self.error = None, ""
            return
        try:
            self.version, self.error = index.lookup(self.entry), ""
        except ERRORS as exc:
            self.version, self.error = None, str(exc)


def _build_state(entry: AppEntry) -> AppState:
    path = entry.desktop_path or entry.appimage_path or (entry.cli and entry.cli.path)
    try:
        modified = path.stat().st_mtime_ns if path else 0
    except OSError:
        modified = 0
    missing = missing_program(entry)
    stale = bool(entry.web_app and web_resources_missing(entry.web_app))
    broken_web = bool(entry.web_app and (missing or stale))
    can_uninstall = bool(
        entry.web_app or entry.appimage_path or appimage_selection_target(entry)
        or local_app_candidate(entry)
    )
    return AppState(entry, modified, missing, stale, broken_web, can_uninstall)


class _LazyWidgets(dict):
    """只为当前可见视图创建控件；直接按 ID 索引（如交互测试）时才即时补建单项。"""

    def __init__(self, states: dict[str, AppState], factory):
        super().__init__()
        self._states = states
        self._factory = factory

    def __contains__(self, key):
        return key in self._states

    def __getitem__(self, key):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        if key in self._states:
            return self._factory(self._states[key])
        raise KeyError(key)


class AppRow(Gtk.ListBoxRow):
    def __init__(self, owner, state: AppState):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.state = state
        entry = self.entry = state.entry
        self.check, self.star, self.shortcut_button, self.more = row_controls(owner, entry)
        content = box(10, css="app-row")
        content.append(self.check)
        self.identity = identity = box(13)
        identity.append(app_icon(entry, 40))
        text = box(3, vertical=True)
        text.set_valign(Gtk.Align.CENTER)
        text.append(label(entry.name, "app-name", expand=True, truncate=True))
        description = f"缺少启动程序 · {state.missing}" if state.missing else subtitle(entry)
        if state.stale:
            description = f"{subtitle(entry)} · 可能是残留入口"
        elif entry.web_app and state.missing:
            description = f"{subtitle(entry)} · 缺少启动程序"
        text.append(label(description, "warning" if state.missing or state.stale else "app-caption",
                          expand=True, truncate=True))
        identity.append(text)
        identity.set_hexpand(True)
        detail = description if entry.web_app or state.missing else entry.comment or description
        if state.missing and entry.web_app:
            detail += "\n" + state.missing
        identity.set_tooltip_text(entry.name + "\n" + detail)
        content.append(identity)
        self.source = label(entry.source_label, "source-pill", align=0.5)
        self.source.add_css_class(f"src-{entry.source}")
        self.source.set_valign(Gtk.Align.CENTER)
        self.source.set_halign(Gtk.Align.START)
        source_cell = box(0, css="source")
        source_cell.set_valign(Gtk.Align.CENTER)
        source_cell.append(self.source)
        content.append(source_cell)
        content.append(self.shortcut_button)
        if entry.cli and entry.cli.target:
            action, callback = "查看更新", owner._show_updates_for
        elif entry.cli and entry.cli.update_command:
            action, callback = "更新…", owner.update_cli
        elif state.broken_web or entry.cli:
            action, callback = "详情", owner._details
        else:
            action, callback = "打开", owner.launch
        self.open_button = action_button(action, lambda: callback(entry), "open-action",
                                         tooltip=f"{action} {entry.name}")
        content.append(self.open_button)
        self.uninstall_button = None
        if state.can_uninstall:
            self.uninstall_button = uninstall_action(owner, entry, state.stale)
            content.append(self.uninstall_button)
        content.append(self.star)
        content.append(self.more)
        self.set_child(content)

    @property
    def version(self):
        return self.state.version

    @property
    def error(self):
        return self.state.error

    @property
    def missing(self):
        return self.state.missing

    @property
    def stale(self):
        return self.state.stale

    @property
    def broken_web(self):
        return self.state.broken_web

    @property
    def modified(self):
        return self.state.modified

    def sync_shortcut(self, index: DesktopIndex | None = None):
        if index is not None:
            self.state.sync_shortcut(index)
        show_desktop_status(
            self.shortcut_button, self.entry, self.state.version, self.state.error,
            self.state.missing, self.state.stale,
        )


def uninstall_action(owner, entry, stale):
    text = "清理" if stale else "卸载"
    hint = entry.appimage_path or subtitle(entry)
    return action_button(text, lambda: owner.uninstall(entry), "uninstall-action",
                         tooltip=f"{text} {entry.name}（{hint}）")


class AppTile(Gtk.FlowBoxChild):
    def __init__(self, owner, state: AppState):
        super().__init__(focusable=False)
        self.state = state
        entry = self.entry = state.entry
        self.check, self.star, self.shortcut_button, self.more = row_controls(owner, entry)
        card = box(4, vertical=True, css="app-tile")
        bar = box(2)
        bar.append(self.check)
        if state.can_uninstall:
            bar.append(uninstall_action(owner, entry, state.stale))
        bar.append(box())
        bar.get_last_child().set_hexpand(True)
        bar.append(self.star)
        bar.append(self.more)
        card.append(bar)
        launch = action_button("", lambda: owner._details(entry) if entry.cli else owner.launch(entry),
                               "tile-launch", tooltip=f"查看 {entry.name} 详情" if entry.cli else f"打开 {entry.name}")
        title = box(8, vertical=True)
        title.append(app_icon(entry, 54))
        text = f"{entry.name} · {subtitle(entry)}" if entry.web_app else entry.name
        name = label(entry.name, "app-name", expand=True, truncate=True, align=0.5)
        name.set_max_width_chars(16)
        if state.stale:
            name.add_css_class("warning")
            accessible(launch, f"{text} 可能是残留入口，查看清理选项")
        elif state.missing:
            name.add_css_class("warning")
            accessible(launch, f"{text} 缺少启动程序" + ("，查看卸载选项" if entry.web_app else ""))
        elif entry.web_app:
            accessible(launch, f"打开 {entry.name}（{subtitle(entry)}）")
        title.append(name)
        if entry.web_app or entry.cli:
            caption = label(subtitle(entry), "app-caption", truncate=True, align=0.5)
            caption.set_max_width_chars(20)
            title.append(caption)
        launch.set_child(title)
        card.append(launch)
        card.append(self.shortcut_button)
        self.set_child(card)


class AppManagerWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, *, async_load=False):
        super().__init__(application=app, title="应用管家")
        self.set_default_size(1100, 765)
        self.set_size_request(710, 455)
        self.set_icon_name(ICON)
        self.add_css_class("manager")
        self.apps: list[AppEntry] = []
        self.states: dict[str, AppState] = {}
        self.rows: dict[str, AppRow] = _LazyWidgets(self.states, self._ensure_row)
        self.tiles: dict[str, AppTile] = _LazyWidgets(self.states, self._ensure_tile)
        self.selected_ids: set[str] = set()
        self.favorites = load_favorites()
        self.view = "personal"
        self.grid_mode, self.sort_index = load_view()
        self._progressive = async_load
        self._row_layout = (True, False, False)
        self._render_idle = 0
        self._render_queue: list[AppState] = []
        self._render_grid = False
        self._deb_watch_idle = 0
        self.shown: list[AppEntry] = []
        self.ranks = {}
        self.updating = False
        self.scanning = False
        self.rescan = False
        self.disposed = False
        self.sidebar_hidden = False
        self._desktop_watch = self._refresh_watch = self._toast_watch = 0
        self._toast_pending = False
        self.desktop_monitor = None
        self.catalog_monitors = []
        self._busy = set()
        self._appimage_job = None
        self._local_job = None
        self._package_job = None
        self._cli_job = None
        self._appimage_chooser = None
        self._web_job = None
        self._web_watch = 0
        self._web_failure = None
        self._self_update_timer = 0
        self._self_update_checking = False
        self._self_update_release: self_update.SelfRelease | None = None
        self.overlay = Gtk.Overlay()
        self.menus = WindowMenus(self, self.overlay)
        self._install_css()
        self._build_header()
        self._build_content()
        self._bind_keys()
        self._watch_files(async_load)
        self.connect("close-request", self._on_close)
        self.connect("notify::is-active", self._on_active)
        self.connect("notify::default-width", self._on_width)
        self.refresh(background=async_load)
        if async_load:
            self._deb_watch_idle = GLib.idle_add(self._start_deb_watch)
            self._self_update_timer = GLib.timeout_add_seconds(2, self._auto_check_self_update)

    def _start_deb_watch(self):
        self._deb_watch_idle = 0
        if not self.disposed:
            self.debs.watch()
        return GLib.SOURCE_REMOVE

    def _auto_check_self_update(self):
        self._self_update_timer = 0
        if not self.disposed:
            self.check_self_update(manual=False)
        return GLib.SOURCE_REMOVE

    def _install_css(self):
        display = self.get_display()
        self.css = Gtk.CssProvider()
        self.css.load_from_path(str(HERE / "style.css"))
        Gtk.StyleContext.add_provider_for_display(display, self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.theme = Gtk.Settings.get_for_display(display)
        self._theme_signal = self.theme.connect("notify::gtk-theme-name", self._theme_changed)
        self._dark_signal = self.theme.connect("notify::gtk-application-prefer-dark-theme", self._theme_changed)
        self._theme_changed()

    def _theme_changed(self, *_):
        dark = (self.theme.props.gtk_application_prefer_dark_theme or
                "dark" in self.theme.props.gtk_theme_name.lower())
        if dark:
            self.add_css_class("night")
        else:
            self.remove_css_class("night")

    def _build_header(self):
        self.side_sizes = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        handle = Gtk.WindowHandle()
        header = box(css="topbar")
        handle.set_child(header)
        self.set_titlebar(handle)
        brand = box(10, css="brand")
        brand.set_hexpand(False)
        brand.append(image_for(ICON, 37))
        brand.append(label("应用管家", "brand-name", expand=True))
        self.side_sizes.add_widget(brand)
        header.append(brand)
        self.panel_toggle = action_button("", self._toggle_sidebar, "icon-button",
                                          icon="sidebar-hide", tooltip="收起侧栏")
        brand.append(self.panel_toggle)
        tools = box(8, css="search-tools")
        header.append(tools)
        self.search = Gtk.SearchEntry(placeholder_text="搜索应用、包名或来源", hexpand=True)
        self.search.add_css_class("search-box")
        self.search.update_property([Gtk.AccessibleProperty.LABEL], ["搜索应用、包名或来源"])
        self.search.connect("changed", self._on_search)
        self.search.connect("activate", self._search_enter)
        self.search.connect("stop-search", lambda *_: self._escape())
        self.search.set_key_capture_widget(self)
        self.search.connect("search-started", self._start_typing)
        search_area = Gtk.Overlay(hexpand=True)
        search_area.set_child(self.search)
        self.keycap = label("Ctrl  F", "keycap")
        self.keycap.set_can_target(False)
        self.keycap.set_valign(Gtk.Align.CENTER)
        self.keycap.set_halign(Gtk.Align.END)
        search_area.add_overlay(self.keycap)
        tools.append(search_area)
        self.refresh_button = action_button("", self._refresh_current, "icon-button", icon="view-refresh",
                                            tooltip="刷新应用列表  F5")
        tools.append(self.refresh_button)
        self.main_button = self.menus.button(symbol("open-menu", 18), "主菜单", self._main_menu)
        tools.append(self.main_button)
        tools.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, margin_top=7, margin_bottom=7))
        tools.append(Gtk.WindowControls.new(Gtk.PackType.END))

    def _build_content(self):
        self.set_child(self.overlay)
        body = box()
        self.overlay.set_child(body)
        self.sidebar = box(vertical=True, css="sidebar")
        self.sidebar.set_hexpand(False)
        self.side_sizes.add_widget(self.sidebar)
        body.append(self.sidebar)
        self._build_sidebar()
        main = box(vertical=True, css="library")
        main.set_hexpand(True)
        body.append(main)

        toolbar = box(10, css="library-head")
        self.heading = label(SECTIONS[self.view][0], "title")
        toolbar.append(self.heading)
        self.count = label("", "counter")
        self.count.set_valign(Gtk.Align.CENTER)
        toolbar.append(self.count)
        spacer = box()
        spacer.set_hexpand(True)
        toolbar.append(spacer)
        order_content = box(7)
        order_content.append(symbol(("view-sort-ascending", "view-sort-descending", "clock")[self.sort_index], 15))
        self.sort_label = label(SORTS[self.sort_index])
        order_content.append(self.sort_label)
        order_content.append(symbol("go-down", 12))
        self.order = self.menus.button(order_content, "排序方式，最近更新按启动器或程序文件的修改时间排列",
                                      self._sort_menu, "sort-menu")
        toolbar.append(self.order)
        switch = box(2, css="view-switch")
        switch.set_valign(Gtk.Align.CENTER)
        self.list_button = Gtk.ToggleButton()
        self.grid_button = Gtk.ToggleButton()
        self.grid_button.set_group(self.list_button)
        for btn, name, title in ((self.list_button, "view-list", "列表视图"),
                                 (self.grid_button, "view-grid", "网格视图")):
            btn.set_child(symbol(name, 16))
            accessible(btn, title + "  Ctrl+G")
            switch.append(btn)
        (self.grid_button if self.grid_mode else self.list_button).set_active(True)
        self.list_button.connect("clicked", lambda *_: self.set_grid(False))
        self.grid_button.connect("clicked", lambda *_: self.set_grid(True))
        self.view_switch = switch
        toolbar.append(switch)
        self.updates = UpdatePanel(self)
        toolbar.append(self.updates.tools)
        self.debs = DebPanel(self)
        toolbar.append(self.debs.tools)
        self.storage = StoragePanel(self)
        toolbar.append(self.storage.tools)
        main.append(toolbar)
        self._build_web_status(main)
        self._build_self_update_banner(main)

        self.column_bar = box(10, css="column-bar")
        self.select_all = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.select_all.add_css_class("pick")
        accessible(self.select_all, "全选当前结果  Ctrl+Shift+A")
        self.select_all.connect("toggled", self._on_select_all)
        self.column_bar.append(self.select_all)
        self.column_name = label("应用名称", expand=True)
        self.column_bar.append(self.column_name)
        self.source_header = label("安装来源", "source")
        self.column_bar.append(self.source_header)
        self.desktop_header = label("桌面快捷方式", "desktop-header", align=0.5)
        self.column_bar.append(self.desktop_header)
        self.operation_header = label("操作", "operations-header", align=0.5)
        self.column_bar.append(self.operation_header)
        main.append(self.column_bar)
        self.pages = Gtk.Stack(vexpand=True, hexpand=True, hhomogeneous=False, vhomogeneous=False)
        main.append(self.pages)
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("app-list")
        self.list_box.add_css_class("list-card")
        self.list_box.set_valign(Gtk.Align.START)
        self.list_box.set_sort_func(self._compare)
        self.scroller = self._page(self.list_box, "list")
        self.grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                row_spacing=12, column_spacing=12,
                                min_children_per_line=1, max_children_per_line=8,
                                valign=Gtk.Align.START)
        self.grid.add_css_class("tiles")
        self.grid.set_sort_func(self._compare)
        self.grid_scroller = self._page(self.grid, "grid")
        self.pages.add_named(self.updates, "updates")
        self.pages.add_named(self.debs, "deb")
        self.pages.add_named(self.storage, "storage")
        self._build_empty()
        self._build_batch_bar(main)
        self._build_toast()

    def _build_web_status(self, main):
        self.web_status = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                       transition_duration=130)
        self.job_bar = box(12, css="job-bar")
        self.job_icon = symbol("alarm", 21)
        self.job_spinner = Gtk.Spinner()
        self.job_bar.append(self.job_icon)
        self.job_bar.append(self.job_spinner)
        info = box(3, vertical=True)
        self.job_title = label("", "job-title", expand=True, truncate=True)
        self.job_text = label("", "secondary", expand=True)
        self.job_text.set_wrap(True)
        self.job_text.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.job_text.set_max_width_chars(46)
        info.append(self.job_title)
        info.append(self.job_text)
        self.job_bar.append(info)
        self.job_action = action_button("取消等待", self._web_action, "outline")
        self.job_close = action_button("", self._hide_web_status, "icon-button",
                                       icon="window-close", tooltip="关闭卸载提示")
        self.job_bar.append(self.job_action)
        self.job_bar.append(self.job_close)
        self.web_status.set_child(self.job_bar)
        main.append(self.web_status)

    def _build_sidebar(self):
        nav = box(1, vertical=True, css="nav")
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(nav)
        self.sidebar.append(scroll)
        self.nav_buttons = {}
        self.nav_counts = {}
        groups = (
            ("应用库", ("personal", "system", "cli", "all")),
            ("桌面与收藏", ("starred", "desktop", "missing")),
            ("维护与清理", ("updates", "deb", "storage")),
        )

        def make_nav_button(key, name, icon):
            button = Gtk.ToggleButton()
            if self.nav_buttons:
                button.set_group(self.nav_buttons["personal"])
            button.add_css_class("nav-item")
            row = box(10)
            row.append(symbol(icon, 16))
            row.append(label(name, expand=True, truncate=True))
            self.nav_counts[key] = label("0", "nav-count", align=1)
            self.nav_counts[key].set_valign(Gtk.Align.CENTER)
            row.append(self.nav_counts[key])
            button.set_child(row)
            button.connect("clicked", lambda _, view=key: self.select_view(view))
            button.update_property([Gtk.AccessibleProperty.LABEL], [name])
            if key in SECTION_HINTS:
                button.set_tooltip_text(SECTION_HINTS[key])
            self.nav_buttons[key] = button
            return button

        for idx, (section_title, keys) in enumerate(groups):
            heading = label(section_title, "nav-section")
            if idx == 0:
                heading.add_css_class("first")
            nav.append(heading)
            for key in keys:
                name, icon = SECTIONS[key]
                nav.append(make_nav_button(key, name, icon))

        # 安装来源分组支持折叠收起，保持左侧栏清爽且首屏不裁切顶部条目。
        sources_toggle = Gtk.ToggleButton(active=True)
        sources_toggle.add_css_class("nav-section-toggle")
        toggle_row = box(6)
        toggle_row.append(label("安装来源", "nav-section-label", expand=True))
        self._sources_arrow = symbol("pan-down", 13)
        toggle_row.append(self._sources_arrow)
        sources_toggle.set_child(toggle_row)
        accessible(sources_toggle, "展开或收起安装来源列表")
        nav.append(sources_toggle)

        self._sources_revealer = Gtk.Revealer(
            reveal_child=True,
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            transition_duration=140,
        )
        sources_box = box(1, vertical=True)
        for key, (name, icon) in SOURCES.items():
            sources_box.append(make_nav_button(key, name, icon))
        self._sources_revealer.set_child(sources_box)
        nav.append(self._sources_revealer)

        def on_sources_toggle(btn):
            opened = btn.get_active()
            self._sources_revealer.set_reveal_child(opened)
            self._sources_arrow.set_from_icon_name("pan-down-symbolic" if opened else "pan-end-symbolic")

        sources_toggle.connect("toggled", on_sources_toggle)
        self.nav_buttons[self.view].set_active(True)

        # 底部常用入口改为紧凑双栏，释放纵向空间并减少视觉堆叠。
        footer = box(6, css="nav-footer")
        footer.set_homogeneous(True)
        for title, icon, func, tip in (
            ("桌面文件夹", "folder-open", self.open_desktop, str(desktop_directory())),
            ("快捷键", "preferences-desktop-keyboard", self._show_shortcuts, "查看键盘快捷键  F1"),
        ):
            button = action_button("", func, "nav-footer-btn", tooltip=tip)
            line = box(6)
            line.set_halign(Gtk.Align.CENTER)
            line.append(symbol(icon, 15))
            line.append(label(title, truncate=True))
            button.set_child(line)
            footer.append(button)
        self.sidebar.append(footer)

    def _page(self, contents, name):
        scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(contents)
        scroller.get_vadjustment().connect("value-changed", lambda *_: self.menus.close())
        self.pages.add_named(scroller, name)
        return scroller

    def _build_empty(self):
        empty = box(9, vertical=True, css="empty")
        empty.set_valign(Gtk.Align.CENTER)
        empty.set_halign(Gtk.Align.CENTER)
        self.empty_icon = symbol("edit-find", 42)
        empty.append(self.empty_icon)
        self.empty_title = label("", "empty-title", align=0.5)
        self.empty_detail = label("", "secondary", align=0.5)
        self.empty_detail.set_wrap(True)
        self.empty_detail.set_justify(Gtk.Justification.CENTER)
        empty.append(self.empty_title)
        empty.append(self.empty_detail)
        self.steam_files = action_button("检查 Steam 本地文件…", self._inspect_steam, "outline")
        self.steam_files.set_halign(Gtk.Align.CENTER)
        empty.append(self.steam_files)
        self.reset = action_button("查看全部应用", self._reset_view, "primary")
        self.reset.set_halign(Gtk.Align.CENTER)
        self.reset.set_margin_top(9)
        empty.append(self.reset)
        self.pages.add_named(empty, "empty")
        loading = box(12, vertical=True)
        loading.set_valign(Gtk.Align.CENTER)
        loading.append(Gtk.Spinner(spinning=True))
        loading.append(label("正在查找应用…", "secondary", align=0.5))
        self.pages.add_named(loading, "loading")
        self.pages.set_visible_child_name("loading")

    def _build_batch_bar(self, main):
        self.batch = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP,
                                  transition_duration=135)
        bar = box(8, css="batch-bar")
        self.selection_text = label("", "selection-text", expand=True, truncate=True)
        bar.append(self.selection_text)
        bar.append(action_button("清空", self.clear_selection, "quiet", tooltip="清空全部勾选"))
        self.bulk_remove = action_button("移出桌面", self.bulk_remove_shortcuts, "outline")
        self.bulk_add = action_button("放到桌面", self.bulk_shortcut, "primary")
        bar.append(self.bulk_remove)
        bar.append(self.bulk_add)
        self.batch.set_child(bar)
        main.append(self.batch)

    def _build_toast(self):
        self.toast = Gtk.Revealer(halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin_bottom=22,
                                  transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                  transition_duration=130)
        body = box(10, css="toast")
        self.toast_icon = symbol("object-select")
        body.append(self.toast_icon)
        self.status = label("")
        self.status.set_max_width_chars(45)
        self.status.set_wrap(True)
        self.status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body.append(self.status)
        body.append(action_button("", self._dismiss, "close-toast", icon="window-close", tooltip="关闭提示"))
        self.toast.set_child(body)
        self.overlay.add_overlay(self.toast)

    def _bind_keys(self):
        bindings = {
            "search": (self._focus_search, ["<Control>f"]),
            "refresh": (self._refresh_current, ["F5", "<Control>r"]),
            "desktop-folder": (self.open_desktop, ["<Control>d"]),
            "grid": (lambda: self.set_grid(not self.grid_mode), ["<Control>g"]),
            "all": (lambda: self.select_view("all"), ["<Control>1"]),
            "favorites": (lambda: self.select_view("starred"), ["<Control>2"]),
            "desktop": (lambda: self.select_view("desktop"), ["<Control>3"]),
            "web": (lambda: self.select_view("web"), ["<Control>4"]),
            "updates": (lambda: self.select_view("updates"), ["<Control>5"]),
            "deb": (lambda: self.select_view("deb"), ["<Control>6"]),
            "cli": (lambda: self.select_view("cli"), ["<Control>7"]),
            "storage": (lambda: self.select_view("storage"), ["<Control>8"]),
            "open-deb": (self.debs.choose, ["<Control>o"]),
            "select-visible": (self._select_visible, ["<Control><Shift>a"]),
            "shortcuts": (self._show_shortcuts, ["<Control>question", "F1"]),
            "escape": (self._escape, ["Escape"]),
            "close": (self.close, ["<Control>w"]),
        }
        for name, (callback, keys) in bindings.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_, fn=callback: fn())
            self.add_action(action)
            self.get_application().set_accels_for_action("win." + name, keys)

    def _on_width(self, *_):
        width = self.get_default_size()[0]
        narrow = 0 < width < 900
        if getattr(self, "_narrow", False) != narrow:
            self._narrow = narrow
            self.sidebar_hidden = narrow
        self._update_layout()

    def _toggle_sidebar(self):
        self.sidebar_hidden = not self.sidebar_hidden
        self._update_layout()

    def _update_layout(self):
        if self.sidebar.get_visible() == self.sidebar_hidden:
            self.sidebar.set_visible(not self.sidebar_hidden)
            self.panel_toggle.set_child(symbol("sidebar-show" if self.sidebar_hidden else "sidebar-hide"))
            accessible(self.panel_toggle, "展开侧栏" if self.sidebar_hidden else "收起侧栏")
        width = self.get_default_size()[0]
        compact = width < (760 if self.sidebar_hidden else 960)
        show_uninstall = bool(self.shown) and (
            all(e.web_app for e in self.shown) or all(e.source == "appimage" for e in self.shown)
        )
        show_source = not compact and not show_uninstall
        commands_only = self.view == "cli" or (bool(self.shown) and all(e.cli for e in self.shown))
        self.select_all.set_visible(not commands_only)
        self.source_header.set_text("更新方式" if commands_only else "安装来源")
        self.desktop_header.set_text("命令" if commands_only else
                                     "快捷操作" if any(e.cli for e in self.shown) else "桌面快捷方式")
        if commands_only:
            self.column_name.set_text("工具名称")
        self.source_header.set_visible(show_source and not self.grid_mode)
        self.operation_header.set_size_request(202 if show_uninstall else -1, -1)
        self._row_layout = (show_source, commands_only, show_uninstall)
        for row in self.rows.values():
            self._apply_row_layout(row)

    def _apply_row_layout(self, row: AppRow):
        show_source, commands_only, show_uninstall = self._row_layout
        row.source.set_visible(show_source)
        if tool := row.entry.cli:
            row.identity.set_margin_start(0 if commands_only else 33)
            method = "npm" if tool.target else "自带更新器" if tool.update_command else "仅查看"
            row.source.set_text(method if commands_only else row.entry.source_label)
            row.source.set_tooltip_text(tool.note)
        if row.uninstall_button:
            row.open_button.set_visible(show_uninstall or not row.broken_web)
            row.uninstall_button.set_visible(show_uninstall or row.broken_web)

    def _focus_search(self):
        self.search.grab_focus()
        self.search.select_region(0, -1)

    def _start_typing(self, entry):
        entry.grab_focus()
        entry.set_position(-1)

    def _escape(self):
        if self.menus.close():
            return
        if self.search.get_text():
            self.search.set_text("")
        elif self.view == "updates" and self.updates.selected:
            self.updates.clear_selection()
        elif self.view == "storage" and self.storage.selected_ids:
            self.storage.clear_selection()
        elif self.view not in ("updates", "deb", "storage") and self.selected_ids:
            self.clear_selection()
        else:
            self._dismiss()

    def _on_search(self, *_):
        self.updates.focus_target = None
        self.keycap.set_visible(not self.search.get_text())
        self._filter(reset_scroll=True)

    def _search_enter(self, *_):
        term = self.search.get_text().strip().casefold()
        if self.view == "deb" and term:
            self.debs.preview_match()
            return
        if not term or not self.shown:
            return
        exact = [e for e in self.shown if _exact_match(e, term)]
        if len(self.shown) == 1 or len(exact) == 1:
            self.launch(exact[0] if exact else self.shown[0])
        else:
            self._toast("有多个匹配项，请点击想打开的应用")

    def _reset_view(self):
        keep_search = self.view != "all" and any(e.matches(self.search.get_text()) for e in self.apps)
        self.select_view("all")
        if not keep_search:
            self.search.set_text("")

    def copy_cli_command(self, entry):
        if not entry.cli:
            return
        term = self.search.get_text().strip().casefold()
        command = next((n for n in entry.cli.aliases if n.casefold() == term), entry.cli.command)
        if any(e.cli and e != entry and command in e.cli.aliases for e in self.apps):
            command = shlex.quote(str(entry.cli.entrypoint))
        self.get_clipboard().set(command)
        self._toast(f"已复制命令 {command}")

    def _refresh_current(self):
        if self.view == "updates":
            self.updates.check(force=True)
        elif self.view == "deb":
            self.debs.scan()
        elif self.view == "storage":
            self.storage.scan()
        else:
            self.refresh()

    def _show_updates_for(self, entry):
        self.search.set_text(target_for(entry).package)
        self.updates.focus_target = target_for(entry)
        self.select_view("updates")

    def select_view(self, view):
        switching_panel = (self.view in ("deb", "storage")) != (view in ("deb", "storage")) or (
            self.view in ("deb", "storage") and self.view != view
        )
        leaving_target = self.view == "updates" and view != "updates" and self.updates.focus_target
        self.view = view
        if switching_panel or leaving_target:
            self.search.set_text("")
        self.nav_buttons[view].set_active(True)
        self._filter(reset_scroll=True)
        if view == "updates":
            self.updates.open()
        elif view == "deb":
            self.debs.scan()
        elif view == "storage":
            self.storage.open()

    def _set_sort(self, index):
        self.sort_index = index
        self._save_layout()
        self.sort_label.set_text(SORTS[index])
        self.order.get_child().get_first_child().set_from_icon_name(
            ("view-sort-ascending-symbolic", "view-sort-descending-symbolic", "clock-symbolic")[index]
        )
        self._filter(reset_scroll=True)

    def set_grid(self, enabled):
        if enabled == self.grid_mode or self.view in ("updates", "deb", "storage"):
            return
        self.grid_mode = enabled
        self._save_layout()
        (self.grid_button if enabled else self.list_button).set_active(True)
        self._filter(reset_scroll=True)

    def _save_layout(self):
        try:
            save_view(self.grid_mode, self.sort_index)
        except OSError:
            self._toast("本次已切换，无法保存视图偏好", error=True)

    def _clear_container(self, container, table):
        while (child := container.get_first_child()) is not None:
            container.remove(child)
        table.clear()

    def _cancel_render(self):
        if self._render_idle:
            GLib.source_remove(self._render_idle)
            self._render_idle = 0
        self._render_queue.clear()

    def _sync_widget_common(self, widget, state: AppState):
        key = state.entry.desktop_id
        show_desktop_status(
            widget.shortcut_button, state.entry, state.version, state.error,
            state.missing, state.stale,
        )
        show_favorite(widget.star, state.entry, key in self.favorites)
        prev = self.updating
        self.updating = True
        try:
            widget.check.set_active(key in self.selected_ids)
        finally:
            self.updating = prev
        widget.set_visible(key in self.ranks)
        widget.set_sensitive(not self._removal_pending(key))

    def _ensure_row(self, state: AppState) -> AppRow:
        key = state.entry.desktop_id
        if existing := self.rows.get(key):
            return existing
        row = AppRow(self, state)
        self._sync_widget_common(row, state)
        self._apply_row_layout(row)
        self.rows[key] = row
        self.list_box.append(row)
        return row

    def _ensure_tile(self, state: AppState) -> AppTile:
        key = state.entry.desktop_id
        if existing := self.tiles.get(key):
            return existing
        tile = AppTile(self, state)
        self._sync_widget_common(tile, state)
        self.tiles[key] = tile
        self.grid.insert(tile, -1)
        return tile

    def _render_active(self):
        self._cancel_render()
        if self._progressive:
            if self.grid_mode and self.rows:
                self._clear_container(self.list_box, self.rows)
            elif not self.grid_mode and self.tiles:
                self._clear_container(self.grid, self.tiles)
        table = self.tiles if self.grid_mode else self.rows
        container = self.grid if self.grid_mode else self.list_box
        builder = self._ensure_tile if self.grid_mode else self._ensure_row
        if self._progressive and len(table) > len(self.shown) + 40:
            stale = [key for key in table if key not in self.ranks]
            for key in stale:
                container.remove(table.pop(key))
        missing = [self.states[e.desktop_id] for e in self.shown if table.get(e.desktop_id) is None]
        if not missing:
            return
        if not self._progressive:
            for state in missing:
                builder(state)
            return
        # 优先同步渲染首屏及缓冲区，剩余条目分批空闲挂载，消除主线程卡顿。
        initial = 24
        for state in missing[:initial]:
            builder(state)
        if len(missing) > initial:
            self._render_queue = missing[initial:]
            self._render_grid = self.grid_mode
            self._render_idle = GLib.idle_add(self._render_batch)

    def _render_batch(self):
        if self.disposed or not self._render_queue or self._render_grid != self.grid_mode:
            self._render_idle = 0
            self._render_queue.clear()
            return GLib.SOURCE_REMOVE
        builder = self._ensure_tile if self.grid_mode else self._ensure_row
        container = self.grid if self.grid_mode else self.list_box
        batch = self._render_queue[:16]
        del self._render_queue[:16]
        for state in batch:
            key = state.entry.desktop_id
            if key in self.ranks and self.states.get(key) is state:
                builder(state)
        container.invalidate_sort()
        if not self._render_queue:
            self._render_idle = 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _compare(self, left, right, *_):
        return self.ranks.get(left.entry.desktop_id, 0) - self.ranks.get(right.entry.desktop_id, 0)

    def _watch_files(self, watch_catalog):
        try:
            desktop = Gio.File.new_for_path(str(desktop_directory()))
            self.desktop_monitor = desktop.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES)
            self.desktop_monitor.connect("changed", self._desktop_changed)
        except GLib.Error:
            pass
        if watch_catalog:
            sources = [(path, ".desktop") for path in APPLICATION_DIRS]
            sources.extend((path, ".appimage") for path in appimage_dirs())
            # 纯命令行包没有菜单变化。监视父目录也能捕获 dpkg 原子替换状态文件。
            sources.extend((path.parent, path.name) for path in apt_record_paths())
            for directory, suffix in sources:
                if not directory.is_dir():
                    continue
                try:
                    file = Gio.File.new_for_path(str(directory))
                    monitor = file.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES)
                    monitor.connect("changed", self._catalog_changed, suffix)
                    self.catalog_monitors.append(monitor)
                except GLib.Error:
                    continue

    def _desktop_changed(self, _monitor, file, other, _event):
        if not any(f and (f.get_basename() or "").casefold().endswith(".desktop") for f in (file, other)):
            return
        if not self._desktop_watch:
            self._desktop_watch = GLib.timeout_add(85, self._desktop_tick)

    def _desktop_tick(self):
        self._desktop_watch = 0
        self._read_desktop()
        self._filter()
        return GLib.SOURCE_REMOVE

    def _catalog_changed(self, _monitor, file, other, _event, suffix):
        if not any(f and (f.get_basename() or "").casefold().endswith(suffix) for f in (file, other)):
            return
        if self._refresh_watch:
            GLib.source_remove(self._refresh_watch)
        self._refresh_watch = GLib.timeout_add(380, self._rescan_tick)

    def _rescan_tick(self):
        self._refresh_watch = 0
        self.refresh()
        return GLib.SOURCE_REMOVE

    def _on_close(self, *_):
        if self.disposed:
            return False
        if self.debs.installing:
            self._toast("正在安装软件，请完成后再关闭管家")
            return True
        if self.updates.applying:
            self._toast("更新正在进行，请完成后再关闭管家")
            return True
        if self.storage.busy:
            self._toast("正在清理存储空间，请完成后再关闭管家")
            return True
        if self._web_uninstalling:
            self._toast("正在核对网页应用的卸载结果，请稍后再关闭")
            return True
        if self._appimage_job is not None:
            self._toast("正在将 AppImage 移到回收站，请稍后再关闭")
            return True
        if self._local_job is not None:
            self._toast("正在将本地文件移到回收站，请稍后再关闭")
            return True
        if self._package_job is not None:
            self._toast("正在卸载或核对软件包，请稍后再关闭")
            return True
        if self._cli_job is not None:
            self._toast("正在处理命令行工具，请完成后再关闭")
            return True
        if self._web_watch:
            self._cancel_web_wait(silent=True)
        self.menus.close()
        self.disposed = True
        if self._appimage_chooser:
            self._appimage_chooser.destroy()
        self.debs.dispose()
        self.updates.dispose()
        self.storage.dispose()
        if self.desktop_monitor:
            self.desktop_monitor.cancel()
        for monitor in self.catalog_monitors:
            monitor.cancel()
        for source in (self._desktop_watch, self._refresh_watch, self._toast_watch,
                       self._render_idle, self._deb_watch_idle, self._self_update_timer):
            if source:
                GLib.source_remove(source)
        self._render_idle = self._deb_watch_idle = self._self_update_timer = 0
        self._render_queue.clear()
        self.theme.disconnect(self._theme_signal)
        self.theme.disconnect(self._dark_signal)
        Gtk.StyleContext.remove_provider_for_display(self.get_display(), self.css)
        return False

    def _background(self, job, completed, *, keep_alive=False):
        app = self.get_application()
        if keep_alive:
            app.hold()

        def deliver(result, error):
            try:
                if not self.disposed:
                    completed(result, error)
            finally:
                if keep_alive:
                    app.release()
            return GLib.SOURCE_REMOVE

        def run():
            try:
                result = job()
            except Exception as exc:
                GLib.idle_add(deliver, None, exc)
            else:
                GLib.idle_add(deliver, result, None)

        threading.Thread(target=run, daemon=True).start()

    def refresh(self, *, background=True):
        if self._refresh_watch:
            GLib.source_remove(self._refresh_watch)
            self._refresh_watch = 0
        if self.scanning:
            self.rescan = True
            return
        self.scanning = True
        self.refresh_button.set_sensitive(False)
        self.refresh_button.set_child(Gtk.Spinner(spinning=True))
        if not self.apps and self.view not in ("deb", "storage"):
            self.pages.set_visible_child_name("loading")
        def scan():
            apps = discover_apps()
            states = {entry.desktop_id: _build_state(entry) for entry in apps}
            return apps, states

        if background:
            self._background(scan, self._finish_refresh)
        else:
            self._finish_refresh(scan(), None)

    def _finish_refresh(self, result, error):
        self.menus.close()
        self.scanning = False
        self.refresh_button.set_sensitive(True)
        self.refresh_button.set_child(symbol("view-refresh", 17))
        if error:
            self.debs.catalog_failed()
            self._filter()
            self._toast(f"扫描失败，{error}", error=True)
        else:
            apps, states = result
            self._cancel_render()
            self.apps = apps
            self.category_choices = load_categories()
            for entry in apps:
                entry.category_override = None if entry.cli else self.category_choices.get(entry.desktop_id)
            self.updates.catalog_changed(apps)
            self.debs.catalog_changed(apps)
            self.selected_ids.intersection_update(e.desktop_id for e in apps if not e.cli)
            self._clear_container(self.list_box, self.rows)
            self._clear_container(self.grid, self.tiles)
            self.states.clear()
            self.states.update(states)
            self._read_desktop()
            if self.view in SOURCES and self.view != "web" and not any(e.source == self.view for e in apps):
                self.view = "all"
                self.nav_buttons["all"].set_active(True)
            self._filter()
        if self.rescan:
            self.rescan = False
            self.refresh()

    def _read_desktop(self):
        try:
            index = DesktopIndex(desktop_directory())
        except OSError as exc:
            self._toast(f"无法读取桌面目录，{exc}", error=True)
            return
        for key, state in self.states.items():
            state.sync_shortcut(index)
            if row := self.rows.get(key):
                row.sync_shortcut()
            if tile := self.tiles.get(key):
                show_desktop_status(tile.shortcut_button, state.entry, state.version,
                                    state.error, state.missing, state.stale)

    def _matches_view(self, entry):
        state = self.states[entry.desktop_id]
        if self.view == "all":
            return True
        if self.view in ("personal", "system", "cli"):
            return entry.category == self.view
        if self.view == "starred":
            return entry.desktop_id in self.favorites
        if self.view == "desktop":
            return state.version is not None
        if self.view == "missing":
            return not entry.cli and state.version is None and not state.error
        return entry.source == self.view

    def _counts(self):
        counts = Counter(entry.source for entry in self.apps)
        counts.update(entry.category for entry in self.apps if entry.category != "cli")
        counts["all"] = len(self.apps)
        counts["starred"] = len(self.favorites.intersection(self.states))
        counts["desktop"] = sum(state.version is not None for state in self.states.values())
        counts["missing"] = sum(not state.entry.cli and state.version is None and not state.error
                                for state in self.states.values())
        for key, count in self.nav_counts.items():
            if key == "deb":
                self.debs.update_badge()
                continue
            if key == "updates":
                self.updates.update_badge()
                continue
            if key == "storage":
                self.storage.update_badge()
                continue
            count.set_text(str(counts[key]))
            self.nav_buttons[key].set_visible(key in SECTIONS or key == "web" or counts[key] > 0)

    def _filter(self, *, reset_scroll=False):
        if self.scanning and not self.apps and self.view not in ("deb", "storage"):
            return
        self.menus.close()
        self._counts()
        text = self.search.get_text().strip()
        panel = {"updates": self.updates, "deb": self.debs, "storage": self.storage}.get(self.view)
        self.order.set_visible(panel is None)
        self.view_switch.set_visible(panel is None)
        self.updates.tools.set_visible(self.view == "updates")
        self.debs.tools.set_visible(self.view == "deb")
        self.storage.tools.set_visible(self.view == "storage")
        hint = {
            "deb": "搜索安装包文件名",
            "cli": "搜索命令、别名或包名",
            "storage": "搜索清理项、目录名、大文件或应用",
        }.get(self.view, "搜索应用、包名或来源")
        if self.search.props.placeholder_text != hint:
            self.search.props.placeholder_text = hint
            self.search.update_property([Gtk.AccessibleProperty.LABEL], [hint])
        refresh = {"updates": "重新检查应用更新", "deb": "刷新安装包列表", "storage": "重新扫描存储空间"}
        accessible(self.refresh_button, refresh.get(self.view, "刷新应用列表") + "  F5")
        if panel is not None:
            self._cancel_render()
            self.shown, self.ranks = [], {}
            self.heading.set_text(SECTIONS[self.view][0])
            self.column_bar.set_visible(False)
            self.batch.set_reveal_child(False)
            self.toast.set_margin_bottom(22)
            self.pages.set_visible_child_name(self.view)
            panel.filter(text, reset_scroll)
            return
        self.count.set_visible(True)
        term = text.casefold()
        shown = [entry for entry in self.apps if self._matches_view(entry) and entry.matches(text)]
        if term and self.view == "personal":
            # 首页也能直接搜到完整的命令或别名，浏览和模糊搜索仍限于图形应用。
            shown.extend(e for e in self.apps if e.cli and _exact_match(e, term))
        if self.sort_index == 2:
            shown.sort(key=lambda e: -self.states[e.desktop_id].modified)
        else:
            shown.sort(key=lambda e: (e.name.casefold(), e.desktop_id), reverse=self.sort_index == 1)
        if text:
            # 名称、命令或别名精确匹配优先，和回车时的选择保持一致。
            shown.sort(key=lambda e: (not _exact_match(e, term), not e.name.casefold().startswith(term)))
        self.shown = shown
        self.ranks = {entry.desktop_id: position for position, entry in enumerate(shown)}
        current = SECTIONS.get(self.view) or SOURCES[self.view]
        self.heading.set_text(current[0] if not text else "搜索结果")
        self.count.set_text(str(len(shown)))
        self.column_bar.set_visible(bool(shown))
        self.column_name.set_text("全选当前结果" if self.grid_mode else "应用名称")
        self.desktop_header.set_visible(not self.grid_mode)
        self.operation_header.set_visible(not self.grid_mode)
        self._update_layout()
        self._render_active()
        for table in (self.rows, self.tiles):
            for key, widget in table.items():
                widget.set_visible(key in self.ranks)
                widget.set_sensitive(not self._removal_pending(key))
        if self.rows:
            self.list_box.invalidate_sort()
        if self.tiles:
            self.grid.invalidate_sort()
        if not shown:
            self._show_empty(text, current[0])
        else:
            self.pages.set_visible_child_name("grid" if self.grid_mode else "list")
        if reset_scroll:
            for scroller in (self.scroller, self.grid_scroller):
                scroller.get_vadjustment().set_value(0)
        self._sync_selection()

    def _show_empty(self, text, section):
        self.reset.set_label("查看全部应用")
        steam = (text.casefold() in {"steam", "steam-launcher", "steam-installer"}
                 and self._has_steam_files())
        self.steam_files.set_visible(steam)
        if steam:
            icon, title = "folder", "找到了 Steam 本地文件"
            detail = "列表中没有 Steam 启动器。可以检查本地客户端、配置和快捷方式。"
        elif text:
            icon, title = "edit-find", "没有找到匹配的应用"
            elsewhere = sum(e.matches(text) for e in self.apps) if self.view != "all" else 0
            if elsewhere:
                detail = f"“{section}”中没有结果，其他分类有 {elsewhere} 个匹配的应用。"
                self.reset.set_label(f"在全部应用中搜索（{elsewhere}）")
            else:
                detail = "试试其他名称、来源或包名。"
        elif self.view == "starred":
            icon, title = "non-starred", "还没有收藏"
            detail = "点击应用旁的星标，把常用应用放在这里。"
        elif self.view == "desktop":
            icon, title = "user-desktop", "桌面上还没有应用快捷方式"
            detail = "在全部应用中点击“放到桌面”，也可以勾选多个应用一起添加。"
        elif self.view == "missing":
            icon, title = "object-select", "没有待添加的应用"
            detail = "已匹配的快捷方式可以在“已在桌面”中查看。"
        elif self.view == "web":
            icon, title = "web-browser", "暂无网页应用"
            detail = "从 Chrome 或 Edge 安装到应用菜单的网页应用会显示在这里。"
        elif self.view == "cli":
            icon, title = "utilities-terminal", "暂未找到命令行工具"
            detail = "会扫描用户命令目录、npm 全局包和手动安装的 APT 工具。安装后按 F5 刷新。"
        elif self.view == "personal":
            icon, title = "user-home", "暂无后装的图形应用"
            detail = "命令行工具和系统自带的应用可以在左侧分类中查看。"
        elif self.view == "system":
            icon, title = "computer", "未识别到系统自带的应用"
            detail = "无法核实的应用会保留在“自己安装”中，可点应用右侧的“…”调整分类。"
        else:
            icon, title, detail = "view-grid", "没有发现应用", "请检查应用菜单，或点击刷新重新扫描。"
        self.empty_icon.set_from_icon_name(icon + "-symbolic")
        self.empty_title.set_text(title)
        self.empty_detail.set_text(detail)
        self.reset.set_visible(bool(text or self.view != "all"))
        self.pages.set_visible_child_name("empty")

    def _sync_selection(self):
        self.updating = True
        try:
            for table in (self.rows, self.tiles):
                for key, item in table.items():
                    item.check.set_active(key in self.selected_ids)
            available = self._selectable()
            selected_here = len(self.selected_ids.intersection(available))
            self.select_all.set_sensitive(bool(available))
            self.select_all.set_inconsistent(0 < selected_here < len(available))
            self.select_all.set_active(bool(available) and selected_here == len(available))
        finally:
            self.updating = False
        total = len(self.selected_ids)
        hidden = len(self.selected_ids.difference(self.ranks))
        title = f"已选 {total} 项"
        if hidden:
            title += f" · {hidden} 项未显示"
        self.selection_text.set_text(title)
        self.selection_text.set_tooltip_text(title)
        add = len(self._targets(remove=False))
        remove = len(self._targets(remove=True))
        self.bulk_add.set_label(f"放到桌面 ({add})")
        self.bulk_remove.set_label(f"移出桌面 ({remove})")
        self.bulk_add.set_sensitive(add > 0)
        self.bulk_remove.set_sensitive(remove > 0)
        reveal = total > 0 and self.view not in ("updates", "deb", "cli", "storage")
        self.batch.set_reveal_child(reveal)
        self.toast.set_margin_bottom(83 if reveal else 22)

    def toggle_selection(self, entry, selected):
        if self.updating or entry.cli or self._removal_pending(entry.desktop_id):
            return
        if selected:
            self.selected_ids.add(entry.desktop_id)
        else:
            self.selected_ids.discard(entry.desktop_id)
        self._sync_selection()

    def _select_visible(self):
        if self.view == "updates":
            self.updates.toggle_all()
        elif self.view == "storage":
            self.storage.select_all_safe()
        elif self.view != "deb" and self.select_all.get_sensitive():
            self.select_all.set_active(not self.select_all.get_active())

    def _selectable(self):
        return {key for key in self.ranks if not self.states[key].entry.cli and not self._removal_pending(key)}

    def _on_select_all(self, button):
        if self.updating:
            return
        available = self._selectable()
        if button.get_active():
            self.selected_ids.update(available)
        else:
            self.selected_ids.difference_update(available)
        self._sync_selection()

    def clear_selection(self):
        self.selected_ids.clear()
        self._sync_selection()

    def toggle_favorite(self, entry):
        new = self.favorites ^ {entry.desktop_id}
        try:
            save_favorites(new)
        except OSError as error:
            self._toast(f"收藏保存失败，{error}", error=True)
            return
        self.favorites = new
        saved = entry.desktop_id in new
        for items in (self.rows, self.tiles):
            if item := items.get(entry.desktop_id):
                show_favorite(item.star, entry, saved)
        self._filter()
        self._toast(("已收藏" if saved else "已取消收藏") + f"“{entry.name}”")

    def _targets(self, *, remove):
        return [
            (entry, state.version)
            for entry in self.apps if not entry.cli and entry.desktop_id in self.selected_ids
            if not self._removal_pending(entry.desktop_id)
            if not (state := self.states[entry.desktop_id]).error
            and (state.version is not None) == remove
            and (remove or not state.broken_web)
        ]

    def toggle_shortcut(self, entry):
        if entry.cli or self._removal_pending(entry.desktop_id):
            return
        state = self.states[entry.desktop_id]
        if state.error:
            self._toast(state.error, error=True)
        elif state.broken_web and not state.version:
            self._confirm_web_cleanup(entry)
        else:
            self._prepare_shortcuts([(entry, state.version)])

    def bulk_shortcut(self):
        self._bulk(remove=False)

    def bulk_remove_shortcuts(self):
        self._bulk(remove=True)

    def _bulk(self, *, remove):
        targets = self._targets(remove=remove)
        if not targets:
            self._toast("没有可移出的快捷方式" if remove else "已跳过已有文件，没有需要添加的快捷方式")
            return
        self._prepare_shortcuts(targets, batch=True)

    def _confirm(self, title, message, confirm, callback, *, detail="", destructive=False, on_cancel=None,
                 extra=None):
        dialog = ConfirmDialog(self, title, message, confirm, detail=detail, destructive=destructive)
        if extra is not None:
            dialog.get_content_area().append(extra)

        def respond(widget, response):
            widget.destroy()
            if response == Gtk.ResponseType.OK:
                callback()
            elif on_cancel:
                on_cancel()

        dialog.connect("response", respond)
        dialog.present()

    def _prepare_shortcuts(self, targets, *, batch=False):
        remove = targets[0][1] is not None
        count = len(targets)
        hidden = sum(entry.desktop_id not in self.ranks for entry, _ in targets)
        approvals = {}
        if not remove:
            try:
                for entry, _ in targets:
                    if version := appimage_approval(entry):
                        approvals[entry.desktop_id] = version
            except OSError as error:
                self._toast(f"暂时无法添加，{error}", error=True)
                return
            if not approvals and not hidden and not (batch and len(self.selected_ids) > 1):
                self._change_shortcuts(targets, approvals)
                return
        names = "\n".join(
            entry.name + ("  ·  未显示" if entry.desktop_id not in self.ranks else "")
            for entry, _ in targets
        )
        if remove:
            title, confirm = "移除桌面快捷方式", "移除快捷方式"
            subject = f"“{targets[0][0].name}”的" if count == 1 else f"这 {count} 个"
            message = f"将{subject}桌面快捷方式移到回收站？\n应用会保留，随时可以重新放到桌面。"
            detail = str(targets[0][1].path) if count == 1 and not hidden else names
        else:
            title, confirm = "添加桌面快捷方式", "放到桌面"
            message = f"将这 {count} 个应用放到桌面？已有的快捷方式会保留。"
            detail = names
            if approvals:
                message += "\n包含独立的 AppImage 文件。必要时会授予执行权限，请确认你信任这些文件。"
                detail += "\n\n" + "\n".join(str(v.path) for v in approvals.values())
        if hidden:
            message += f"\n其中 {hidden} 项不在当前筛选结果中。"
        self._confirm(title, message, confirm, lambda: self._change_shortcuts(targets, approvals), detail=detail)

    def _change_shortcuts(self, targets, approvals):
        directory = desktop_directory()
        remove = targets[0][1] is not None

        def work():
            changed, skipped, errors, untrusted = [], [], [], 0
            for entry, version in targets:
                try:
                    if version is not None:
                        trash_shortcut(entry, directory, version)
                    else:
                        if not create_shortcut(entry, directory, approvals.get(entry.desktop_id)):
                            untrusted += 1
                    changed.append(entry.desktop_id)
                except FileExistsError as exc:
                    if remove:
                        errors.append(f"{entry.name}：{exc}")
                    else:
                        skipped.append(entry.desktop_id)
                except ERRORS as exc:
                    errors.append(f"{entry.name}：{exc}")
            return changed, skipped, errors, untrusted

        def complete(result, error):
            self.overlay.set_sensitive(True)
            if error:
                self._toast(f"快捷方式操作失败，{error}", error=True)
                return
            changed, skipped, errors, untrusted = result
            self.selected_ids.difference_update(changed, skipped)
            self._read_desktop()
            self._filter()
            if len(targets) == 1:
                name = targets[0][0].name
                if errors:
                    message = ("移除失败，" if remove else "创建失败，") + errors[0]
                elif skipped:
                    message = "已跳过桌面上的同名文件，原文件已保留"
                elif remove:
                    message = f"已将“{name}”的快捷方式移到回收站，应用仍保留"
                else:
                    message = f"已将“{name}”放到桌面"
            else:
                message = f"已{'移除' if remove else '添加'} {len(changed)} 个桌面快捷方式"
                if skipped:
                    message += f"，跳过 {len(skipped)} 个同名文件"
                if errors:
                    message += f"，{len(errors)} 项失败"
                    self._show_info("以下快捷方式未更改", "\n".join(errors))
            if untrusted:
                message += "。如无法启动，请右键图标选择“允许启动”"
            self._toast(message, error=bool(errors or untrusted))

        if len(targets) > 1:
            self.overlay.set_sensitive(False)
            self._background(work, complete, keep_alive=True)
        else:
            complete(work(), None)

    def _toast(self, message, *, error=False, until_active=False):
        self._dismiss()
        self.status.set_text(message)
        self.toast_icon.set_from_icon_name("dialog-warning-symbolic" if error else "object-select-symbolic")
        self.toast.set_reveal_child(True)
        if until_active and not self.is_active():
            self._toast_pending = True
        else:
            self._toast_watch = GLib.timeout_add(7500 if error else 3200, self._toast_done)

    def _on_active(self, *_):
        if not self.disposed and self._toast_pending and self.is_active():
            self._toast_pending = False
            self._toast_watch = GLib.timeout_add(5000, self._toast_done)

    def _toast_done(self):
        self._toast_pending = False
        self._toast_watch = 0
        self.toast.set_reveal_child(False)
        return GLib.SOURCE_REMOVE

    def _dismiss(self):
        if self._toast_watch:
            GLib.source_remove(self._toast_watch)
        self._toast_done()

    def _with_approval(self, entry, action, callback):
        try:
            expected = appimage_approval(entry)
        except OSError as error:
            self._toast(f"无法访问 AppImage，{error}", error=True)
            return
        if not expected:
            callback(entry, None)
            return
        self._confirm(
            f"{action}“{entry.name}”？",
            "这是独立的 AppImage 文件，必要时会授予执行权限。请确认你信任此文件。",
            action, lambda: callback(entry, expected), detail=str(expected.path),
        )

    def launch(self, entry):
        if self._removal_pending(entry.desktop_id):
            self._toast("此应用正在等待或执行卸载")
            return
        if entry.cli:
            self.copy_cli_command(entry)
            return
        if self._web_uninstalling:
            browser = self._web_job[0].web_app
            if ((entry.web_app and entry.web_app.browser == browser.browser)
                    or entry.desktop_id in {
                        "chrome": {"google-chrome.desktop", "google-chrome-stable.desktop"},
                        "msedge": {"microsoft-edge.desktop", "microsoft-edge-stable.desktop"},
                        "chromium": {"chromium.desktop", "chromium-browser.desktop"},
                    }.get(browser.browser, ())):
                self._toast(f"{browser.browser_name} 正在后台卸载网页应用，完成后即可打开")
                return
        if entry.web_app and (missing_program(entry) or web_resources_missing(entry.web_app)):
            self.uninstall(entry)
            return
        self._with_approval(entry, "运行", self._launch)

    def _launch(self, entry, expected):
        try:
            open_application(entry, expected)
            self._toast(f"已打开“{entry.name}”")
        except ERRORS as error:
            self._toast(f"无法打开“{entry.name}”，{error}", error=True)

    def open_desktop(self):
        self._open_folder(desktop_directory())

    def _open_folder(self, directory):
        try:
            if not directory.is_dir():
                raise FileNotFoundError(f"找不到文件夹 {directory}")
            Gio.AppInfo.launch_default_for_uri(directory.as_uri(), None)
        except ERRORS as error:
            self._toast(str(error), error=True)

    def integrate(self, entry):
        self._with_approval(entry, "加入应用菜单", self._integrate)

    def _integrate(self, entry, expected):
        try:
            integrate_appimage(entry, expected)
        except ERRORS as exc:
            self._toast(f"无法加入应用菜单，{exc}", error=True)
            return
        self._toast(f"已将“{entry.name}”加入应用菜单")
        self.refresh()

    def _sort_menu(self):
        icons = ("view-sort-ascending", "view-sort-descending", "clock")
        return [
            (text, icons[n], lambda n=n: self._set_sort(n)) for n, text in enumerate(SORTS)
        ]

    def _main_menu(self):
        items = [
            ("刷新应用列表", "view-refresh", self.refresh),
            ("应用更新", "software-update-available", lambda: self.select_view("updates")),
            ("存储空间管理", "drive-harddisk", lambda: self.select_view("storage")),
            ("安装 DEB 文件…", "folder-download", self.debs.choose),
        ]
        if self._has_steam_files():
            items.append(("检查 Steam 本地文件…", "folder", self._inspect_steam))
        return items + [
            ("打开桌面文件夹", "folder-open", self.open_desktop),
            ("键盘快捷键", "preferences-desktop-keyboard", self._show_shortcuts),
            None,
            ("检查应用管家更新", "software-update-available", lambda: self.check_self_update(manual=True)),
            ("关于应用管家", "help-about", self._about),
        ]

    def row_menu(self, entry):
        path = entry.desktop_path or entry.appimage_path or (entry.cli and entry.cli.path)
        items = [("应用详情", "dialog-information", lambda: self._details(entry))]
        if target_for(entry):
            items.append(("查看更新", "software-update-available", lambda: self._show_updates_for(entry)))
        if entry.cli and entry.cli.update_command:
            items.append(("运行自带更新器…", "software-update-available",
                          lambda: self.update_cli(entry)))
        if path:
            items.append(("打开启动器目录" if entry.desktop_path else "打开文件所在目录",
                          "folder-open", lambda: self._open_folder(path.parent)))
            if entry.cli:
                items.append(("复制命令路径", "edit-copy", lambda: self._copy_path(entry.cli.entrypoint)))
            else:
                items.append(("复制启动器路径" if entry.desktop_path else "复制文件路径",
                              "edit-copy", lambda: self._copy_path(path)))
        if entry.cli:
            items.insert(1, ("复制命令", "edit-copy", lambda: self.copy_cli_command(entry)))
        if entry.appimage_path and not entry.desktop_path:
            items.append(("加入应用菜单", "list-add", lambda: self.integrate(entry)))
        if not entry.cli:
            destination = "personal" if entry.category == "system" else "system"
            if not entry.category_override or entry.category_override == entry.automatic_category:
                name, icon = SECTIONS[destination]
                items.append((f"归到“{name}”", icon, lambda: self._set_category(entry, destination)))
            if entry.category_override:
                name = SECTIONS[entry.automatic_category][0]
                items.append((f"恢复自动分类（{name}）", "edit-undo", lambda: self._set_category(entry, None)))
        items.append(None)
        if entry.web_app:
            items.append(("卸载网页应用…", "user-trash", lambda: self.uninstall(entry)))
        elif entry.cli and (entry.cli.removal_files or entry.cli.uninstall_command):
            text = "卸载 npm 包…" if entry.cli.npm else "卸载命令行工具…"
            items.append((text, "user-trash", lambda: self.uninstall(entry)))
        elif (entry.appimage_path or appimage_selection_target(entry) or local_app_candidate(entry)
              or uninstall_command(entry)):
            items.append(("卸载应用…", "user-trash", lambda: self.uninstall(entry)))
        else:
            items.append(("如何卸载", "help-browser", lambda: self._uninstall_help(entry)))
        return items

    def _set_category(self, entry, category):
        state = self.states.get(entry.desktop_id)
        if entry.cli or not state or state.entry is not entry:
            return
        choices = self.category_choices.copy()
        if category is None:
            choices.pop(entry.desktop_id, None)
        else:
            choices[entry.desktop_id] = category
        try:
            save_categories(choices)
        except OSError as exc:
            self._toast(f"无法保存分类，{exc}", error=True)
            return
        self.category_choices = choices
        entry.category_override = category
        self._filter()
        self._toast(f"已将“{entry.name}”归到“{SECTIONS[entry.category][0]}”")

    def _copy_path(self, path):
        self.get_clipboard().set(str(path))
        self._toast("已复制路径")

    def update_cli(self, entry):
        tool = entry.cli
        if not tool or not tool.update_command:
            self._toast("这个命令行工具没有可确认的更新器")
            return
        if self._busy:
            self._toast("已有软件管理任务，请先完成或取消等待")
            return
        detail = f"当前版本  {tool.version}\n执行命令\n{shlex.join(tool.update_command)}"
        self._confirm(f"更新“{entry.name}”？", "将运行这个工具自带的更新器。它会自行检查并安装可用版本，请先保存工作。",
                      "运行更新器", lambda: self._run_cli(entry), detail=detail)

    def _confirm_cli_removal(self, entry):
        tool = entry.cli
        if tool.removal_files:
            message = ("请先退出这个工具。下列程序、命令链接和安装记录将移到回收站。"
                       "个人配置、聊天记录和项目文件会保留。")
            detail = "\n\n".join(str(path) for path in tool.removal_files)
            confirm = "移到回收站"
        elif tool.uninstall_command:
            message = f"将卸载整个 npm 包 {tool.package}，下面的命令会一起移除。请先保存工作。"
            detail = (f"当前版本  {tool.version}\n安装目录\n{tool.npm.directory}\n\n"
                      f"受影响的命令\n{'、'.join(tool.npm.commands)}\n\n"
                      f"执行命令\n{shlex.join(tool.uninstall_command)}")
            confirm = "卸载 npm 包"
        else:
            self._uninstall_help(entry)
            return
        self._confirm(f"卸载“{entry.name}”？", message, confirm,
                      lambda: self._run_cli(entry, uninstall=True), detail=detail, destructive=True)

    def _run_cli(self, entry, *, uninstall=False):
        if self._busy or entry not in self.apps:
            self._toast("应用状态已改变，请刷新后重新确认", error=True)
            return
        tool = entry.cli
        self._cli_job = entry.desktop_id
        self._busy.add(entry.desktop_id)
        self._filter()
        action = "卸载" if uninstall else "更新"
        self._toast(f"正在{action}“{entry.name}”…")

        def run():
            if uninstall and tool.removal_files:
                return trash_cli(tool)
            return run_cli_command(tool, uninstall=uninstall)

        def finished(result, error):
            self._cli_job = None
            self._busy.discard(entry.desktop_id)
            if error:
                self._toast(f"{action}未完成，{error}", error=True)
            elif result is not None and result.returncode:
                reason = (result.stderr or result.stdout).strip()[-1200:]
                self._show_info(f"命令行工具{action}失败", reason or f"程序退出，状态码 {result.returncode}")
            elif uninstall:
                suffix = "，可从回收站还原" if tool.removal_files else ""
                self._app_removed(entry, f"已卸载“{tool.package or entry.name}”{suffix}")
            else:
                self._toast(f"“{entry.name}”的更新器已运行完毕，正在刷新版本")
            self.refresh()

        self._background(run, finished, keep_alive=True)

    def _info_dialog(self, title):
        dialog = Gtk.Dialog(transient_for=self, title=title, modal=True, destroy_with_parent=True)
        dialog.set_default_size(465, -1)
        dialog.add_css_class("manager-dialog")
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.connect("response", lambda widget, *_: widget.destroy())
        dialog.get_content_area().add_css_class("dialog-body")
        return dialog

    def _show_info(self, title, message):
        dialog = self._info_dialog(title)
        scroller = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=360)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content = label(message)
        content.set_wrap(True)
        content.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        content.set_selectable(True)
        content.set_max_width_chars(50)
        scroller.set_child(content)
        dialog.get_content_area().append(scroller)
        dialog.present()

    def _details(self, entry):
        dialog = self._info_dialog("应用详情")
        area = dialog.get_content_area()
        head = box(13)
        head.append(app_icon(entry, 52))
        head.append(label(entry.name, "title", expand=True, truncate=True))
        area.append(head)
        row = self.states[entry.desktop_id]
        if tool := entry.cli:
            details = [
                ("命令", tool.command),
                ("其他别名", "、".join(name for name in tool.aliases if name != tool.command)),
                ("当前版本", tool.version or "未能核实"),
                ("安装来源", tool.manager),
                ("软件包", tool.package),
                ("命令入口", tool.entrypoint),
                ("程序文件", tool.path if tool.path != tool.entrypoint else None),
                ("管理方式", tool.note),
                ("更新命令", shlex.join(tool.update_command) if tool.update_command else None),
            ]
            scroller = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=400)
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            area.append(scroller)
            area = box(12, vertical=True)
            scroller.set_child(area)
        else:
            details = [
                ("应用分类", category_description(entry)),
                ("安装来源", entry.source_label),
                ("浏览器", subtitle(entry) if entry.web_app else None),
                ("缺少启动程序", row.missing),
                ("软件包", entry.package), ("更新软件包", entry.update_package), ("说明", entry.comment),
                ("应用启动器", entry.desktop_path), ("AppImage 文件", entry.appimage_path),
                ("桌面快捷方式", row.version.path if row.version else row.error or "未在桌面"),
            ]
        for key, value in details:
            if not value:
                continue
            line = box(12)
            title = label(key, "secondary")
            title.set_size_request(106, -1)
            title.set_valign(Gtk.Align.START)
            line.append(title)
            content = label(str(value), expand=True)
            content.set_wrap(True)
            content.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            content.set_max_width_chars(34)
            content.set_selectable(True)
            line.append(content)
            area.append(line)
        dialog.present()

    def _show_shortcuts(self):
        dialog = self._info_dialog("键盘快捷键")
        for name, key in SHORTCUTS:
            row = box(14)
            row.append(label(name, expand=True))
            row.append(label(key, "keycap"))
            dialog.get_content_area().append(row)
        dialog.present()

    def _about(self):
        dialog = Gtk.AboutDialog(transient_for=self, modal=True, destroy_with_parent=True,
                                 program_name="应用管家", version=VERSION,
                                 website=PROJECT_URL, website_label="项目主页与源代码",
                                 license_type=Gtk.License.MIT_X11,
                                 copyright="© 2026 yq-666-666 and Ubuntu App Manager contributors",
                                 comments="安装、更新和卸载应用，管理桌面快捷方式与存储空间。",
                                 logo=Gdk.Texture.new_from_filename(str(HERE / (ICON + ".svg"))))
        dialog.present()

    def _build_self_update_banner(self, main):
        self.self_update_bar = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            reveal_child=False,
        )
        inner = box(10, css="self-update-banner")
        inner.append(symbol("software-update-available", 17))
        self.self_update_label = label("", expand=True, truncate=True)
        inner.append(self.self_update_label)
        self.self_update_primary = action_button("查看与升级", self._open_self_update_action, "open-action")
        inner.append(self.self_update_primary)
        inner.append(action_button("忽略此版本", self._dismiss_self_update, "quiet"))
        self.self_update_bar.set_child(inner)
        main.append(self.self_update_bar)

    def _self_deb_entry(self) -> AppEntry | None:
        return next(
            (e for e in self.apps if e.source == "apt" and e.package == "ubuntu-app-manager"),
            None,
        )

    def check_self_update(self, *, manual: bool = False):
        if self._self_update_checking:
            if manual:
                self._toast("正在检查应用管家更新…")
            return
        self._self_update_checking = True
        if manual:
            self._toast("正在连接 GitHub 检查应用管家新版本…")

        def done(result: self_update.SelfUpdateResult | None, error: Exception | None):
            self._self_update_checking = False
            if self.disposed:
                return
            if error or result is None or result.error:
                if manual:
                    self._toast("暂时无法连接 GitHub 检查更新，请稍后再试", error=True)
                return
            if result.has_update and result.latest is not None:
                rel = result.latest
                self._self_update_release = rel
                if manual or not result.dismissed:
                    self.self_update_label.set_text(f"应用管家有新版本 {rel.tag}（当前 v{result.current}）")
                    use_deb = self_update.is_deb_installation() and self._self_deb_entry() is not None
                    self.self_update_primary.set_label("前往一键更新" if use_deb else "查看与升级")
                    self.self_update_bar.set_reveal_child(True)
                if manual:
                    self._show_self_update_dialog(rel)
            else:
                self._self_update_release = None
                self.self_update_bar.set_reveal_child(False)
                if manual:
                    self._toast(f"应用管家已是最新版本（v{result.current}）")

        self._background(lambda: self_update.check_for_update(force=manual), done)

    def _dismiss_self_update(self):
        rel = self._self_update_release
        if rel is not None:
            self_update.dismiss_version(rel.version)
        self.self_update_bar.set_reveal_child(False)

    def _open_self_update_action(self):
        rel = self._self_update_release
        if rel is None:
            return
        if self_update.is_deb_installation():
            entry = self._self_deb_entry()
            if entry is not None:
                self.self_update_bar.set_reveal_child(False)
                self._show_updates_for(entry)
                return
        self._show_self_update_dialog(rel)

    def _show_self_update_dialog(self, rel: self_update.SelfRelease):
        dialog = self._info_dialog(f"发现新版本 {rel.tag}")
        area = dialog.get_content_area()
        summary = label(f"当前版本：v{VERSION}  →  最新版本：{rel.tag}", "app-name")
        area.append(summary)
        if self_update.is_deb_installation():
            how = ("你是通过 DEB 安装的：可直接前往「应用更新」一键下载并核对升级，"
                   "也可以在 GitHub 发布页手动下载 .deb 安装包。")
        else:
            how = ("你当前是本地/源码安装：可以在 GitHub 发布页下载最新 .deb 后拖进左侧「安装 DEB」覆盖升级，"
                   "或者在源码目录运行 git pull && ./install.sh。")
        how_lbl = label(how, "secondary")
        how_lbl.set_wrap(True)
        how_lbl.set_max_width_chars(46)
        area.append(how_lbl)

        if rel.notes:
            scroller = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=220)
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroller.add_css_class("details-scroll")
            notes_lbl = label(rel.notes, "details-text")
            notes_lbl.set_wrap(True)
            notes_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            notes_lbl.set_selectable(True)
            scroller.set_child(notes_lbl)
            area.append(scroller)

        btn_row = box(8)
        btn_row.set_halign(Gtk.Align.END)
        if not self_update.is_deb_installation():
            def copy_cmd():
                self.get_clipboard().set("git pull && ./install.sh")
                self._toast("已复制升级命令：git pull && ./install.sh")
            btn_row.append(action_button("复制源码升级命令", copy_cmd, "outline"))
        if rel.deb_url:
            btn_row.append(action_button(
                "下载 DEB 安装包",
                lambda: self._open_uri(rel.deb_url),
                "outline",
                tooltip=rel.deb_name or rel.deb_url,
            ))
        btn_row.append(action_button(
            "打开 GitHub 发布页",
            lambda: self._open_uri(rel.release_url),
            "primary",
            tooltip=rel.release_url,
        ))
        area.append(btn_row)
        dialog.present()

    def _open_uri(self, url: str):
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error as exc:
            self._toast(f"无法打开链接：{exc}", error=True)

    def _uninstall_help(self, entry):
        if entry.cli:
            self._show_info(f"如何卸载“{entry.name}”", f"{entry.cli.note}\n\n命令入口\n{entry.cli.entrypoint}")
            return
        if entry.source == "appimage":
            message = ("无法从这个启动器核实 AppImage 原文件，管家会保留它。"
                       "请退出应用，在文件管理器中核对原文件后再移到回收站。")
        elif entry.desktop_id == ICON + ".desktop":
            message = "应用管家是用户级安装。可在源码目录运行 uninstall.sh 移除，收藏记录会保留。"
        else:
            message = "未识别到可确认的软件包。请使用原安装工具卸载，应用管家会保留程序文件。"
        self._show_info(f"如何卸载“{entry.name}”", message + "\n\n只想移除桌面图标时，请点击“已在桌面 ✓ · 移除”。")

    def _web_uninstall_dialog(self, entry, *, failure=""):
        if self._busy:
            self._toast("已有卸载任务，请先取消等待" if self._web_watch else "正在卸载应用，请稍后再试")
            return
        try:
            plan = plan_web_removal(entry, desktop_directory())
        except ERRORS as exc:
            self._toast(f"应用状态已变化，请刷新后检查。{exc}", error=True)
            self.refresh()
            return
        app = entry.web_app
        browser = app.browser_name
        stale = web_resources_missing(app)
        unavailable = ""
        busy = False
        if plan.warning:
            unavailable = "桌面有无法确认归属的同名文件。请先将它改名，再尝试卸载。"
        elif not standard_web_launcher(entry):
            unavailable = "此入口使用自定义启动命令，无法确定浏览器配置。可以仅清理本机入口。"
        elif not web_browser_command(app):
            unavailable = f"找不到 {browser} 或对应的用户配置，暂时无法自动卸载。"
        elif not supports_window_control():
            unavailable = "缺少后台卸载组件，当前可以清理本机入口。不会打开浏览器窗口。"
        else:
            try:
                busy = browser_in_use(app)
            except OSError as exc:
                unavailable = str(exc)

        dialog = Gtk.Dialog(transient_for=self, title="卸载网页应用", modal=True, destroy_with_parent=True)
        dialog.add_css_class("manager-dialog")
        dialog.set_default_size(490, -1)
        area = dialog.get_content_area()
        area.add_css_class("dialog-body")
        head = box(14)
        head.append(image_for(entry.icon, 50))
        identity = box(3, vertical=True)
        name = label(entry.name, "title", expand=True, truncate=True)
        name.set_tooltip_text(entry.name)
        identity.append(name)
        identity.append(label(subtitle(entry), "secondary"))
        head.append(identity)
        area.append(head)

        def paragraph(text, css="dialog-message"):
            message = label(text, css)
            message.set_wrap(True)
            message.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            message.set_max_width_chars(46)
            area.append(message)

        if failure:
            paragraph(failure)
        if unavailable:
            paragraph(unavailable)
        if stale:
            paragraph(f"没有找到 {browser} 保存的应用资源，这可能是卸载后留下的图标。")
        if not unavailable:
            if busy:
                paragraph(f"{browser} 正在运行。完全退出后自动卸载，等待时可取消。")
            else:
                paragraph(f"将从 {browser} 后台卸载这个应用。不会弹出浏览器窗口，你可以继续使用管家。")
            paragraph("不勾选清除网站数据。开启同步时，其他设备上的应用也可能被移除。", "secondary")
        area.append(Gtk.Separator())
        scope = "菜单入口和桌面快捷方式" if plan.shortcut else "菜单入口"
        paragraph(f"仅清理本机入口会将{scope}移到回收站，保留浏览器中的应用。", "secondary")
        files = Gtk.Expander(label="查看本机入口")
        paths = [str(plan.launcher.path)]
        if plan.shortcut:
            paths.append(str(plan.shortcut.path))
        if plan.warning:
            paths.append(plan.warning)
        detail = label("\n".join(paths), "dialog-detail")
        detail.set_selectable(True)
        detail.set_wrap(True)
        detail.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        detail.set_max_width_chars(46)
        files.set_child(detail)
        area.append(files)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        clean = dialog.add_button("仅清理本机入口", Gtk.ResponseType.APPLY)
        if not unavailable:
            action = "退出后卸载" if busy else ("重试卸载" if failure else ("尝试卸载" if stale else "后台卸载"))
            uninstall = dialog.add_button(action, Gtk.ResponseType.OK)
            if not stale:
                uninstall.add_css_class("destructive-action")
        if stale or unavailable:
            clean.add_css_class("primary")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def respond(widget, response):
            widget.destroy()
            if response == Gtk.ResponseType.APPLY:
                self._cleanup_web(entry, plan)
            elif response == Gtk.ResponseType.OK and not unavailable:
                self._execute_web_uninstall(entry, plan)

        dialog.connect("response", respond)
        dialog.present()

    @property
    def _web_uninstalling(self):
        return self._web_job is not None and not self._web_watch

    def _removal_pending(self, key):
        return (self._appimage_job == key or self._local_job == key or self._cli_job == key
                or (self._package_job is not None and key in self._package_job)
                or (self._web_job is not None and self._web_job[0].desktop_id == key))

    def _show_web_status(self, entry, title, detail, *, waiting=False, failure=False):
        running = not waiting and not failure
        self.job_bar.remove_css_class("job-error")
        if failure:
            self.job_bar.add_css_class("job-error")
        self.job_icon.set_from_icon_name("dialog-warning-symbolic" if failure else "alarm-symbolic")
        self.job_icon.set_visible(not running)
        self.job_spinner.set_visible(running)
        self.job_spinner.set_spinning(running)
        self.job_title.set_text(f"{title} · {entry.name}")
        self.job_title.set_tooltip_text(f"{entry.name} · {subtitle(entry)}")
        self.job_text.set_text(detail)
        self.job_close.set_visible(failure)
        self.job_action.set_label("取消等待" if waiting else "查看选项")
        self.job_action.set_visible(waiting or (failure and entry.desktop_path.exists()))
        self.web_status.set_reveal_child(True)

    def _hide_web_status(self):
        self._web_failure = None
        self.job_spinner.stop()
        self.web_status.set_reveal_child(False)

    def _web_action(self):
        if self._web_watch:
            self._cancel_web_wait()
        elif self._web_failure:
            entry, message = self._web_failure
            self._hide_web_status()
            self._web_uninstall_dialog(entry, failure=message)

    def _cancel_web_wait(self, *, silent=False):
        if not self._web_watch:
            return
        GLib.source_remove(self._web_watch)
        self._web_watch = 0
        entry, _ = self._web_job
        self._busy.discard(entry.desktop_id)
        self._web_job = None
        if not silent:
            self._hide_web_status()
            self._filter()
            self._toast(f"已取消等待，没有卸载“{entry.name}”")

    def _wait_for_browser(self):
        entry, _ = self._web_job
        name = entry.web_app.browser_name
        self._web_watch = GLib.timeout_add(1200, self._web_tick)
        self._show_web_status(entry, f"等待 {name} 退出", "退出后自动卸载。关闭管家会取消等待。", waiting=True)

    def _web_tick(self):
        entry, _ = self._web_job
        try:
            if entry not in self.apps:
                raise OSError("应用入口已变化，已取消等待。请刷新后检查")
            if browser_in_use(entry.web_app):
                return GLib.SOURCE_CONTINUE
        except OSError as exc:
            self._web_watch = 0
            self._finish_web_uninstall(None, exc)
        else:
            self._web_watch = 0
            self._start_web_uninstall()
        return GLib.SOURCE_REMOVE

    def _execute_web_uninstall(self, entry, plan):
        if self._busy or entry not in self.apps:
            self._toast("应用状态已变化，请刷新后重新确认", error=True)
            return
        self._busy.add(entry.desktop_id)
        self._dismiss()
        self._web_job = (entry, plan)
        self._web_failure = None
        self.selected_ids.discard(entry.desktop_id)
        self._filter()
        try:
            busy = browser_in_use(entry.web_app)
        except OSError as exc:
            self._finish_web_uninstall(None, exc)
            return
        if busy:
            self._wait_for_browser()
        else:
            self._start_web_uninstall()

    def _start_web_uninstall(self):
        entry, plan = self._web_job
        self._show_web_status(entry, "正在后台卸载", subtitle(entry))
        self._background(lambda: uninstall_web_app(entry, plan), self._finish_web_uninstall, keep_alive=True)

    def _finish_web_uninstall(self, warning, error):
        entry, _ = self._web_job
        if isinstance(error, BrowserInUse):
            self._wait_for_browser()
            return
        self._busy.discard(entry.desktop_id)
        self._web_job = None
        self._filter()
        if error:
            reason = str(error) if entry.desktop_path.exists() else "菜单入口已消失，未能核实浏览器内的卸载结果"
            self._web_failure = (entry, reason)
            self._show_web_status(entry, "未确认卸载", reason, failure=True)
        else:
            self._hide_web_status()
            self._app_removed(entry, f"已从 {entry.web_app.browser_name} 卸载“{entry.name}”" +
                              ("。" + warning if warning else "，未勾选清除网站数据"))
        self.refresh()

    def _app_removed(self, entry, message):
        self.selected_ids.discard(entry.desktop_id)
        self._toast(message, until_active=True)
        if entry.desktop_id in self.favorites:
            self.favorites.discard(entry.desktop_id)
            try:
                save_favorites(self.favorites)
            except OSError:
                self._toast("应用入口已移除，收藏记录保存失败", error=True)

    def _confirm_web_cleanup(self, entry):
        try:
            removal = plan_web_removal(entry, desktop_directory())
        except ERRORS as exc:
            self._toast(f"无法清理入口，{exc}", error=True)
            self.refresh()
            return
        detail = f"{entry.name} · {subtitle(entry)}\n\n应用菜单\n{removal.launcher.path}"
        if removal.shortcut:
            detail += f"\n\n桌面快捷方式\n{removal.shortcut.path}"
        if removal.warning:
            detail += "\n\n" + removal.warning
        self._confirm(
            f"清理“{entry.name}”的本机入口？",
            f"下列入口将移到回收站。{entry.web_app.browser_name} 中的应用、登录状态和网站数据都会保留。",
            "移到回收站", lambda: self._cleanup_web(entry, removal), detail=detail, destructive=True,
        )

    def _cleanup_web(self, entry, removal):
        if self._removal_pending(entry.desktop_id):
            return
        try:
            trash_web_launchers(entry, desktop_directory(), removal)
        except ERRORS as exc:
            self._toast(f"清理未完成，{exc}", error=True)
        else:
            self._app_removed(entry, f"已将“{entry.name}”的本机入口移到回收站，未更改浏览器数据")
        self.refresh()

    def _choose_appimage(self, entry, target):
        if self._appimage_chooser:
            return
        chooser = Gtk.FileChooserNative.new(f"请核对并选择 {target.name}", self,
                                            Gtk.FileChooserAction.OPEN, "查看卸载清单", "取消")
        self._appimage_chooser = chooser
        chooser.set_modal(True)
        images = Gtk.FileFilter()
        images.set_name("AppImage 程序")
        images.add_suffix("AppImage")
        chooser.add_filter(images)
        try:
            chooser.set_current_folder(Gio.File.new_for_path(str(target.parent)))
        except GLib.Error:
            pass

        def response(dialog, answer):
            file = dialog.get_file() if answer == Gtk.ResponseType.ACCEPT else None
            self._appimage_chooser = None
            dialog.destroy()
            if not self.disposed and file:
                if not file.is_native() or file.get_path() != str(target):
                    self._toast(f"请选择对应的本机文件 {target}", error=True)
                    return
                self._confirm_appimage_removal(entry, selected=target)

        chooser.connect("response", response)
        chooser.show()

    def _preview_uninstall(self, entry, check, present):
        if self._busy or self.debs.busy or self.updates.busy or entry not in self.apps:
            self._toast("应用状态已变化，请稍后重新确认", error=True)
            return
        self._busy.add(entry.desktop_id)
        self._toast("正在检查运行状态和卸载范围…")

        def checked(result, error):
            self._busy.discard(entry.desktop_id)
            self._dismiss()
            if error:
                self._toast(str(error), error=True, until_active=True)
            elif entry not in self.apps:
                self._toast("应用状态已变化，请重新确认", error=True)
            else:
                present(result)

        self._background(check, checked)

    def _confirm_appimage_removal(self, entry, *, selected=None):
        desktop = desktop_directory()
        self._preview_uninstall(entry, lambda: plan_appimage_removal(entry, desktop, selected=selected),
                                lambda plan: self._show_appimage_removal(entry, plan))

    def _show_appimage_removal(self, entry, plan):
        message = (f"下列 {len(plan.files)} 个文件将移到回收站，"
                   f"其中包括 AppImage 程序本体（{GLib.format_size(plan.image.size)}）。"
                   "个人配置和数据会保留。")
        if plan.warning:
            message += "\n" + plan.warning
        detail = "\n\n".join(f"{name}\n{version.path}" for name, version in plan.files)
        self._confirm(
            f"卸载“{entry.name}”？", message, "移到回收站",
            lambda: self._remove_appimage(entry, plan), detail=detail, destructive=True,
        )

    def _remove_appimage(self, entry, plan):
        if self._busy or entry not in self.apps:
            self._toast("应用状态已变化，请刷新后重新确认", error=True)
            return
        self._appimage_job = entry.desktop_id
        self._busy.add(entry.desktop_id)
        self._filter()
        self._toast("正在将 AppImage 移到回收站…")

        def finished(_result, error):
            self._appimage_job = None
            self._busy.discard(entry.desktop_id)
            if error:
                self._toast(f"卸载未完成，{error}", error=True, until_active=True)
            else:
                self._app_removed(entry, f"已卸载“{entry.name}”，可从回收站还原")
            self.refresh()

        desktop = desktop_directory()
        self._background(lambda: trash_appimage(entry, desktop, plan), finished, keep_alive=True)

    def _confirm_local_removal(self, entry):
        desktop = desktop_directory()
        self._preview_uninstall(entry, lambda: plan_local_removal(entry, desktop),
                                lambda plan: self._show_local_removal(entry, plan))

    def _show_local_removal(self, entry, plan):
        message = (f"下列 {len(plan.files)} 个项目将移到回收站。"
                   "个人配置、聊天记录和文档不会删除。")
        if plan.warning:
            message += "\n" + plan.warning
        detail = "\n\n".join(f"{name}\n{version.path}" for name, version in plan.files)
        self._confirm(
            f"卸载“{entry.name}”？", message, "移到回收站",
            lambda: self._remove_local(entry, plan), detail=detail, destructive=True,
        )

    def _remove_local(self, entry, plan: LocalRemoval):
        if self._busy or entry not in self.apps:
            self._toast("应用状态已变化，请刷新后重新确认", error=True)
            return
        self._local_job = entry.desktop_id
        self._busy.add(entry.desktop_id)
        self._filter()
        self._toast("正在将手动安装应用移到回收站…")

        def finished(_result, error):
            self._local_job = None
            self._busy.discard(entry.desktop_id)
            if error:
                self._toast(f"卸载未完成，{error}", error=True, until_active=True)
            else:
                self._app_removed(entry, f"已卸载“{entry.name}”，可从回收站还原")
            self.refresh()

        self._background(lambda: trash_local_app(entry, desktop_directory(), plan),
                         finished, keep_alive=True)

    def _has_steam_files(self):
        return steam_cleanup.client_exists() and not any(steam_cleanup.is_launcher(e) for e in self.apps)

    def _inspect_steam(self):
        if self._busy or self.debs.busy or self.updates.busy:
            self._toast("请等待当前操作完成后再检查 Steam")
            return
        self._busy.add("steam-cleanup")
        self._toast("正在检查 Steam 客户端和游戏库…")
        desktop = desktop_directory()

        def checked(plan, error):
            self._busy.discard("steam-cleanup")
            self._dismiss()
            if error:
                self._show_info("已保留 Steam 本地文件", str(error))
                return
            size = GLib.format_size_full(plan.size, GLib.FormatSizeFlags.IEC_UNITS)
            message = (f"Steam 启动器已移除。本地客户端和配置约占 {size}。\n"
                       "将把下列目录及其中的全部文件移到回收站，包括登录信息、设置和本地用户数据。"
                       "取消会保留这些文件。")
            detail = "\n\n".join(f"{label}\n{version.path}" for label, version in plan.files)
            purge = None
            if plan.launcher_config:
                purge = Gtk.CheckButton(label="同时清除启动器遗留的系统配置及软件源（需授权）")
                detail = ("系统配置不会移到回收站。勾选后额外执行\n"
                          + shlex.join(apt_removal_command("steam-launcher")) + "\n\n" + detail)
            self._confirm("清理 Steam 本地文件？", message, "确认清理" if plan.launcher_config else "移到回收站",
                          lambda: self._remove_steam(plan, purge is not None and purge.get_active()),
                          destructive=True, detail=detail, extra=purge)

        self._background(lambda: steam_cleanup.plan_removal(desktop), checked)

    def _remove_steam(self, plan, purge_config):
        if self._busy or self.debs.busy or self.updates.busy:
            self._toast("应用状态已变化，请重新检查 Steam", error=True)
            return
        self._local_job = "steam-cleanup"
        self._busy.add(self._local_job)
        self._toast("正在清理 Steam，请留意系统授权窗口" if purge_config else "正在将 Steam 本地文件移到回收站…")
        desktop = desktop_directory()

        def finished(_result, error):
            self._busy.discard(self._local_job)
            self._local_job = None
            if error:
                self._show_info("Steam 清理未完成", str(error))
            else:
                message = "Steam 本地文件已移到回收站"
                if plan.launcher_config:
                    message += "，启动器系统配置" + ("已清除" if purge_config else "已保留")
                self._toast(message, until_active=True)
            self.refresh()

        self._background(lambda: steam_cleanup.trash_steam(desktop, plan, purge_config=purge_config),
                         finished, keep_alive=True)

    def uninstall(self, entry):
        if self.debs.busy:
            self._toast("正在处理安装包，请稍后再卸载")
            return
        if self.updates.busy:
            self._toast("正在处理应用更新，请稍后再卸载")
            return
        if entry.web_app:
            self._web_uninstall_dialog(entry)
            return
        if self._busy:
            self._toast("已有卸载操作正在进行，请稍后重试")
            return
        if entry.cli:
            if entry.cli.removal_files or entry.cli.uninstall_command:
                self._preview_uninstall(entry, lambda: running_apps.require_cli_stopped(entry.cli),
                                        lambda _: self._confirm_cli_removal(entry))
            else:
                self._uninstall_help(entry)
            return
        if entry.source == "appimage":
            if entry.appimage_path:
                self._confirm_appimage_removal(entry)
            elif target := appimage_selection_target(entry):
                self._choose_appimage(entry, target)
            else:
                self._uninstall_help(entry)
            return
        if local_app_candidate(entry):
            self._confirm_local_removal(entry)
            return
        command = uninstall_command(entry)
        if not command:
            self._uninstall_help(entry)
            return
        if not shutil.which(command[0]):
            self._toast(f"未找到卸载工具 {command[0]}", error=True)
            return

        steam = steam_cleanup.is_launcher(entry)

        def preview():
            if steam:
                steam_cleanup.require_stopped()
            packages = preview_apt_removal(entry.package) if entry.source == "apt" else [entry.package]
            if entry.source == "apt" and not steam and steam_cleanup.includes_launcher(packages):
                steam_cleanup.require_stopped()
            running_apps.require_packages_stopped(entry, packages)
            return packages

        def previewed(packages):
            impact = "将移除下列软件包，个人文件和配置可能会保留。确认后会再次检查应用是否仍在运行。"
            action = "卸载软件包"
            if steam:
                impact = ("仅卸载 Steam 启动器及其系统配置（包括软件源）。" if "purge" in command else
                          "将卸载 Steam 启动器。")
                impact += "本地客户端、游戏和账号数据会保留。之后可单独检查本地文件。"
                action = "卸载启动器及配置" if "purge" in command else "卸载启动器"
            if len(packages) > 1:
                impact += f"\n系统预计会同时移除 {len(packages)} 个软件包，请仔细核对。"
            detail = "将移除的软件包\n" + "\n".join(packages) + "\n\n执行命令\n" + shlex.join(command)
            self._confirm(f"卸载“{entry.name}”？", impact, action,
                          lambda: self._execute_uninstall(entry, command, packages),
                          destructive=True, detail=detail)

        self._preview_uninstall(entry, preview, previewed)

    def _execute_uninstall(self, entry, command, confirmed):
        if (self._busy or self.debs.busy or self.updates.busy or entry not in self.apps
                or command != uninstall_command(entry)):
            self._toast("应用状态已改变，请刷新后重新确认", error=True)
            return
        self._busy.add(entry.desktop_id)
        self._package_job = {app.desktop_id for app in self.apps
                             if app.source == entry.source and app.flatpak_scope == entry.flatpak_scope
                             and (app.package in confirmed or app.package == entry.package)}
        self._filter()
        self._toast(f"正在卸载“{entry.name}”，请留意系统授权窗口")

        def finished(outcome, error):
            self._package_job = None
            self._busy.discard(entry.desktop_id)
            self._filter()
            if error:
                self._toast(str(error), error=True)
                self.refresh()
                return
            result, remaining = outcome
            if result.returncode == 0:
                name = "Steam 启动器" if steam_cleanup.is_launcher(entry) else f"软件包 {entry.package}"
                self._app_removed(entry, f"已移除 {name}" + ("，" + remaining if remaining else ""))
                if steam_cleanup.is_launcher(entry) and steam_cleanup.client_exists():
                    self._inspect_steam()
            elif result.returncode == 126:
                self._toast("已取消卸载")
            else:
                reason = (result.stderr or result.stdout).strip()[-1200:]
                self._show_info("未能完成卸载", reason or f"卸载程序退出，状态码 {result.returncode}")
            self.refresh()

        def run():
            if entry not in discover_apps():
                raise OSError("应用入口已更改，请重新确认")
            if entry.source == "apt" and sorted(preview_apt_removal(entry.package)) != sorted(confirmed):
                raise OSError("要移除的软件包已变化，已停止卸载。请重新确认")
            if entry.source == "apt" and steam_cleanup.includes_launcher(confirmed):
                steam_cleanup.require_stopped()
            running_apps.require_packages_stopped(entry, confirmed)
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, errors="replace", start_new_session=True)
            remaining = ""
            if result.returncode == 0:
                try:
                    remaining = verify_package_removal(entry)
                except OSError as exc:
                    raise OSError(f"未确认卸载，{exc}") from exc
            return result, remaining

        self._background(run, finished, keep_alive=True)


class AppManager(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APPLICATION_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)

    def _present(self):
        window = next((w for w in self.get_windows() if isinstance(w, AppManagerWindow)), None)
        if window is None:
            window = AppManagerWindow(self, async_load=True)
        window.present()
        return window

    def do_activate(self):
        self._present()

    def do_open(self, files, n_files, hint):
        self._present().debs.receive(files)


def main():
    GLib.set_prgname(ICON)
    GLib.set_application_name("应用管家")
    Gtk.Window.set_default_icon_name(ICON)
    return AppManager().run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
