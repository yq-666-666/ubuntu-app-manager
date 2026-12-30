"""列出本机未接入 APT 的桌面应用及其独立发布渠道。"""
from __future__ import annotations

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from release_http import host
from release_sources import read_choices, save_choice
from ui_widgets import action_button, box, image_for, label, symbol


def _text(value, css="secondary"):
    widget = label(value, css)
    widget.set_wrap(True)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return widget


class ChannelWindow(Gtk.Window):
    """把自动检测、指定地址和关闭检查放在同一个逐应用设置中。"""
    def __init__(self, panel):
        super().__init__(title="更新渠道", transient_for=panel.owner, modal=True, destroy_with_parent=True)
        self.panel = panel
        self.groups = panel.groups
        self.set_default_size(710, 570)
        self.add_css_class("manager-dialog")
        self.add_css_class("channels")
        self.stack = Gtk.Stack()
        self.stack.set_vhomogeneous(False)
        self.stack.set_hhomogeneous(False)
        self.set_child(self.stack)
        self._build_list(panel.report.sources)
        self._build_editor()
        self.connect("close-request", self._closed)
        controller = Gtk.EventControllerKey()
        controller.connect("key-pressed", self._key)
        self.add_controller(controller)

    def _key(self, _, key, *_args):
        if key != Gdk.KEY_Escape:
            return False
        if self.stack.get_visible_child_name() == "list":
            self.close()
        else:
            self.stack.set_visible_child_name("list")
        return True

    def _closed(self, _):
        self.panel.channel_dialog = None
        return False

    def _build_list(self, statuses):
        page = box(12, vertical=True, css="channel-page")
        header = box(8)
        header.append(label("独立更新", "channel-title"))
        header.append(label(f"{len(statuses)} 个应用", "secondary", expand=True))
        self.search = Gtk.SearchEntry()
        self.search.set_property("placeholder-text", "查找应用或包名")
        self.search.connect("search-changed", self._filter)
        header.append(self.search)
        page.append(header)
        page.append(_text("这些 DEB 暂无可用的 APT 软件源。进入更新页时，管家会查询下方渠道。"
                          "系统软件源恢复后会优先使用 APT。"))
        self.list_error = _text("", "channel-error")
        self.list_error.set_visible(False)
        page.append(self.list_error)
        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, show_separators=True)
        rows.add_css_class("channel-list")
        rows.set_placeholder(_text("没有找到匹配的应用"))
        self.entries = []
        for status in sorted(statuses, key=lambda s: (s.state not in ("failed", "unknown", "cancelled"),
                                                       self.groups[s.target][0].name.casefold())):
            entry = self.groups[status.target][0]
            row = Gtk.ListBoxRow(selectable=False, activatable=False)
            content = box(12, css="channel-row")
            content.append(image_for(entry.icon, 34))
            words = box(4, vertical=True)
            words.set_hexpand(True)
            top = box(8)
            top.append(label(entry.name, "channel-name", truncate=True, expand=True))
            origin = status.source.label
            if status.source.manual:
                origin += " · 手动"
            if status.source.flavor:
                origin += " · " + status.source.flavor
            top.append(label(origin, "channel-kind"))
            words.append(top)
            detail = f"{status.target.package}   {status.current}"
            if status.source.url:
                detail += "  ·  " + host(status.source.url)
            words.append(label(detail, "secondary", truncate=True))
            failed = status.state in ("failed", "unknown", "cancelled")
            note = label(status.note, "channel-error" if failed else "channel-state", truncate=True)
            words.append(note)
            words.set_tooltip_text("\n".join(filter(None, (entry.name, status.note, status.source.url))))
            content.append(words)
            link = status.source.page
            if link:
                content.append(action_button("", lambda url=link: self._open(url), "flat",
                                             icon="web-browser", tooltip="打开发布网站\n" + link))
            content.append(action_button("设置", lambda s=status: self.edit(s), "channel-option",
                                         tooltip=f"设置 {entry.name} 的更新渠道"))
            row.set_child(content)
            rows.append(row)
            self.entries.append((row, (entry.name + " " + detail + " " + origin).casefold()))
        scroller.set_child(rows)
        page.append(scroller)
        self.stack.add_named(page, "list")

    def _filter(self, search):
        query = search.get_text().strip().casefold()
        for row, text in self.entries:
            row.set_visible(query in text)

    def _open(self, url):
        try:
            host(url)
            Gio.AppInfo.launch_default_for_uri(url, None)
        except (ValueError, GLib.Error) as exc:
            self.list_error.set_text("未能打开发布网站，" + str(exc))
            self.list_error.set_visible(True)

    def _build_editor(self):
        page = box(14, vertical=True, css="channel-page")
        back = action_button("返回渠道列表", lambda: self.stack.set_visible_child_name("list"),
                             "flat", icon="go-previous")
        back.set_halign(Gtk.Align.START)
        page.append(back)
        self.name = label("", "channel-title", truncate=True)
        page.append(self.name)
        self.summary = _text("")
        self.summary.set_selectable(True)
        page.append(self.summary)
        self.auto = Gtk.CheckButton(label="自动识别更新渠道")
        self.custom = Gtk.CheckButton(label="指定发布地址")
        self.off = Gtk.CheckButton(label="关闭此应用的独立更新检查")
        self.custom.set_group(self.auto)
        self.off.set_group(self.auto)
        page.append(self.auto)
        page.append(self.custom)
        self.address = Gtk.Entry(placeholder_text="https://github.com/owner/project", max_length=2048)
        self.address.set_hexpand(True)
        self.custom.bind_property("active", self.address, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        page.append(self.address)
        page.append(_text("支持 GitHub、GitLab 项目地址、含 DEB 链接的官网页面、更新清单或固定 DEB 直链。"
                          "请只填信任的 HTTPS 地址，避免使用含令牌的临时链接。"))
        page.append(self.off)
        self.error = _text("", "channel-error")
        page.append(self.error)
        self.save = action_button("保存并检查", self._save, "primary")
        self.save.set_halign(Gtk.Align.END)
        page.append(self.save)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(page)
        self.stack.add_named(scroll, "edit")

    def edit(self, status):
        self.current = status
        self.name.set_text(self.groups[status.target][0].name + "  ·  " + status.target.package)
        source = status.source
        self.summary.set_text("\n".join(filter(None, (source.label + "  ·  " + status.note, source.url))))
        self.error.set_text("")
        try:
            choice = read_choices().get(status.target.package, "")
        except OSError as exc:
            choice = ""
            self.error.set_text(str(exc))
        self.address.set_text("" if choice == "off" else choice)
        (self.off if choice == "off" else self.custom if choice else self.auto).set_active(True)
        self.stack.set_visible_child_name("edit")
        self.auto.grab_focus()

    def _save(self):
        value = "off" if self.off.get_active() else ""
        if self.custom.get_active():
            value = self.address.get_text().strip()
            if not value or value == "off":
                self.error.set_text("请填写更新地址，或选择自动识别")
                return
        try:
            save_choice(self.current.target.package, value)
        except (ValueError, OSError) as exc:
            self.error.set_text(str(exc))
            return
        self.close()
        self.panel.check()
