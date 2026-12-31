"""应用更新页面，耗时的检查、预演和安装均在线程中执行。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
import tempfile
import threading
from time import monotonic

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

import updates
import release_updates
from apt_updates import index_date, pending_configurations, pending_message
from release_http import Stopped
from release_view import ChannelWindow
from ui_widgets import accessible, action_button, app_icon, box, label, symbol


def size_text(size):
    if size is None:
        return "未知"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.1f} {unit}" if size < 100 and unit != "B" else f"{size:.0f} {unit}"
        size /= 1000


def estimate(items):
    if any(item.size is None for item in items):
        return "部分大小未知"
    return "约 " + size_text(sum(item.size for item in items))


def versions(item):
    return f"{item.current}  →  {item.available}" if item.current else f"新安装  {item.available}"


def old_index(stamp):
    return not stamp or (date.today() - date.fromisoformat(stamp)).days > 2


def _release_info(item, *, checked=False):
    release = item.external
    algorithm = release.asset.checksum.partition(":")[0]
    if algorithm in ("sha256", "sha512"):
        check = ("已核对" if checked else "将核对") + "发布方 " + algorithm.upper()
    else:
        check = "HTTPS 下载，发布方未提供 SHA-256 或 SHA-512"
    origin = "手动指定" if release.source.manual else "自动识别"
    return (f"{origin} · {release.source.label} · {item.target.package}\n"
            f"{release.source.url}\n下载域名  {release.download_host}\n{check}")


def confirmation(plan, groups):
    related = [u for u in plan.dependencies if u.target in groups]
    deps = [u for u in plan.dependencies if u.target not in groups]
    lines = []
    if related:
        lines.append("还会更新以下应用\n" + "\n".join(
            f"{groups[u.target][0].name}　{versions(u)}\n{u.target.package}" for u in related))
    for item in plan.items:
        entry = groups[item.target][0]
        source = item.origin or (item.reference if item.target.source == "apt" else "")
        info = f"{updates.channel(item.target)} · {item.target.package}"
        if item.external:
            info = _release_info(item, checked=True)
        elif item.target.source == "cli":
            info = (f"npm 全局包 · {item.target.package}\n{item.target.scope}\n"
                    f"包含命令　{'、'.join(entry.cli.npm.commands)}")
        elif source:
            info += f" · {source}"
        lines.append(f"{entry.name}　{versions(item)}\n{info}")
    added = sum(not item.current for item in deps)
    if deps:
        lines.append(f"同时处理 {len(deps)} 个依赖，其中新增 {added} 个\n" +
                     "\n".join(f"{u.target.package}　{versions(u)}" for u in deps))
    if plan.apt_changes:
        lines.append("APT 会保留你修改过的配置文件，不允许移除其他软件包。")
    if plan.files:
        lines.append("独立 DEB 不经过 APT 仓库签名验证，安装脚本会使用管理员权限运行。请确认你信任以上来源。")
    if any(item.target.source == "cli" for item in plan.items):
        lines.append("npm 会在对应的用户目录中安装上面列出的版本。安装脚本会以当前用户身份运行。")
    if any(item.target.source in {"snap", "flatpak"} for item in plan.items):
        lines.append("商店可能同时更新运行库，实际下载量以软件源为准。")
    all_changes = tuple(u for u in plan.items if not u.external) + plan.dependencies
    message = "独立安装包已下载并核对。" if plan.files else ""
    if all_changes:
        message += ("部分下载量未知。" if any(u.size is None for u in all_changes)
                    else f"下载量{estimate(all_changes)}。")
    if related:
        names = "、".join(groups[u.target][0].name for u in related[:4])
        more = f"等 {len(related)} 个应用" if len(related) > 4 else ""
        message += f"还会更新 {names}{more}。"
    if deps:
        message += f"还会处理 {len(deps)} 个依赖。"
    if all(item.target.source == "cli" for item in plan.items):
        message += "请先保存工作并退出相关命令行工具。"
    else:
        message += "请先保存工作。系统可能会请求授权，更新后请重新打开相关应用。"
    return message, "\n\n".join(lines)


class UpdateRow(Gtk.ListBoxRow):
    def __init__(self, panel, item):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        entry = panel.groups[item.target][0]
        row = box(10, css="app-row")
        self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.check.add_css_class("pick")
        accessible(self.check, f"选择 {entry.name}")
        self.check.connect("toggled", lambda button: panel.pick(item.target, button.get_active()))
        row.append(self.check)
        row.append(app_icon(entry, 39))
        identity = box(4, vertical=True)
        identity.set_valign(Gtk.Align.CENTER)
        head = box(7)
        head.append(label(entry.name, "app-name", truncate=True))
        if item.security:
            tag = symbol("security-high", 15)
            tag.add_css_class("security-mark")
            accessible(tag, "来自 Ubuntu 安全更新源")
            head.append(tag)
        identity.append(head)
        description = versions(item)
        if item.blocked:
            description = item.blocked + " · " + description
        identity.set_hexpand(True)
        if item.blocked:
            identity.append(label(item.blocked, "warning", truncate=True))
        else:
            version = box(6, css="app-caption")
            for part in [item.current, "→", item.available]:
                value = label(part, truncate=part != "→")
                if part != "→":
                    value.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                version.append(value)
            identity.append(version)
        info = "\n".join(filter(None, (entry.name, item.target.package, item.origin, item.reference,
                                        description, "来自 Ubuntu 安全更新源" if item.security else "")))
        identity.set_tooltip_text(info)
        row.append(identity)
        source = "npm 全局包" if item.target.source == "cli" else updates.channel(item.target)
        origin = label(item.external.source.label if item.external else source,
                       "source-pill", truncate=True)
        origin.add_css_class("src-external" if item.external else f"src-{item.target.source}")
        origin.set_valign(Gtk.Align.CENTER)
        origin.set_halign(Gtk.Align.START)
        if item.external:
            origin.set_tooltip_text(_release_info(item))
        origin_cell = box(0, css="update-channel")
        origin_cell.set_valign(Gtk.Align.CENTER)
        origin_cell.append(origin)
        row.append(origin_cell)
        row.append(label(size_text(item.size), "update-size", align=1))
        self.action = action_button("暂缓" if item.blocked else "更新",
                                    lambda: panel.prepare((item,)), "open-action",
                                    tooltip=item.blocked or f"更新 {entry.name} 到 {item.available}")
        row.append(self.action)
        self.set_child(row)


class UpdatePanel(Gtk.Box):
    def __init__(self, owner):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.owner = owner
        self.groups = {}
        self.rows = {}
        self.report = None
        self.selected = set()
        self.visible_items = ()
        self.stage = ""
        self.query = ""
        self.focus_target = None
        self._checked_cli = None
        self._local_count = None
        self._cached_apt = None
        self._syncing = False
        self._checked_at = 0
        self._index = ""
        self._status_detail = ""
        self._stop = threading.Event()
        self._downloads = None
        self.channel_dialog = None
        self.tools = box(9)
        self.online = action_button("联网检查", self.request_refresh, "outline", icon="view-refresh",
                                    tooltip="刷新 APT 软件源并检查应用更新")
        self.tools.append(self.online)
        self.apply = action_button("全部更新", self.prepare_visible, "primary")
        self.tools.append(self.apply)
        self.tools.set_visible(False)
        self._build_status()
        self.columns = box(10, css="column-bar")
        self.select_all = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.select_all.add_css_class("pick")
        accessible(self.select_all, "全选当前可更新的应用  Ctrl+Shift+A")
        self.select_all.connect("toggled", lambda *_: self.toggle_all())
        self.columns.append(self.select_all)
        self.summary = label("应用和版本", expand=True, truncate=True)
        self.columns.append(self.summary)
        self.columns.append(label("来源", "update-channel"))
        self.columns.append(label("下载量", "update-size", align=1))
        self.columns.append(label("操作", "update-action", align=.5))
        self.append(self.columns)
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("app-list")
        self.list_box.add_css_class("list-card")
        self.list_box.set_valign(Gtk.Align.START)
        self.list_box.set_sort_func(self._compare)
        self.scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroller.set_child(self.list_box)
        self.append(self.scroller)
        self.empty = box(10, vertical=True, css="empty")
        self.empty.set_valign(Gtk.Align.CENTER)
        self.empty.set_vexpand(True)
        self.empty_icon = symbol("software-update-available", 42)
        self.empty.append(self.empty_icon)
        self.empty_title = label("", "empty-title", align=.5, truncate=True)
        self.empty.append(self.empty_title)
        self.empty_note = label("", "secondary", align=.5)
        self.empty_note.set_wrap(True)
        self.empty_note.set_justify(Gtk.Justification.CENTER)
        self.empty.append(self.empty_note)
        self.reset = action_button("查看全部更新", lambda: owner.search.set_text(""), "outline")
        self.reset.set_halign(Gtk.Align.CENTER)
        self.empty.append(self.reset)
        self.append(self.empty)

    def _build_status(self):
        self.status = box(10, css="update-status")
        self.icon = symbol("dialog-information", 17)
        self.spinner = Gtk.Spinner()
        self.status.append(self.icon)
        self.status.append(self.spinner)
        words = box(5, vertical=True)
        words.set_valign(Gtk.Align.CENTER)
        self.note = label("", expand=True, truncate=True)
        self.progress = Gtk.ProgressBar()
        self.progress.set_visible(False)
        words.append(self.note)
        words.append(self.progress)
        self.status.append(words)
        self.channels = action_button("更新渠道", self.show_channels, "open-action",
                                      tooltip="可用渠道已自动生效，无需手动应用；点击可查看明细或一键忽略无法检查的应用")
        self.channels.set_visible(False)
        self.status.append(self.channels)
        self.cancel = action_button("取消", self.cancel_job, "open-action")
        self.cancel.set_visible(False)
        self.status.append(self.cancel)
        self.details = action_button("检查详情", self.show_details, "open-action")
        self.status.append(self.details)
        self.append(self.status)

    @property
    def busy(self):
        return self.stage in {"preview", "download", "install", "refresh"}

    @property
    def applying(self):
        return self.stage in {"install", "refresh"}

    @property
    def eligible(self):
        return tuple(u for u in self.visible_items if not u.blocked)

    def catalog_changed(self, apps, *, versions_changed=False):
        groups = updates.group_apps(apps)
        if not versions_changed and groups == self.groups:
            # 分类变化只影响搜索，保留已查到的版本和正在进行的检查。
            self.groups.update(groups)
            if self.owner.view == "updates" and not self.report:
                self.open()
            return
        self.groups = groups
        if self.focus_target not in groups:
            self.focus_target = None
        self._checked_cli = None
        self.report = None
        self._local_count = None
        self._cached_apt = None
        self.selected.clear()
        self._rebuild()
        if self.owner.view == "updates":
            self.open()
        elif self.owner.get_visible() and not self.stage:
            # 启动时仅查看本机索引，商店查询等用户进入更新页后再进行。
            targets = tuple(t for t in groups if t.source == "apt")
            if targets:
                def cached(report, error):
                    if not error and not report.errors and self.groups is groups and not self.report:
                        self._local_count = sum(not item.blocked for item in report.items)
                        self._cached_apt = (groups, report, monotonic())
                        self.update_badge()

                self.owner._background(lambda: updates.check_updates(targets), cached)

    def open(self):
        if self.owner.scanning and not self.owner.apps:
            return
        if not self.stage and (self.report is None or monotonic() - self._checked_at > 1800):
            self.check()

    def update_badge(self):
        badge = self.owner.nav_counts["updates"]
        complete = self.report and not self._checked_cli
        count = sum(not item.blocked for item in self.report.items) if complete else self._local_count
        badge.set_text("…" if self.stage else str(count) if count is not None else "")
        badge.set_tooltip_text("可更新的应用数" if complete else "仅统计本机 APT 索引，查看全部更新时检查其他来源")
        if count:
            badge.add_css_class("has-updates")
        else:
            badge.remove_css_class("has-updates")

    def _display(self, message, *, error=False, detail="", percent=None):
        self._status_detail = detail
        self.note.set_text(message)
        self.note.set_tooltip_text(message)
        self.icon.set_from_icon_name("dialog-warning-symbolic" if error else "dialog-information-symbolic")
        self.details.set_label("查看详情" if detail or error else "检查详情")
        self.details.set_visible(not self.stage)
        self.channels.set_visible(bool(not self.stage and self.report and self.report.sources))
        self.cancel.set_visible(self.stage in ("channels", "download", "refresh"))
        self.cancel.set_sensitive(not self._stop.is_set())
        self.icon.set_visible(not self.stage)
        self.spinner.set_visible(bool(self.stage))
        self.spinner.set_spinning(bool(self.stage))
        self.progress.set_visible(percent is not None)
        if percent is not None:
            self.progress.set_fraction(percent / 100)
        if error:
            self.status.add_css_class("check-error")
        else:
            self.status.remove_css_class("check-error")

    def _stage(self, name):
        if self.busy:
            self.owner._busy.discard(self)
        self.stage = name
        if self.busy:
            self.owner._busy.add(self)
        self.update_badge()
        self._sync()

    def _idle_status(self):
        if not self.report:
            return
        if self._checked_cli:
            message = "未能检查 npm 更新" if self.report.errors else "已检查 npm 全局包"
            self._display(f"{message}  ·  {self._checked_cli.package}", error=bool(self.report.errors))
            return
        parts = []
        if self.report.pending:
            parts.append(self.report.pending[0] + " 配置未完成，已暂停 APT / DEB 安装")
        if self.report.errors:
            parts.append("部分来源未能检查" if self.report.checked else "未能检查更新")

        checked_labels = []
        if "APT" in self.report.checked and not self.report.pending:
            checked_labels.append(f"APT（索引 {self._index}）" if self._index else "APT")
        checked_labels.extend(name for name in self.report.checked if name != "APT")
        if self.report.sources:
            resolved = sum(s.state in ("current", "ahead", "update") for s in self.report.sources)
            enabled = sum(s.state != "disabled" for s in self.report.sources)
            if resolved:
                checked_labels.append(f"{resolved} 个可用独立渠道")
            elif enabled == 0:
                parts.append("已忽略独立渠道")
        if checked_labels:
            parts.append("已检查 " + "、".join(checked_labels))
        if "APT" in self.report.checked and not self.report.pending and old_index(self._index):
            parts.append("建议联网检查")
        if self.report.local and not self.report.sources:
            parts.append(f"{len(self.report.local)} 个独立安装包无系统源")
        self._display("  ·  ".join(parts) or "当前没有可检查的应用",
                      error=bool(self.report.errors or self.report.pending))

    def show_channels(self):
        if not self.report or not self.report.sources or self.stage:
            return
        if self.channel_dialog is None:
            self.channel_dialog = ChannelWindow(self)
        self.channel_dialog.present()

    def apply_disabled_channels(self, packages: set[str]):
        """在内存中同步忽略的独立渠道，无需重新联网扫描。"""
        if not self.report or not packages:
            return
        from release_sources import Source
        from release_updates import Status
        new_sources = tuple(
            Status(s.target, s.current, Source("disabled", ""), "disabled",
                   "已关闭独立检查，系统软件源仍然有效", None)
            if s.target.package in packages else s
            for s in self.report.sources
        )
        new_items = tuple(
            item for item in self.report.items
            if not (item.external is not None and item.target.package in packages)
        )
        self.report = replace(self.report, items=new_items, sources=new_sources)
        self._rebuild()
        self._idle_status()

    def show_details(self):
        lines = [self._status_detail] if self._status_detail else []
        if self._checked_cli:
            lines.append(f"当前只检查所选的 npm 全局包\n{self._checked_cli.package}\n{self._checked_cli.scope}")
            lines.append("清空搜索框即可查看其他应用的更新。")
            lines.extend(self.report.errors)
            self.owner._show_info("更新详情", "\n\n".join(lines))
            return
        if self.report:
            if self.report.pending:
                lines.append(pending_message(self.report.pending))
            lines.extend(self.report.errors)
            if self.report.checked:
                lines.append("已检查　" + "、".join(self.report.checked))
            if "APT" in self.report.checked:
                date = f"上次成功刷新记录为 {self._index}。" if self._index else "没有最近的成功刷新记录。"
                lines.append("APT 使用本机软件源索引。" + date + "点击“联网检查”获取最新信息。"
                             "盾牌图标表示版本来自 Ubuntu 安全更新源。")
            if self.report.sources:
                lines.append("独立更新渠道\n" + "\n".join(
                    f"{self.groups[s.target][0].name} · {s.source.label}\n{s.note}" for s in self.report.sources))
            unknown = set(self.report.local) - {s.target for s in self.report.sources}
            if unknown:
                names = [f"{self.groups[t][0].name}（{t.package}）" for t in sorted(unknown)]
                lines.append("未找到可用软件源，无法检查以下应用\n" + "\n".join(names))
        lines.append("检查有菜单入口的 APT、独立 DEB、Snap、Flatpak 和已核实来源的命令行工具。"
                     "同一个软件包只列一次。独立 AppImage、网页应用和普通脚本不参与检查。"
                     "下载量不含额外依赖。")
        self.owner._show_info("更新详情", "\n\n".join(lines))

    @property
    def _cli_focus(self):
        return self.focus_target if self.focus_target and self.focus_target.source == "cli" else None

    def _sort_key(self, item):
        return (bool(item.blocked), self.groups[item.target][0].name.casefold(), item.target)

    def _compare(self, left, right, *_):
        a = self._sort_key(left.item)
        b = self._sort_key(right.item)
        return -1 if a < b else (1 if a > b else 0)

    def _upsert_item(self, item):
        if item.target not in self.groups:
            return
        existing = self.rows.get(item.target)
        if existing is not None:
            if existing.item == item:
                return
            self.list_box.remove(existing)
        row = UpdateRow(self, item)
        self.rows[item.target] = row
        self.list_box.append(row)
        self.list_box.invalidate_sort()
        self.filter(self.query)

    def check(self, *, result=None, force=False):
        if self.stage:
            return
        groups = self.groups
        focus = self._cli_focus
        targets = (focus,) if focus else tuple(groups)
        warm_apt = None
        if not force and not result and not focus and self._cached_apt is not None:
            cached_groups, cached_report, cached_at = self._cached_apt
            if cached_groups is groups and monotonic() - cached_at < 120:
                warm_apt = cached_report
        self._cached_apt = None
        self._stop = stop = threading.Event()

        def checked(report, error):
            self._stage("")
            if groups is not self.groups or (focus and focus != self._cli_focus):
                if self.owner.view == "updates" or result:
                    self.check(result=result, force=True)
                return
            self.report = report if not error else updates.Report(errors=(str(error) or type(error).__name__,))
            self._checked_cli = focus
            self._checked_at = monotonic()
            if not focus:
                self._index = index_date()
            self._rebuild()
            self._idle_status()
            if result:
                message, warning, detail = result
                if self.report.errors:
                    message += "  ·  有来源未能检查"
                self._display(message, error=warning or bool(self.report.errors), detail=detail)

        def show_progress(done, total):
            if not self.owner.disposed and self.stage == "channels" and self._stop is stop:
                self._display(f"正在检查独立更新渠道　{done}/{total}", percent=int(100 * done / total))
            return GLib.SOURCE_REMOVE

        def stream_item(item):
            if (not self.owner.disposed and self._stop is stop
                    and self.stage in ("check", "channels") and self.groups is groups):
                self._upsert_item(item)
            return GLib.SOURCE_REMOVE

        def on_status(status):
            if status.update is not None:
                GLib.idle_add(stream_item, status.update)

        if warm_apt is not None:
            self.report = warm_apt
            other_targets = tuple(t for t in targets if t.source != "apt")
            if not warm_apt.local and not other_targets:
                checked(warm_apt, None)
                return
            self._stage("channels" if warm_apt.local else "check")
            self._rebuild()
            if warm_apt.local:
                show_progress(0, len(warm_apt.local))
            else:
                self._display("正在检查商店和命令行工具更新…")
            progress = lambda done, total: GLib.idle_add(show_progress, done, total)

            def run_parallel():
                def run_other():
                    other = updates.check_updates(other_targets)
                    for item in other.items:
                        GLib.idle_add(stream_item, item)
                    return other

                if warm_apt.local and other_targets:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        rel_future = pool.submit(updates.check_releases, warm_apt, progress, stop, on_status=on_status)
                        other_future = pool.submit(run_other)
                        apt_rel = rel_future.result()
                        other = other_future.result()
                elif warm_apt.local:
                    apt_rel = updates.check_releases(warm_apt, progress, stop, on_status=on_status)
                    other = updates.Report()
                else:
                    apt_rel = warm_apt
                    other = run_other()
                return updates.Report(
                    items=apt_rel.items + other.items,
                    local=apt_rel.local,
                    checked=apt_rel.checked + other.checked,
                    errors=apt_rel.errors + other.errors,
                    sources=apt_rel.sources,
                    pending=apt_rel.pending,
                )

            self.owner._background(run_parallel, checked)
            return

        self._stage("check")
        self._display(f"正在检查 npm 全局包  ·  {focus.package}" if focus else "正在检查应用更新…")
        self.filter(self.query)

        def baseline(report, error):
            if error or not report.local or self.groups is not groups:
                checked(report, error)
                return
            self.report = report
            self._stage("channels")
            self._rebuild()
            show_progress(0, len(report.local))
            progress = lambda done, total: GLib.idle_add(show_progress, done, total)
            self.owner._background(
                lambda: updates.check_releases(report, progress, stop, on_status=on_status), checked
            )

        self.owner._background(lambda: updates.check_updates(targets), baseline)

    def _rebuild(self):
        desired = {}
        if self.report:
            for item in sorted(self.report.items, key=self._sort_key):
                desired[item.target] = item
        for target in list(self.rows):
            if target not in desired or self.rows[target].item != desired[target]:
                self.list_box.remove(self.rows.pop(target))
        for target, item in desired.items():
            if target not in self.rows:
                row = UpdateRow(self, item)
                self.rows[target] = row
                self.list_box.append(row)
        self.list_box.invalidate_sort()
        self.update_badge()
        self.filter(self.query)

    def _matches(self, target):
        if self.focus_target:
            return self.focus_target == target
        return any(e.matches(self.query) for e in self.groups[target])

    def filter(self, text, reset_scroll=False):
        self.query = text
        accessible(self.online, "重新检查当前 npm 全局包" if self._cli_focus else "刷新 APT 软件源并检查应用更新")
        if (self._checked_cli and self._checked_cli != self._cli_focus and not self.stage
                and self.owner.view == "updates"):
            self.check()
            return
        visible = []
        for target, row in self.rows.items():
            match = self._matches(target)
            row.set_visible(match)
            if match:
                visible.append(row.item)
        self.visible_items = tuple(visible)
        if reset_scroll:
            self.scroller.get_vadjustment().set_value(0)
        self.selected.intersection_update(item.target for item in self.eligible)
        self._sync()
        self.columns.set_visible(bool(visible))
        self.scroller.set_visible(bool(visible))
        self.empty.set_visible(not visible)
        if not visible:
            self._show_empty()

    def _show_empty(self):
        icon = "software-update-available"
        if self.stage:
            title, note = "正在处理", "可以继续浏览其他应用"
        elif not self.report:
            title, note = "准备检查更新", ""
        elif self.query:
            matched = {t for t in self.groups if self._matches(t)}
            source = next((s for s in self.report.sources if s.target in matched and len(matched) == 1), None)
            if source:
                title = self.groups[source.target][0].name + " · " + source.source.label
                note = source.note
                if source.state in ("failed", "unknown", "cancelled", "disabled"):
                    note += "。可在“更新渠道”中查看或设置。"
                    icon = "dialog-information"
                else:
                    icon = "object-select"
            elif matched and matched.issubset(self.report.local):
                title, note = "没有可用的软件源", "这些应用需要通过原来的安装渠道更新"
            elif matched and any(updates.channel(t) not in self.report.checked for t in matched):
                title, note = "未能确认该应用的版本", "请查看检查详情，稍后重试"
            elif self.focus_target in matched:
                title = self.groups[self.focus_target][0].name + " 暂未发现更新"
                note = ("已检查 npm 全局包，按 F5 可重新检查" if self.focus_target.source == "cli"
                        else "可点击“联网检查”获取最新信息")
                icon = "object-select"
            else:
                title, note = "没有匹配的更新", "请换个关键词，或查看全部更新"
        elif not self.groups:
            title, note = "没有可检查的应用", "支持 APT、独立 DEB、Snap、Flatpak 和可核实的 npm 全局包"
        elif self.report.errors:
            title, note = "部分来源未能检查", "请查看检查详情，确认网络和软件源后再试"
            icon = "dialog-warning"
        else:
            title, note = "暂未发现可用更新", "已自动检查系统源与可用独立渠道，可点击“联网检查”获取最新信息"
            icon = "object-select"
        self.empty_title.set_text(title)
        self.empty_note.set_text(note)
        self.empty_icon.set_from_icon_name(icon + "-symbolic")
        self.reset.set_visible(bool(self.query) and not self.stage)

    def _sync(self):
        self._syncing = True
        try:
            choices = self.eligible
            selected = tuple(u for u in choices if u.target in self.selected)
            for target, row in self.rows.items():
                enabled = not row.item.blocked and not self.stage
                row.check.set_sensitive(enabled)
                row.action.set_sensitive(enabled)
                row.check.set_active(target in self.selected)
            self.select_all.set_sensitive(bool(choices) and not self.stage)
            self.select_all.set_inconsistent(0 < len(selected) < len(choices))
            self.select_all.set_active(bool(choices) and len(selected) == len(choices))
            self.online.set_sensitive(bool(self.groups) and not self.stage)
            self.apply.set_sensitive(bool(choices) and not self.stage)
            if selected:
                title = f"更新所选 ({len(selected)})"
                caption = f"已选 {len(selected)} 项"
            else:
                title = f"更新匹配项 ({len(choices)})" if self.query else "全部更新"
                caption = "应用和版本"
            if choices:
                caption += "  ·  " + estimate(selected or choices)
            self.summary.set_text(caption)
            self.apply.set_visible(bool(choices))
            self.apply.set_label(title)
            if self.owner.view == "updates":
                self.owner.count.set_text(str(len(choices)))
                self.owner.count.set_visible(bool(self.report))
        finally:
            self._syncing = False

    def toggle_all(self):
        if self._syncing or self.stage:
            return
        eligible = {u.target for u in self.eligible}
        self.selected = set() if self.selected == eligible else eligible
        self._sync()

    def clear_selection(self):
        self.selected.clear()
        self._sync()

    def pick(self, target, active):
        if self._syncing or self.stage:
            return
        if active:
            self.selected.add(target)
        else:
            self.selected.discard(target)
        self._sync()

    def prepare_visible(self):
        self.prepare(tuple(u for u in self.eligible if not self.selected or u.target in self.selected))

    def _can_start(self):
        if self.stage:
            return False
        if self.owner._busy:
            self.owner._toast("已有软件管理任务，请先完成或取消等待")
            return False
        return True

    def request_refresh(self):
        if not self._can_start():
            return
        if self._cli_focus or not any(t.source == "apt" for t in self.groups):
            self.check()
            return
        self.owner._confirm("联网检查更新？", "将刷新系统的 APT 软件源索引，并重新检查应用。"
                            "系统可能会请求授权，这一步不会安装或升级软件。",
                            "联网检查", self._refresh_sources)

    def _refresh_sources(self):
        if not self._can_start():
            return
        self._stop = stop = threading.Event()
        self._stage("refresh")
        self._display("正在刷新软件源，请留意系统授权…")

        def finished(_, error):
            self._stage("")
            if isinstance(error, updates.Cancelled):
                if self.report is None:
                    self.check()
                else:
                    self._idle_status()
                self.owner._toast("已取消联网检查")
            elif error:
                self.check(result=("软件源未完全刷新，仍显示本机可用的结果", True, str(error)))
            else:
                self.check(result=(f"已刷新 APT 软件源  ·  {datetime.now():%H:%M}", False, ""))

        self.owner._background(lambda: updates.refresh_sources(stop), finished, keep_alive=True)

    def prepare(self, items):
        if not items or not self._can_start() or not set(items).issubset(self.eligible):
            return
        if self.report.pending and any(u.target.source == "apt" for u in items):
            self._display(self.report.pending[0] + " 配置未完成，已暂停本次更新",
                          error=True, detail=pending_message(self.report.pending))
            return
        external = tuple(u for u in items if u.external)
        if not external:
            self._preview(items)
            return
        detail = "\n\n".join(f"{self.groups[u.target][0].name}　{versions(u)}　{size_text(u.size)}\n"
                             + _release_info(u) for u in external)
        message = (f"将从下列渠道下载 {len(external)} 个 DEB（{estimate(external)}）。"
                   "请确认你信任这些来源。下载后会检查文件和依赖，安装前还会再次确认。")
        self.owner._confirm("下载独立更新？", message, "下载并检查", lambda: self._preview(items),
                            detail=detail)

    def _clear_downloads(self):
        if self._downloads:
            self._downloads.cleanup()
            self._downloads = None

    def cancel_job(self):
        if self.stage in ("channels", "download", "refresh"):
            self._stop.set()
            self._display("正在取消，请稍候…")

    def dispose(self):
        self._stop.set()
        self._clear_downloads()

    def _preview(self, items):
        if not self._can_start() or not set(items).issubset(self.eligible):
            return
        external = tuple(u for u in items if u.external)
        self._stop = stop = threading.Event()
        if external:
            try:
                self._downloads = tempfile.TemporaryDirectory(prefix="app-manager-updates-", dir="/tmp")
                directory = Path(self._downloads.name)
            except OSError as exc:
                self._display("无法创建临时目录", error=True, detail=str(exc))
                return
        self._stage("download" if external else "preview")
        self._display("正在核对更新渠道…" if external else "正在检查版本和依赖…")

        def show(message, percent):
            if not self.owner.disposed and self._stop is stop and not stop.is_set() and self.stage == "download":
                suffix = f"  {percent}%" if percent is not None else ""
                self._display(message + suffix, percent=percent)
            return GLib.SOURCE_REMOVE

        def job():
            if not external:
                return updates.prepare_updates(items)
            if pending := pending_configurations():
                raise OSError(pending_message(pending))
            release_updates.validate_sources(external)
            progress = lambda message, percent: GLib.idle_add(show, message, percent)
            files = release_updates.download(items, directory, progress, stop)
            if stop.is_set():
                raise Stopped("已取消")
            progress("正在核对安装包和依赖…", None)
            return updates.prepare_updates(items, files)

        def previewed(plan, error):
            self._stage("")
            if (error or stop.is_set() or self.report is None or self.owner.view != "updates"
                    or not set(items).issubset(self.eligible)):
                self._clear_downloads()
            if self.report is None:
                self.check()
                self.owner._toast("应用目录已变化，请重新选择更新项")
                return
            self._idle_status()
            if stop.is_set() or isinstance(error, Stopped):
                self.owner._toast("已取消下载，临时文件已清理")
                return
            if error:
                self._display("无法准备更新，请查看详情", error=True, detail=str(error) or type(error).__name__)
                if self.owner.view != "updates":
                    self.owner._toast("无法准备更新，请到应用更新页查看详情", error=True)
                return
            if self.owner.view != "updates" or not set(items).issubset(self.eligible):
                self.owner._toast("更新列表已切换，请重新选择应用")
                return
            title = f"更新 {len(items)} 个应用？" if len(items) > 1 else f"更新“{self.groups[items[0].target][0].name}”？"
            message, detail = confirmation(plan, self.groups)
            if plan.apt_changes and old_index(self._index):
                message += " 本机索引可能已过期，建议先联网检查。"
            self.owner._confirm(title, message, "开始更新", lambda: self._install(plan), detail=detail,
                                on_cancel=self._clear_downloads if external else None)

        self.owner._background(job, previewed, keep_alive=bool(external))

    def _install(self, plan):
        if not self._can_start():
            self._clear_downloads()
            return
        if not set(plan.items).issubset(self.eligible):
            self._clear_downloads()
            self.owner._toast("更新列表已变化，请重新确认", error=True)
            return
        self._stage("install")
        self._display("正在重新核对更新范围…")

        def show(message, percent):
            if not self.owner.disposed and self.stage == "install":
                suffix = f"  {percent}%" if percent is not None else ""
                self._display(message + suffix, percent=percent)
            return GLib.SOURCE_REMOVE

        def progress(message, percent):
            GLib.idle_add(show, message, percent)

        def finished(result, error):
            self._clear_downloads()
            self._stage("")
            total = len(plan.items)
            if error or result is None:
                result = updates.Result(0, (str(error) or type(error).__name__) if error else "未收到安装结果")
            if result.completed != total and not result.error and not result.cancelled:
                result = updates.Result(result.completed, "部分应用未能核实安装结果，请重新检查")
            if result.cancelled:
                message = "已取消授权"
            elif result.error:
                message = "更新未全部完成"
            else:
                message = f"已完成所选 {total} 项更新，请重新打开相关应用"
            if result.error and total > 1:
                message += f"  ·  已核实完成 {result.completed}/{total} 项"
            warning = bool(result.error) and not result.cancelled
            self.clear_selection()
            self.owner._toast(message, error=warning, until_active=True)
            self.check(result=(message, warning, result.error))
            self.owner.refresh()

        self.owner._background(lambda: updates.perform_updates(plan, progress), finished, keep_alive=True)
