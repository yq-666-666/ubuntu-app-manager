"""列出本机未接入 APT 的桌面应用及其独立发布渠道。"""
from __future__ import annotations

from dataclasses import replace

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from release_http import host
from release_sources import Source, read_choices, save_choice, save_choices
from ui_widgets import action_button, box, image_for, label, symbol

_WORKING_STATES = frozenset({"update", "current", "ahead", "pending"})
_UNAVAILABLE_STATES = frozenset({"failed", "unknown", "cancelled"})


def _text(value, css="secondary"):
    widget = label(value, css)
    widget.set_wrap(True)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return widget


def _status_bucket(state: str) -> str:
    if state in _WORKING_STATES:
        return "working"
    if state == "disabled":
        return "disabled"
    return "unavailable"


def _status_pill(state: str) -> Gtk.Label:
    if state == "update":
        text, css = "可用 · 有更新", "channel-pill-ok"
    elif state in ("current", "ahead"):
        text, css = "可用 · 已生效", "channel-pill-ok"
    elif state == "pending":
        text, css = "已恢复 · 待检查", "channel-pill-ok"
    elif state == "disabled":
        text, css = "已忽略", "channel-pill-muted"
    else:
        text, css = "暂不可用", "channel-pill-warn"
    pill = label(text, "channel-pill")
    pill.add_css_class(css)
    pill.set_valign(Gtk.Align.CENTER)
    return pill


class ChannelWindow(Gtk.Window):
    """把自动检测、指定地址和一键忽略放在清晰的分组管理视图中。"""
    def __init__(self, panel):
        super().__init__(title="独立更新渠道", transient_for=panel.owner, modal=True, destroy_with_parent=True)
        self.panel = panel
        self.groups = panel.groups
        self.filter_bucket = "all"
        self._statuses = list(panel.report.sources)
        self._restored_packages: set[str] = set()
        self._recheck_on_close = False
        self.set_default_size(760, 610)
        self.add_css_class("manager-dialog")
        self.add_css_class("channels")
        if panel.owner.has_css_class("night"):
            self.add_css_class("night")
        self.stack = Gtk.Stack()
        self.stack.set_vhomogeneous(False)
        self.stack.set_hhomogeneous(False)
        self.set_child(self.stack)
        self._build_list()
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
        if self._recheck_on_close:
            self._recheck_on_close = False
            self.panel.check()
        return False

    def _build_list(self):
        page = box(12, vertical=True, css="channel-page")
        header = box(8)
        header.append(label("独立更新渠道", "channel-title"))
        header.append(label(f"共 {len(self._statuses)} 个独立安装包", "secondary", expand=True))
        self.search = Gtk.SearchEntry()
        self.search.set_property("placeholder-text", "查找应用或包名")
        self.search.connect("search-changed", lambda *_: self._filter())
        header.append(self.search)
        page.append(header)

        guide = box(10, css="channel-guide")
        guide.append(symbol("object-select", 18))
        guide.append(_text(
            "标为「可用」的渠道已自动生效，发现新版本会直接显示在「应用更新」里，不需要你手动应用。"
            "标为「暂不可用」的应用一般没有公开自动更新源，可以直接忽略（只影响本软件，不影响系统），支持连续点选无需退出。",
            "channel-guide-text",
        ))
        page.append(guide)

        bar = box(8, css="channel-filter-bar")
        self.filter_buttons: dict[str, Gtk.ToggleButton] = {}
        first_chip = None
        for key, title in (
            ("all", "全部"),
            ("working", "可用已生效"),
            ("unavailable", "暂不可用"),
            ("disabled", "已忽略"),
        ):
            btn = Gtk.ToggleButton(label=title)
            btn.add_css_class("channel-chip")
            if first_chip is None:
                first_chip = btn
            else:
                btn.set_group(first_chip)
            btn.connect("clicked", lambda _, k=key: self.set_filter(k))
            self.filter_buttons[key] = btn
            bar.append(btn)
        self.filter_buttons["all"].set_active(True)
        spacer = box()
        spacer.set_hexpand(True)
        bar.append(spacer)
        self.ignore_unavailable = action_button(
            "一键忽略暂不可用",
            self._ignore_all_unavailable,
            "outline",
            tooltip="关闭这些无法自动检查的应用，加快以后打开更新页的速度（随时可恢复）",
        )
        bar.append(self.ignore_unavailable)
        page.append(bar)

        self.list_error = _text("", "channel-error")
        self.list_error.set_visible(False)
        page.append(self.list_error)

        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.rows_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, show_separators=True)
        self.rows_list.add_css_class("channel-list")
        self.rows_list.set_placeholder(_text("当前筛选下没有匹配的应用"))
        scroller.set_child(self.rows_list)
        page.append(scroller)
        self.stack.add_named(page, "list")
        self._rebuild_rows()

    def _rebuild_rows(self):
        while (child := self.rows_list.get_first_child()) is not None:
            self.rows_list.remove(child)

        counts = {"all": len(self._statuses), "working": 0, "unavailable": 0, "disabled": 0}
        self._unavailable_pkgs = []
        for s in self._statuses:
            bucket = _status_bucket(s.state)
            counts[bucket] += 1
            if bucket == "unavailable":
                self._unavailable_pkgs.append(s.target.package)

        self.filter_buttons["all"].set_label(f"全部 ({counts['all']})")
        self.filter_buttons["working"].set_label(f"可用已生效 ({counts['working']})")
        self.filter_buttons["unavailable"].set_label(f"暂不可用 ({counts['unavailable']})")
        self.filter_buttons["disabled"].set_label(f"已忽略 ({counts['disabled']})")
        self.ignore_unavailable.set_label(f"一键忽略暂不可用 ({len(self._unavailable_pkgs)})")
        self.ignore_unavailable.set_visible(bool(self._unavailable_pkgs))

        self.entries = []
        order_rank = {
            "update": 0, "current": 1, "ahead": 1, "pending": 1,
            "failed": 2, "unknown": 2, "cancelled": 2, "disabled": 3,
        }
        for status in sorted(
            self._statuses,
            key=lambda s: (order_rank.get(s.state, 2), self.groups[s.target][0].name.casefold()),
        ):
            entry = self.groups[status.target][0]
            bucket = _status_bucket(status.state)
            row = Gtk.ListBoxRow(selectable=False, activatable=False)
            content = box(12, css="channel-row")
            content.append(image_for(entry.icon, 34))
            words = box(4, vertical=True)
            words.set_hexpand(True)
            top = box(8)
            top.append(label(entry.name, "channel-name", truncate=True))
            top.append(_status_pill(status.state))
            sp = box()
            sp.set_hexpand(True)
            top.append(sp)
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

            failed = status.state in _UNAVAILABLE_STATES
            note = label(status.note, "channel-error" if failed else "channel-state", truncate=True)
            words.append(note)
            words.set_tooltip_text("\n".join(filter(None, (entry.name, status.note, status.source.url))))
            content.append(words)

            actions = box(4)
            actions.set_valign(Gtk.Align.CENTER)
            link = status.source.page
            if link:
                actions.append(action_button(
                    "", lambda url=link: self._open(url), "flat",
                    icon="web-browser", tooltip="打开发布网站\n" + link,
                ))
            if status.state == "disabled":
                toggle_btn = action_button(
                    "恢复", lambda pkg=status.target.package: self._quick_toggle(pkg, ""),
                    "channel-option", tooltip=f"恢复自动检查 {entry.name}（关闭窗口后核实）",
                )
            else:
                toggle_btn = action_button(
                    "忽略", lambda pkg=status.target.package: self._quick_toggle(pkg, "off"),
                    "channel-option", tooltip=f"不再自动检查 {entry.name}（仅影响本软件，系统 APT 源不受影响）",
                )
            actions.append(toggle_btn)
            actions.append(action_button(
                "设置", lambda s=status: self.edit(s), "channel-option",
                tooltip=f"自定义 {entry.name} 的更新地址",
            ))
            content.append(actions)
            row.set_child(content)
            self.rows_list.append(row)
            self.entries.append((row, bucket, (entry.name + " " + detail + " " + origin + " " + status.note).casefold()))

        self._filter()

    def set_filter(self, bucket: str):
        if bucket == self.filter_bucket:
            return
        self.filter_bucket = bucket
        self.filter_buttons[bucket].set_active(True)
        self._filter()

    def _filter(self):
        query = self.search.get_text().strip().casefold()
        for row, bucket, text in self.entries:
            bucket_ok = self.filter_bucket == "all" or bucket == self.filter_bucket
            row.set_visible(bucket_ok and query in text)

    def _quick_toggle(self, package: str, value: str):
        self.list_error.set_visible(False)
        try:
            save_choice(package, value)
        except (ValueError, OSError) as exc:
            self.list_error.set_text("保存失败：" + str(exc))
            self.list_error.set_visible(True)
            return
        if value == "off":
            self._restored_packages.discard(package)
            self._recheck_on_close = bool(self._restored_packages)
            self.panel.apply_disabled_channels({package})
            self._statuses = [
                replace(s, source=Source("disabled", ""), state="disabled",
                        note="已关闭独立检查，系统软件源仍然有效", update=None)
                if s.target.package == package else s
                for s in self._statuses
            ]
        else:
            self._restored_packages.add(package)
            self._recheck_on_close = True
            self._statuses = [
                replace(s, source=Source("unknown", ""), state="pending",
                        note="已恢复自动检查，关闭此窗口后自动核实", update=None)
                if s.target.package == package else s
                for s in self._statuses
            ]
        self._rebuild_rows()

    def _ignore_all_unavailable(self):
        packages = tuple(self._unavailable_pkgs)
        if not packages:
            return
        self.list_error.set_visible(False)
        try:
            save_choices({pkg: "off" for pkg in packages})
        except (ValueError, OSError) as exc:
            self.list_error.set_text("保存失败：" + str(exc))
            self.list_error.set_visible(True)
            return
        pkg_set = set(packages)
        self._restored_packages.difference_update(pkg_set)
        self._recheck_on_close = bool(self._restored_packages)
        self.panel.apply_disabled_channels(pkg_set)
        self._statuses = [
            replace(s, source=Source("disabled", ""), state="disabled",
                    note="已关闭独立检查，系统软件源仍然有效", update=None)
            if s.target.package in pkg_set else s
            for s in self._statuses
        ]
        self._rebuild_rows()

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
        self.auto = Gtk.CheckButton(label="自动识别更新渠道（推荐，默认已生效）")
        self.custom = Gtk.CheckButton(label="手动指定发布地址")
        self.off = Gtk.CheckButton(label="忽略此应用的独立更新检查")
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
        self._recheck_on_close = False
        self.close()
        self.panel.check()
