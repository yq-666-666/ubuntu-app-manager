"""安装下载好的 DEB。文件选择、拖放和文件管理器共用同一条确认流程。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from catalog import download_dirs
from deb_install import AlreadyInstalled, DebPlan, display_text, install_deb, list_debs, preview_deb
from ui_widgets import accessible, action_button, box, image_for, label, symbol
from update_view import estimate, size_text, versions
from updates import Cancelled


def _wrapped(text, css=None, *, selectable=False):
    widget = label(text, css, expand=True)
    widget.set_max_width_chars(48)
    widget.set_wrap(True)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    widget.set_selectable(selectable)
    return widget


class DebDialog(Gtk.Dialog):
    def __init__(self, owner, plan: DebPlan):
        super().__init__(title="确认升级" if plan.installed else "确认安装",
                         transient_for=owner, modal=True, destroy_with_parent=True)
        self.set_default_size(494, -1)
        self.add_css_class("manager-dialog")
        self.add_button("取消", Gtk.ResponseType.CANCEL)
        action = self.add_button("开始升级" if plan.installed else "开始安装", Gtk.ResponseType.OK)
        action.add_css_class("primary")
        self.set_default_response(Gtk.ResponseType.CANCEL)
        area = self.get_content_area()
        area.add_css_class("dialog-body")
        identity = box(14)
        identity.append(image_for("application-vnd.debian.binary-package", 46))
        desc = box(5, vertical=True)
        name = label(plan.package, "title", expand=True, truncate=True)
        name.set_tooltip_text(plan.package)
        desc.append(name)
        version = f"{plan.installed}  →  {plan.version}" if plan.installed else plan.version
        desc.append(_wrapped(f"{version}   ·   {plan.architecture}   ·   {size_text(plan.size)}", "secondary"))
        identity.append(desc)
        area.append(identity)
        info = ["文件　" + display_text(str(plan.path))]
        if plan.dependencies:
            new = sum(not item.current for item in plan.dependencies)
            info.append(f"依赖　新增 {new} 个，升级 {len(plan.dependencies) - new} 个，下载量{estimate(plan.dependencies)}")
            if new:
                info.append("为锁定安装范围，新增依赖会被标记为手动安装。卸载应用后这些依赖会保留。")
            info.append("\n".join(f"{item.target.package}　{versions(item)}" for item in plan.dependencies))
        else:
            info.append("无需额外安装依赖")
        if plan.summary:
            info.append("说明　" + plan.summary)
        if plan.maintainer:
            info.append("包内声明的维护者　" + plan.maintainer)
        if plan.installed_size is not None:
            info.append("安装后大小　约 " + size_text(plan.installed_size))
        details = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=190)
        details.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        details.set_child(_wrapped("\n\n".join(info), "dialog-detail", selectable=True))
        area.append(details)
        checksum = Gtk.Expander(label="查看 SHA-256 校验值")
        checksum.set_child(_wrapped(plan.digest, "dialog-detail", selectable=True))
        area.append(checksum)
        warn = box(10)
        icon = symbol("dialog-warning", 18)
        icon.set_valign(Gtk.Align.START)
        warn.append(icon)
        warn.append(_wrapped("请确认安装包来自可信来源。安装脚本可能以管理员权限运行。", "dialog-message"))
        area.append(warn)


class DebRow(Gtk.ListBoxRow):
    def __init__(self, panel, item):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        content = box(13, css="app-row")
        content.append(image_for("application-vnd.debian.binary-package", 38))
        file = box(4, vertical=True)
        file.set_valign(Gtk.Align.CENTER)
        title = label(display_text(item.path.name), "app-name", expand=True, truncate=True)
        title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        file.append(title)
        try:
            modified = datetime.fromtimestamp(item.modified).strftime("%Y-%m-%d  %H:%M")
        except (OSError, ValueError, OverflowError):
            modified = ""
        folder = display_text(str(item.path.parent))
        file.append(label(f"{modified}   ·   {folder}", "app-caption", expand=True, truncate=True))
        file.set_tooltip_text(display_text(str(item.path)))
        content.append(file)
        content.append(label(size_text(item.size), "update-size", align=1))
        self.action = action_button("查看并安装", lambda: panel.preview(item.path), "outline",
                                    tooltip=f"查看并安装 {display_text(item.path.name)}")
        content.append(self.action)
        self.set_child(content)


class DebPanel(Gtk.Box):
    def __init__(self, owner):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.owner = owner
        self.directories = download_dirs()
        self.extra = set()
        self.rows = {}
        self.files = None
        self.matches = []
        self.stage = ""
        self._scan_running = self._rescan = False
        self._watch = 0
        self._chooser = self._dialog = None
        self._installed_package = ""
        self._retry_catalog = False
        self._detail = ""
        self.tools = box(10)
        self.choose_button = action_button("选择安装包", self.choose, "primary", icon="document-open",
                                           tooltip="选择 .deb 安装包  Ctrl+O")
        self.tools.append(self.choose_button)
        self.tools.set_visible(False)
        self._build_status()
        self._build_list()
        self.drop_hint = box(10, css="deb-hint")
        self.drop_hint.set_halign(Gtk.Align.CENTER)
        self.drop_hint.set_valign(Gtk.Align.CENTER)
        self.drop_hint.set_can_target(False)
        self.drop_hint.append(symbol("folder-download", 22))
        self.drop_hint.append(label("松开鼠标以查看 DEB 安装包"))
        self.drop_hint.set_visible(False)
        owner.overlay.add_overlay(self.drop_hint)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.set_gtypes([Gdk.FileList, Gio.File])
        target.connect("enter", self._enter)
        target.connect("leave", lambda *_: self.drop_hint.set_visible(False))
        target.connect("drop", self._drop)
        owner.add_controller(target)

    def _build_status(self):
        status = self.status = box(16, css="deb-drop")
        self.icon = symbol("folder-download", 32)
        status.append(self.icon)
        self.spinner = Gtk.Spinner(visible=False)
        status.append(self.spinner)
        text = box(6, vertical=True)
        text.set_valign(Gtk.Align.CENTER)
        self.title = label("", "job-title", expand=True, truncate=True)
        self.note = label("", "secondary", expand=True, truncate=True)
        self.progress = Gtk.ProgressBar(visible=False)
        text.append(self.title)
        text.append(self.note)
        text.append(self.progress)
        status.append(text)
        self.action = action_button("", self._status_action, "outline")
        status.append(self.action)
        self.append(status)
        self._ready()

    def _build_list(self):
        self.files_head = box(10, css="deb-heading")
        self.files_head.append(label("本地安装包", "job-title", expand=True))
        self.files_head.append(action_button("打开下载文件夹", self._open_downloads, "quiet", icon="folder-open"))
        self.append(self.files_head)
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("app-list")
        self.list_box.add_css_class("list-card")
        self.list_box.set_valign(Gtk.Align.START)
        self.scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroller.set_child(self.list_box)
        self.append(self.scroller)
        self.empty = box(10, vertical=True, css="empty")
        self.empty.set_vexpand(True)
        self.empty.set_valign(Gtk.Align.CENTER)
        self.empty.append(symbol("package-x-generic", 42))
        self.empty_title = label("", "empty-title", align=.5)
        self.empty_note = label("", "secondary", align=.5)
        self.empty.append(self.empty_title)
        self.empty.append(self.empty_note)
        self.reset = action_button("显示全部安装包", lambda: self.owner.search.set_text(""), "outline")
        self.reset.set_halign(Gtk.Align.CENTER)
        self.empty.append(self.reset)
        self.append(self.empty)

    @property
    def busy(self):
        return bool(self.stage)

    @property
    def installing(self):
        return self.stage == "install"

    def watch(self):
        for directory in self.directories:
            try:
                monitor = Gio.File.new_for_path(str(directory)).monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES)
                monitor.connect("changed", self._changed)
                self.owner.catalog_monitors.append(monitor)
            except GLib.Error:
                continue
        self.scan()

    def _changed(self, monitor, file, other, event):
        if not any(f and (f.get_basename() or "").casefold().endswith(".deb") for f in (file, other)):
            return
        if self._watch:
            GLib.source_remove(self._watch)
        self._watch = GLib.timeout_add(420, self._scan_tick)

    def _scan_tick(self):
        self._watch = 0
        self.scan()
        return GLib.SOURCE_REMOVE

    def dispose(self):
        if self._watch:
            GLib.source_remove(self._watch)
        if self._chooser:
            self._chooser.destroy()

    def scan(self):
        if self._scan_running:
            self._rescan = True
            return
        self._scan_running = True
        extra = tuple(self.extra)
        self.owner._background(lambda: list_debs(self.directories, extra), self._scanned)

    def _scanned(self, files, error):
        self._scan_running = False
        if self._rescan:
            self._rescan = False
            self.scan()
            return
        if error:
            self.owner._toast("无法读取安装包列表，请重新选择文件", error=True)
            return
        if files != self.files:
            self.files = files
            for row in self.rows.values():
                self.list_box.remove(row)
            self.rows.clear()
            self.extra.intersection_update(item.path for item in files)
            for item in files:
                row = DebRow(self, item)
                self.rows[item.path] = row
                self.list_box.append(row)
        self.update_badge()
        self._sync()
        if self.owner.view == "deb":
            self.filter(self.owner.search.get_text().strip())

    def update_badge(self):
        badge = self.owner.nav_counts["deb"]
        badge.set_text("…" if self.busy else str(len(self.rows)) if self.files is not None else "")
        badge.set_tooltip_text("本地 DEB 文件数")

    def filter(self, text, reset_scroll=False):
        self.matches = []
        for path, row in self.rows.items():
            matches = all(part in path.name.casefold() for part in text.casefold().split())
            row.set_visible(matches)
            if matches:
                self.matches.append(path)
        self.owner.count.set_text(str(len(self.matches)))
        self.owner.count.set_visible(self.files is not None)
        self.scroller.set_visible(bool(self.matches))
        self.empty.set_visible(not self.matches)
        self.reset.set_visible(bool(text))
        if self.files is None:
            title, note = "正在查找安装包…", ""
        elif text:
            title, note = "没有找到匹配的安装包", "请换个文件名试试"
        else:
            title, note = "下载文件夹里还没有安装包", "下载好的 .deb 文件会显示在这里"
        self.empty_title.set_text(title)
        self.empty_note.set_text(note)
        if reset_scroll:
            self.scroller.get_vadjustment().set_value(0)

    def _open_downloads(self):
        directory = next((d for d in self.directories if d.is_dir()), None)
        if directory:
            self.owner._open_folder(directory)
        else:
            self.owner._toast("未找到下载文件夹，可直接选择安装包")

    def choose(self):
        if self.busy or self._chooser:
            return
        dialog = Gtk.FileChooserNative.new("选择 DEB 安装包", self.owner, Gtk.FileChooserAction.OPEN,
                                           "打开", "取消")
        self._chooser = dialog
        dialog.set_select_multiple(True)
        files = Gtk.FileFilter()
        files.set_name("DEB 安装包")
        files.add_suffix("deb")
        dialog.add_filter(files)
        folder = next((d for d in self.directories if d.is_dir()), None)
        if folder:
            try:
                dialog.set_current_folder(Gio.File.new_for_path(str(folder)))
            except GLib.Error:
                pass

        def response(chooser, answer):
            selected = list(chooser.get_files()) if answer == Gtk.ResponseType.ACCEPT else []
            self._chooser = None
            chooser.destroy()
            if selected and not self.owner.disposed:
                self.receive(selected)

        dialog.connect("response", response)
        dialog.show()

    def _enter(self, target, x, y):
        if self.busy or self._chooser:
            return Gdk.DragAction(0)
        self.drop_hint.set_visible(True)
        return Gdk.DragAction.COPY

    def _drop(self, target, value, x, y):
        self.drop_hint.set_visible(False)
        return self.receive(value.get_files() if isinstance(value, Gdk.FileList) else [value])

    def receive(self, files):
        if self.busy or self._chooser:
            self.owner._toast("请先完成当前的安装操作")
            return False
        paths = []
        for file in files:
            raw = file.get_path() if isinstance(file, Gio.File) and file.is_native() else None
            if not raw or Path(raw).suffix.casefold() != ".deb":
                self.owner._toast("请只选择本机的 .deb 安装包", error=True)
                return False
            if Path(raw) not in paths:
                paths.append(Path(raw))
        if not paths:
            return False
        self.extra.update(paths)
        self.owner.select_view("deb")
        self.owner.search.set_text("")
        if len(paths) == 1:
            self.preview(paths[0])
        else:
            self._ready()
            self.owner._toast("已加入安装包列表，请逐个查看并确认安装")
        return True

    def _stage(self, stage):
        self.stage = stage
        if self.busy:
            self.owner._busy.add(self)
        else:
            self.owner._busy.discard(self)
        self.update_badge()
        self._sync()

    def _sync(self):
        self.choose_button.set_sensitive(not self.busy)
        for row in self.rows.values():
            row.action.set_sensitive(not self.busy)

    def _show(self, title, note, *, icon="folder-download", detail="", percent=None, error=False):
        self._detail = detail
        self._retry_catalog = False
        self.title.set_text(title)
        self.title.set_tooltip_text(title)
        self.note.set_text(note)
        self.note.set_tooltip_text(note)
        self.icon.set_visible(not self.busy)
        self.icon.set_from_icon_name(icon + "-symbolic")
        self.spinner.set_visible(self.busy)
        self.spinner.set_spinning(self.busy)
        self.progress.set_visible(percent is not None)
        if percent is not None:
            self.progress.set_fraction(percent / 100)
        self.action.set_visible(bool(detail))
        self.action.set_label("查看详情")
        if error:
            self.status.add_css_class("deb-error")
        else:
            self.status.remove_css_class("deb-error")

    def _ready(self):
        self._installed_package = ""
        self._show("把 .deb 文件拖到这里", "也可以从下方的下载列表中选择，确认后才会安装。")

    def _error(self, error):
        detail = str(error) or type(error).__name__
        if isinstance(error, FileNotFoundError):
            detail = "文件已移动或删除，请重新选择安装包。"
        elif isinstance(error, PermissionError):
            detail = "没有读取安装包的权限，请检查文件权限。"
        title = detail.splitlines()[0]
        self._show(title, "可以查看详情或重新选择安装包", icon="dialog-warning", detail=detail, error=True)
        if self.owner.view != "deb":
            self.owner._toast("安装未完成，请到「安装 DEB」查看详情", error=True)

    def _status_action(self):
        if self._retry_catalog:
            self._retry_catalog = False
            self.action.set_visible(False)
            self.note.set_text("正在刷新应用列表…")
            self.owner.refresh()
        elif self._detail:
            self.owner._show_info("安装详情", self._detail)
        elif self._installed_package:
            self.owner.select_view("all")
            self.owner.search.set_text(self._installed_package)

    def preview_match(self):
        if len(self.matches) == 1:
            self.preview(self.matches[0])
        elif self.matches:
            self.owner._toast("有多个匹配项，请选择一个安装包")

    def preview(self, path):
        if self.busy or self.owner._busy:
            self.owner._toast("已有软件管理任务，请先完成或取消等待")
            return
        self.owner._dismiss()
        self._installed_package = ""
        self._stage("preview")
        self._show("正在检查安装包和依赖…", display_text(path.name))

        def prepared(plan, error):
            if isinstance(error, AlreadyInstalled):
                self._stage("")
                self._installed_package = error.package.split(":")[0]
                self._show(str(error), "", icon="object-select")
                self.catalog_changed(self.owner.apps)
                return
            if error:
                self._stage("")
                self._error(error)
                self.scan()
                return
            if self.owner.view != "deb":
                self._stage("")
                self._ready()
                self.owner._toast("已取消预览，可在「安装 DEB」重新选择")
                return
            self._stage("confirm")
            self._show("请核对安装内容", display_text(path.name))
            dialog = self._dialog = DebDialog(self.owner, plan)

            def respond(widget, answer):
                self._dialog = None
                widget.destroy()
                if answer == Gtk.ResponseType.OK and not self.owner.disposed:
                    self._install(plan)
                else:
                    self._stage("")
                    self._ready()

            dialog.connect("response", respond)
            dialog.present()

        self.owner._background(lambda: preview_deb(path), prepared, keep_alive=True)

    def _install(self, plan):
        if self.stage != "confirm" or self.owner._busy != {self}:
            self._stage("")
            self._error(OSError("安装状态已改变，请重新检查安装包"))
            return
        self._stage("install")
        self._show("正在准备安装…", plan.package)

        def display(message, percent):
            if not self.owner.disposed and self.installing:
                suffix = f"  {percent}%" if percent is not None else ""
                self._show(message + suffix, f"{plan.package}  ·  {plan.version}", percent=percent)
            return GLib.SOURCE_REMOVE

        def progress(message, percent):
            GLib.idle_add(display, message, percent)

        def finished(_, error):
            self._stage("")
            if isinstance(error, Cancelled):
                self._ready()
                self.owner._toast("已取消安装")
            elif error:
                self._error(error)
            else:
                self._installed_package = plan.package
                action = "已升级" if plan.installed else "已安装"
                self._show(f"{action} {plan.package}  ·  {plan.version}", "正在刷新应用列表…", icon="object-select")
                if self.owner.view != "deb":
                    self.owner._toast(f"{action} {plan.package}", until_active=True)
            if not isinstance(error, Cancelled):
                self.owner.updates.catalog_changed(self.owner.apps, versions_changed=True)
            self.scan()
            self.owner.refresh()

        self.owner._background(lambda: install_deb(plan, progress), finished, keep_alive=True)

    def catalog_failed(self):
        if self._installed_package and not self.busy:
            self._retry_catalog = True
            self.note.set_text("安装已完成，未能刷新应用列表。")
            self.note.set_tooltip_text(self.note.get_text())
            self.action.set_label("重新扫描")
            self.action.set_visible(True)

    def catalog_changed(self, apps):
        if not self._installed_package or self.busy or self._detail:
            return
        matches = [app for app in apps if app.source == "apt" and
                   (app.package or "").split(":")[0] == self._installed_package]
        if matches:
            self.note.set_text("可以在应用列表中打开软件或创建桌面快捷方式。")
            self.action.set_label("查看应用")
            self.action.set_visible(True)
        elif self.action.get_visible() and not self._retry_catalog:
            self._ready()
        else:
            self.note.set_text("未发现图形启动器。部分软件只有命令行工具。")
            self.action.set_visible(False)
        self.note.set_tooltip_text(self.note.get_text())
        self._retry_catalog = False
