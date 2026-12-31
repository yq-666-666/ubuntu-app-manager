"""存储空间管理面板：环形磁盘概览、分级清理、虚拟环境与项目产物、久未使用、交互式空间分布、大文件与按应用。"""
from __future__ import annotations

import shlex
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from storage_charts import DiskRingChart, SplitUsageBar, TreemapChart, TreemapItem, treemap_dot_css_index
from storage_rules import (
    LARGE_FILE_CATEGORIES,
    PROTECTED,
    REVIEW,
    SAFE,
    SAFETY_LABELS,
    describe_path,
)
from storage_scan import (
    AppStorageItem,
    CleanupItem,
    DevArtifactItem,
    DirEntryInfo,
    DormantFolderItem,
    LargeFileItem,
    ScanCancelled,
    StorageReport,
    apply_cleanup_to_report,
    load_storage_snapshot,
    save_storage_snapshot,
    execute_cleanup_item,
    folder_insights,
    list_directory_entries,
    scan_storage,
    trash_user_paths,
)
from ui_widgets import accessible, action_button, box, image_for, label, symbol
from update_view import size_text


_CLEANUP_GROUPS = (
    ("safe_cache", "放心清理 · 应用与浏览器缓存", "自动重建，不影响账号、书签与文档", "dot-safe"),
    ("safe_dev", "放心清理 · 开发与包管理器缓存", "不影响已有环境和程序，按需重新下载", "dot-safe"),
    ("system", "系统级清理（需管理员授权）", "清理系统包缓存、过旧日志与停用的 Snap 旧版", "dot-system"),
    ("review", "按需清理 · 建议先核对", "回收站、遗留安装包与疑似旧版备份", "dot-review"),
)

_ARTIFACT_FILTERS = (
    ("all", "全部产物"),
    ("env", "虚拟环境"),
    ("ide", "IDE 索引与缓存"),
    ("build", "构建与依赖"),
)

_DORMANT_FILTERS = (
    (30, "30 天以上"),
    (60, "60 天以上"),
    (90, "90 天以上"),
    (180, "半年以上"),
)

_APP_FILTERS = (
    ("all", "全部软件"),
    ("cache", "有可清缓存"),
    ("dormant", "30 天未活跃"),
    ("leftover", "未在已装列表"),
)


def _display_home_path(path: Path, home: Path) -> str:
    try:
        rel = path.relative_to(home)
        return "~" if not rel.parts else "~/" + "/".join(rel.parts)
    except ValueError:
        return str(path)


def _format_dormant(days: int) -> str:
    if days <= 0:
        return "今日活跃"
    if days == 1:
        return "1 天前活跃"
    if days < 365:
        return f"{days} 天前活跃"
    years = days / 365.0
    return f"约 {years:.1f} 年前活跃"


def _pill(text: str, css: str, tooltip: str = "") -> Gtk.Label:
    tag = label(text, "storage-pill")
    tag.add_css_class(css)
    tag.set_valign(Gtk.Align.CENTER)
    if tooltip:
        tag.set_tooltip_text(tooltip)
    return tag


def _dot(css: str) -> Gtk.Box:
    dot = Gtk.Box()
    dot.add_css_class("storage-dot")
    dot.add_css_class(css)
    dot.set_valign(Gtk.Align.CENTER)
    return dot


def _icon_badge(icon_name: str, css: str = "badge-neutral", *, size: int = 18) -> Gtk.Box:
    wrap = box(css="storage-icon-box")
    wrap.add_css_class(css)
    wrap.set_valign(Gtk.Align.CENTER)
    wrap.set_halign(Gtk.Align.CENTER)
    ic = symbol(icon_name, size)
    ic.set_halign(Gtk.Align.CENTER)
    ic.set_valign(Gtk.Align.CENTER)
    wrap.append(ic)
    return wrap


def _placeholder(size_group: Gtk.SizeGroup) -> Gtk.Box:
    slot = Gtk.Box()
    slot.set_valign(Gtk.Align.CENTER)
    size_group.add_widget(slot)
    return slot


class CleanupRow(Gtk.ListBoxRow):
    def __init__(
        self,
        panel: StoragePanel,
        item: CleanupItem,
        checked: bool,
        *,
        groups: tuple[Gtk.SizeGroup, Gtk.SizeGroup, Gtk.SizeGroup] | None = None,
        reserve_open: bool = False,
    ):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        row = box(14, css="storage-row")

        self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.check.add_css_class("pick")
        self.check.set_active(checked)
        accessible(self.check, f"勾选 {item.title}")
        self.check.connect("toggled", lambda btn: panel.toggle_cleanup(item.id, btn.get_active()))
        row.append(self.check)

        badge_css = (
            "badge-danger" if item.action_kind == "empty_trash" else
            "badge-system" if item.action_kind == "command" else
            "badge-safe" if item.safety == SAFE else "badge-review"
        )
        row.append(_icon_badge(item.icon, badge_css))

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)
        head = box(8)
        head.append(label(item.title, "app-name", truncate=True))
        if item.action_kind == "command":
            head.append(_pill("需授权", "pill-system", "执行系统命令时会弹出授权提示"))
        elif item.action_kind == "empty_trash":
            head.append(_pill("永久释放", "pill-danger", "清空回收站不可撤销"))
        info.append(head)

        caption_text = item.summary
        if item.location_hint:
            caption_text = f"{item.location_hint}  ·  {caption_text}"
        info.append(label(caption_text, "app-caption", expand=True, truncate=True))

        tip_lines = [item.title, f"大小：{size_text(item.size)}", f"说明：{item.summary}", f"影响：{item.impact}"]
        if item.paths:
            tip_lines.append("路径：\n" + "\n".join(str(p) for p in item.paths[:6]))
            if len(item.paths) > 6:
                tip_lines.append(f"… 共 {len(item.paths)} 项")
        elif item.command:
            tip_lines.append("命令：" + shlex.join(item.command))
        info.set_tooltip_text("\n".join(tip_lines))
        row.append(info)

        size_lbl = label(size_text(item.size), "storage-size", align=1)
        if groups:
            groups[0].add_widget(size_lbl)
        row.append(size_lbl)

        actions = box(6)
        actions.set_valign(Gtk.Align.CENTER)
        if item.paths or item.location_hint:
            open_target = item.paths[0] if item.paths else Path(item.location_hint)
            if open_target.is_file():
                open_target = open_target.parent
            open_btn = action_button(
                "", lambda p=open_target: panel.open_location(p),
                "icon-button", icon="folder-open", tooltip=f"打开位置：{open_target}",
            )
            if groups:
                groups[1].add_widget(open_btn)
            actions.append(open_btn)
        elif reserve_open and groups:
            actions.append(_placeholder(groups[1]))
        btn_label = "清空" if item.action_kind == "empty_trash" else "清理"
        self.action = action_button(
            btn_label, lambda: panel.confirm_cleanup([item]), "outline",
            tooltip=f"{btn_label} {item.title}",
        )
        if groups:
            groups[2].add_widget(self.action)
        actions.append(self.action)
        row.append(actions)
        self.set_child(row)


class DevArtifactRow(Gtk.ListBoxRow):
    def __init__(
        self,
        panel: StoragePanel,
        item: DevArtifactItem,
        home: Path,
        *,
        groups: tuple[Gtk.SizeGroup, Gtk.SizeGroup, Gtk.SizeGroup] | None = None,
        reserve_cmd: bool = False,
    ):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        row = box(14, css="storage-row")
        icon_map = {
            "conda_env": ("utilities-terminal", "badge-protected"),
            "venv": ("utilities-terminal", "badge-protected"),
            "vscode_db": ("edit-find", "badge-safe"),
            "build_cache": ("folder", "badge-safe"),
            "node_modules": ("package-x-generic", "badge-review"),
            "rust_target": ("applications-engineering", "badge-safe"),
            "cmake_build": ("applications-engineering", "badge-safe"),
        }
        icon_name, badge_css = icon_map.get(item.kind, ("utilities-terminal", "badge-neutral"))
        row.append(_icon_badge(icon_name, badge_css))

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)

        head = box(8)
        head.append(label(item.name, "app-name", truncate=True))
        head.append(_pill(item.kind_label, "pill-safe" if item.safety == SAFE else "pill-muted", item.rebuild_hint))
        if item.dormant_days >= 30:
            head.append(_pill(f"{item.dormant_days} 天未动", "pill-review", "按内部文件最近修改时间估算"))
        info.append(head)

        rel_path = _display_home_path(item.path, home)
        meta_parts = [rel_path]
        if item.detail_meta:
            meta_parts.append(item.detail_meta)
        elif item.project_name:
            meta_parts.append(f"项目 {item.project_name}")
        meta_parts.append(item.rebuild_hint)
        info.append(label("  ·  ".join(meta_parts), "app-caption", expand=True, truncate=True))
        info.set_tooltip_text(
            f"{item.name}\n路径：{item.path}\n大小：{size_text(item.size)}\n"
            f"活跃状态：{_format_dormant(item.dormant_days)}\n说明：{item.summary}\n重建方式：{item.rebuild_hint}"
        )
        row.append(info)

        size_lbl = label(size_text(item.size), "storage-size", align=1)
        if groups:
            groups[0].add_widget(size_lbl)
        row.append(size_lbl)

        actions = box(6)
        actions.set_valign(Gtk.Align.CENTER)
        if item.kind == "conda_env":
            env_name = item.path.name
            cmd_str = f"conda env remove -n {shlex.quote(env_name)}"
            cmd_btn = action_button(
                "复制移除命令", lambda c=cmd_str: panel.copy_command(c), "quiet",
                tooltip=f"复制 {cmd_str} 到剪贴板（推荐用 Conda 原生命令移除）",
            )
            if groups:
                groups[1].add_widget(cmd_btn)
            actions.append(cmd_btn)
        elif reserve_cmd and groups:
            actions.append(_placeholder(groups[1]))
        actions.append(action_button(
            "", lambda p=item.path.parent: panel.open_location(p),
            "icon-button", icon="folder-open", tooltip=f"打开所在目录：{item.path.parent}",
        ))
        trash_btn = action_button(
            "移到回收站",
            lambda: panel.confirm_trash_entry(item.path, item.name, item.size, f"{item.summary}\n{item.rebuild_hint}"),
            "outline",
            tooltip=f"将 {item.name} 移到回收站",
        )
        if groups:
            groups[2].add_widget(trash_btn)
        actions.append(trash_btn)
        row.append(actions)
        self.set_child(row)


class DormantFolderRow(Gtk.ListBoxRow):
    def __init__(
        self,
        panel: StoragePanel,
        item: DormantFolderItem,
        home: Path,
        *,
        groups: tuple[Gtk.SizeGroup, Gtk.SizeGroup] | None = None,
    ):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        row = box(14, css="storage-row")
        row.append(_icon_badge("folder", "badge-review"))

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)

        head = box(8)
        name_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        name_btn.add_css_class("storage-name-link")
        name_lbl = label(item.name, "app-name", truncate=True)
        name_lbl.set_max_width_chars(34)
        name_btn.set_child(name_lbl)
        name_btn.set_tooltip_text(f"在「空间分布」中查看 {item.name} 内部")
        name_btn.connect("clicked", lambda *_: panel.jump_to_directory(item.path))
        head.append(name_btn)
        head.append(_pill(f"{item.dormant_days} 天未改动", "pill-review", "按内部最近文件修改时间估算"))
        if item.internal_artifact_count > 0 and item.internal_cleanable_size > 0:
            head.append(_pill(
                f"内含 {item.internal_artifact_count} 项可清 ({size_text(item.internal_cleanable_size)})",
                "pill-safe",
                "该目录内部包含可单独清理的缓存、虚拟环境或构建产物",
            ))
        info.append(head)

        try:
            when = datetime.fromtimestamp(item.last_modified).strftime("%Y-%m-%d")
        except (OSError, ValueError, OverflowError):
            when = ""
        rel_path = _display_home_path(item.path, home)
        parts = [rel_path]
        if when:
            parts.append(f"上次改动 {when}")
        parts.append(item.explanation.summary)
        info.append(label("  ·  ".join(parts), "app-caption", expand=True, truncate=True))
        info.set_tooltip_text(f"{item.path}\n大小：{size_text(item.size)}\n{item.explanation.impact}")
        row.append(info)

        size_lbl = label(size_text(item.size), "storage-size", align=1)
        if groups:
            groups[0].add_widget(size_lbl)
        row.append(size_lbl)

        actions = box(6)
        actions.set_valign(Gtk.Align.CENTER)
        view_btn = action_button(
            "查看内部", lambda p=item.path: panel.jump_to_directory(p), "open-action",
            tooltip=f"在「空间分布」中打开 {item.name}",
        )
        if groups:
            groups[1].add_widget(view_btn)
        actions.append(view_btn)
        actions.append(action_button(
            "", lambda p=item.path: panel.open_location(p),
            "icon-button", icon="folder-open", tooltip=f"在文件管理器中打开 {item.path}",
        ))
        actions.append(action_button(
            "",
            lambda: panel.confirm_trash_entry(item.path, item.name, item.size, item.explanation.impact),
            "icon-button", icon="user-trash",
            tooltip=f"将 {item.name} 移到回收站（请先确认内部不再需要）",
        ))
        actions.get_last_child().add_css_class("danger-icon")
        row.append(actions)
        self.set_child(row)


class DirRow(Gtk.ListBoxRow):
    def __init__(
        self,
        panel: StoragePanel,
        entry: DirEntryInfo,
        parent_size: int,
        color_idx: int | None,
        *,
        reserve_enter: bool = False,
    ):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.entry = entry
        row = box(14, css="storage-row")

        dot_css = f"tm-dot-{treemap_dot_css_index(color_idx)}" if color_idx is not None else "dot-muted"
        row.append(_dot(dot_css))

        icon_name = "emblem-symbolic-link" if entry.is_symlink else ("folder" if entry.is_dir else "text-x-generic")
        icon = symbol(icon_name, 20)
        if entry.is_hidden:
            icon.add_css_class("storage-hidden-icon")
        row.append(icon)

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)

        head = box(8)
        if entry.is_dir:
            name_btn = Gtk.Button(valign=Gtk.Align.CENTER)
            name_btn.add_css_class("storage-name-link")
            name_lbl = label(entry.name, "app-name", truncate=True)
            name_lbl.set_max_width_chars(34)
            name_btn.set_child(name_lbl)
            name_btn.set_tooltip_text(f"点击查看 {entry.name} 内部占用")
            name_btn.connect("clicked", lambda *_: panel.enter_directory(entry.path))
            head.append(name_btn)
        else:
            head.append(label(entry.name, "app-name", truncate=True))

        if entry.is_symlink:
            head.append(_pill("符号链接", "pill-muted", "指向其他位置的快捷链接，不计入重复空间"))
        elif entry.explanation.safety == SAFE:
            head.append(_pill("可放心清理", "pill-safe", entry.explanation.impact))
        elif entry.protected:
            head.append(_pill("受保护", "pill-protected", entry.explanation.impact))
        elif entry.is_hidden:
            head.append(_pill("隐藏", "pill-muted", "以点号开头的隐藏目录或文件"))
        info.append(head)

        desc = f"{entry.explanation.title}  ·  {entry.explanation.summary}"
        info.append(label(desc, "app-caption", expand=True, truncate=True))
        info.set_tooltip_text(f"{entry.path}\n{entry.explanation.summary}\n{entry.explanation.impact}")
        row.append(info)

        metric = box(2, vertical=True, css="storage-metric")
        metric.set_valign(Gtk.Align.CENTER)
        size_str = "< 512 KB" if (entry.is_dir and entry.size == 0 and not entry.is_symlink) else size_text(entry.size)
        metric.append(label(size_str, "storage-size", align=1))
        ratio = (entry.size / parent_size) if parent_size > 0 else 0.0
        pct = f"占 {ratio * 100:.1f}%" if ratio >= 0.005 else ("< 0.5%" if entry.size > 0 else "—")
        metric.append(label(pct, "storage-size-sub", align=1))
        row.append(metric)

        actions = box(6)
        actions.set_valign(Gtk.Align.CENTER)
        if entry.is_dir:
            actions.append(action_button(
                "进入", lambda: panel.enter_directory(entry.path), "open-action",
                tooltip=f"进入 {entry.name} 查看子项",
            ))
        elif reserve_enter:
            slot = Gtk.Box()
            slot.add_css_class("storage-enter-slot")
            actions.append(slot)
        open_target = entry.path if entry.is_dir else entry.path.parent
        actions.append(action_button(
            "", lambda p=open_target: panel.open_location(p),
            "icon-button", icon="folder-open", tooltip=f"在文件管理器中打开 {open_target}",
        ))
        trash_btn = action_button(
            "", lambda: panel.confirm_trash_entry(entry.path, entry.name, entry.size, entry.explanation.impact),
            "icon-button", icon="user-trash",
            tooltip="受保护的关键目录或符号链接，禁止直接移除" if entry.protected else f"将 {entry.name} 移到回收站",
        )
        if entry.protected:
            trash_btn.set_sensitive(False)
        else:
            trash_btn.add_css_class("danger-icon")
        actions.append(trash_btn)
        row.append(actions)
        self.set_child(row)


class LargeFileRow(Gtk.ListBoxRow):
    def __init__(self, panel: StoragePanel, item: LargeFileItem, home: Path):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        row = box(14, css="storage-row")
        icon_map = {
            "installer": ("package-x-generic", "badge-review"),
            "archive": ("package-x-generic", "badge-system"),
            "media": ("video-x-generic", "badge-neutral"),
            "model": ("drive-harddisk", "badge-protected"),
            "log": ("text-x-generic", "badge-safe"),
            "other": ("text-x-generic", "badge-neutral"),
        }
        icon_name, badge_css = icon_map.get(item.category, ("text-x-generic", "badge-neutral"))
        row.append(_icon_badge(icon_name, badge_css))

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)
        head = box(8)
        name = label(item.path.name, "app-name", truncate=True)
        name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        head.append(name)
        head.append(_pill(LARGE_FILE_CATEGORIES.get(item.category, "其他"), "pill-muted"))
        if item.is_hidden:
            head.append(_pill("隐藏位置", "pill-review", "位于以点号开头的隐藏目录中"))
        info.append(head)

        try:
            when = datetime.fromtimestamp(item.modified).strftime("%Y-%m-%d")
        except (OSError, ValueError, OverflowError):
            when = ""
        rel_dir = _display_home_path(item.path.parent, home)
        caption = f"{rel_dir}  ·  {when}" if when else rel_dir
        info.append(label(caption, "app-caption", expand=True, truncate=True))
        info.set_tooltip_text(f"{item.path}\n大小：{size_text(item.size)}\n{item.explanation.impact}")
        row.append(info)

        row.append(label(size_text(item.size), "storage-size", align=1))
        actions = box(6)
        actions.set_valign(Gtk.Align.CENTER)
        actions.append(action_button(
            "", lambda: panel.open_location(item.path.parent),
            "icon-button", icon="folder-open", tooltip=f"打开所在文件夹：{item.path.parent}",
        ))
        actions.append(action_button(
            "移到回收站",
            lambda: panel.confirm_trash_entry(item.path, item.path.name, item.size, item.explanation.impact),
            "outline",
            tooltip=f"将 {item.path.name} 移到回收站",
        ))
        row.append(actions)
        self.set_child(row)


class AppStorageRow(Gtk.ListBoxRow):
    def __init__(
        self,
        panel: StoragePanel,
        item: AppStorageItem,
        home: Path,
        *,
        groups: tuple[Gtk.SizeGroup, Gtk.SizeGroup, Gtk.SizeGroup, Gtk.SizeGroup] | None = None,
        reserve_cache: bool = False,
        reserve_uninstall: bool = False,
    ):
        super().__init__(selectable=False, activatable=False, focusable=False)
        self.item = item
        row = box(14, css="storage-row")
        row.append(image_for(item.icon, 38))

        info = box(4, vertical=True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_hexpand(True)
        head = box(8)
        head.append(label(item.name, "app-name", truncate=True))
        if item.installed is False:
            head.append(_pill("未在已装列表", "pill-review", "当前应用目录中未检测到该应用，可能是历史残留或独立安装"))
        elif item.dormant_days >= 30:
            head.append(_pill(f"{item.dormant_days} 天未活跃", "pill-muted", "按应用数据文件最近修改时间估算"))
        info.append(head)

        meta_parts = []
        if item.source_label:
            meta_parts.append(item.source_label)
        if item.last_active > 0:
            meta_parts.append(_format_dormant(item.dormant_days))
        meta_parts.append(item.note)
        info.append(label("  ·  ".join(meta_parts), "app-caption", expand=True, truncate=True))
        paths_text = "\n".join(_display_home_path(p, home) for p in item.all_paths)
        info.set_tooltip_text(f"{item.name}\n总占用：{size_text(item.total_size)}\n涉及目录：\n{paths_text}")
        row.append(info)

        breakdown = box(5, vertical=True, css="storage-app-breakdown")
        breakdown.set_valign(Gtk.Align.CENTER)
        breakdown.set_hexpand(False)
        top_nums = box(10)
        top_nums.set_hexpand(True)
        if item.cache_size >= 1024 * 1024:
            top_nums.append(label(f"可清 {size_text(item.cache_size)}", "storage-cache-hint", align=0, expand=True))
        else:
            spacer = box()
            spacer.set_hexpand(True)
            top_nums.append(spacer)
        total_lbl = label(size_text(item.total_size), "storage-size", align=1)
        total_lbl.add_css_class("storage-size-compact")
        top_nums.append(total_lbl)
        breakdown.append(top_nums)
        split = SplitUsageBar(item.data_size, item.cache_size)
        split.set_tooltip_text(
            f"数据与配置：{size_text(item.data_size)}\n可安全清理缓存：{size_text(item.cache_size)}"
        )
        breakdown.append(split)
        if groups:
            groups[0].add_widget(breakdown)
        row.append(breakdown)

        actions = box(8)
        actions.set_valign(Gtk.Align.CENTER)
        first_dir = item.all_paths[0]
        loc_btn = action_button(
            "查看位置", lambda p=first_dir: panel.jump_to_directory(p),
            "quiet", tooltip=f"在「空间分布」中查看 {first_dir}",
        )
        if groups:
            groups[1].add_widget(loc_btn)
        actions.append(loc_btn)

        has_cache = bool(item.cache_paths and item.cache_size >= 1024 * 1024)
        if has_cache:
            cleanup_item = CleanupItem(
                id=f"app-cache:{item.key}",
                title=f"{item.name} 缓存",
                group="safe_cache",
                safety=SAFE,
                size=item.cache_size,
                summary=f"清理 {item.name} 的临时缓存目录（共 {len(item.cache_paths)} 处）。",
                impact="仅清理缓存，保留登录状态、设置和个人数据。建议先关闭该应用。",
                icon=item.icon,
                action_kind="trash",
                paths=item.cache_paths,
                location_hint=_display_home_path(item.cache_paths[0], home),
            )
            cache_btn = action_button(
                "仅清缓存", lambda ci=cleanup_item: panel.confirm_cleanup([ci]),
                "outline", tooltip=f"仅将 {item.name} 的缓存移到回收站（约 {size_text(item.cache_size)}）",
            )
            if groups:
                groups[2].add_widget(cache_btn)
            actions.append(cache_btn)
        elif reserve_cache and groups:
            actions.append(_placeholder(groups[2]))

        can_uninstall = bool(item.desktop_id and item.desktop_id in panel.owner.states)
        if can_uninstall:
            app_entry = panel.owner.states[item.desktop_id].entry
            uninstall_btn = action_button(
                "卸载…", lambda e=app_entry: panel.owner.uninstall(e),
                "uninstall-action", tooltip=f"调用应用管家的安全卸载流程卸载 {app_entry.name}",
            )
            if groups:
                groups[3].add_widget(uninstall_btn)
            actions.append(uninstall_btn)
        elif reserve_uninstall and groups:
            actions.append(_placeholder(groups[3]))
        row.append(actions)
        self.set_child(row)


class StoragePanel(Gtk.Box):
    def __init__(self, owner):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("storage-panel")
        self.owner = owner
        self.report: StorageReport | None = None
        self.active_tab = "cleanup"
        self.artifact_filter = "all"
        self.dormant_min_days = 30
        self.app_filter = "all"
        self.large_category = "all"
        self.current_dir: Path | None = None
        self.selected_ids: set[str] = set()
        self.query = ""
        self._scanning = False
        self._cleaning = False
        self._cancel = threading.Event()
        self._dir_entries: tuple[DirEntryInfo, ...] = ()
        self._scan_kwargs: dict = {}
        self._snapshot_path: Path | None = None
        self._row_size_groups: dict[str, tuple[Gtk.SizeGroup, ...]] = {}
        self._report_rev = 0
        self._tab_cache: dict[str, tuple[tuple, int, str, str]] = {}

        self._build_tools()
        self._build_scan_bar()

        self.page_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.canvas = box(20, vertical=True, css="storage-canvas")
        self.page_scroll.set_child(self.canvas)
        self.append(self.page_scroll)

        self._build_hero()
        self._build_subtabs()
        self._build_pages()

    @property
    def busy(self) -> bool:
        return self._cleaning

    def _build_tools(self):
        self.tools = box(8)
        self.pick_safe_btn = action_button(
            "勾选放心项", self.select_all_safe, "outline",
            tooltip="勾选全部「放心清理」项目（不含回收站和按需核对项）",
        )
        self.rescan_btn = action_button(
            "重新扫描", self._rescan_or_cancel, "outline", icon="view-refresh",
            tooltip="重新扫描磁盘与主目录占用  F5",
        )
        self.clean_selected_btn = action_button(
            "清理所选", self._clean_selected, "primary",
            tooltip="核对并清理已勾选的项目",
        )
        self.clean_selected_btn.set_sensitive(False)
        self.tools.append(self.pick_safe_btn)
        self.tools.append(self.rescan_btn)
        self.tools.append(self.clean_selected_btn)
        self.tools.set_visible(False)

    def _build_scan_bar(self):
        bar = self.scan_bar = box(10, css="update-status")
        self.scan_spinner = Gtk.Spinner(spinning=False)
        bar.append(self.scan_spinner)
        self.scan_label = label("", expand=True, truncate=True)
        bar.append(self.scan_label)
        self.scan_cancel = action_button("取消", self.cancel_scan, "open-action")
        bar.append(self.scan_cancel)
        bar.set_visible(False)
        self.append(bar)

    def _build_hero(self):
        card = self.overview = box(24, css="storage-hero")

        self.ring_chart = DiskRingChart()
        card.append(self.ring_chart)

        right = box(12, vertical=True)
        right.set_hexpand(True)
        right.set_valign(Gtk.Align.CENTER)

        top = box(10)
        self.vol_title = label("Ubuntu 磁盘空间", "storage-hero-title")
        top.append(self.vol_title)
        self.vol_badge = _pill("等待扫描", "pill-muted")
        top.append(self.vol_badge)
        spacer = box()
        spacer.set_hexpand(True)
        top.append(spacer)
        cap_box = box(8)
        cap_box.set_valign(Gtk.Align.BASELINE)
        self.vol_free = label("", "storage-free-figure")
        self.vol_numbers = label("正在准备读取磁盘空间…", "secondary")
        cap_box.append(self.vol_free)
        cap_box.append(self.vol_numbers)
        top.append(cap_box)
        right.append(top)

        legend = box(22, css="storage-legend")
        self.leg_safe = self._legend_item("dot-safe", "可放心清理", "—", "缓存、缩略图、开发包缓存和旧日志，清理后不丢个人文件", css="legend-safe")
        self.leg_review = self._legend_item("dot-review", "环境与核对项", "—", "虚拟环境、项目构建产物、回收站与旧备份", css="legend-review")
        self.leg_home = self._legend_item("dot-home", "主目录其余", "—", "个人文档、代码、模型数据与应用配置")
        self.leg_sys = self._legend_item("dot-system", "系统与其他", "—", "Ubuntu 系统文件、已装软件与系统缓存")
        for item_box, _val in (self.leg_safe, self.leg_review, self.leg_home, self.leg_sys):
            legend.append(item_box)
        right.append(legend)

        self.hero_note = label("扫描只读取大小与目录结构，所有清理都会先让你核对路径与影响。", "storage-hero-note", truncate=True)
        right.append(self.hero_note)

        card.append(right)
        self.canvas.append(card)

    def _legend_item(self, dot_css: str, title: str, initial: str, tip: str, *, css: str = "") -> tuple[Gtk.Box, Gtk.Label]:
        col = box(3, vertical=True, css="storage-legend-item")
        if css:
            col.add_css_class(css)
        col.set_tooltip_text(tip)
        head = box(6)
        head.append(_dot(dot_css))
        head.append(label(title, "secondary"))
        col.append(head)
        val = label(initial, "storage-legend-value")
        col.append(val)
        return col, val

    def _build_subtabs(self):
        bar = box(12, css="storage-tab-bar")
        switcher = box(3, css="view-switch")
        self.tab_buttons: dict[str, Gtk.ToggleButton] = {}
        tabs = (
            ("cleanup", "清理建议", "按安全等级分类，标明用途和清理影响"),
            ("envs", "环境与产物", "逐个查看 Conda/Python 虚拟环境、IDE 索引库与构建产物"),
            ("dormant", "久未使用", "找出 30 天以上未改动的冷置大文件夹，并提示其内部可清理项"),
            ("explore", "空间分布", "交互式热力图 + 逐层下钻，含目录内部智能诊断"),
            ("large", "大文件", "找出占用超过 50 MB 的大块头单个文件"),
            ("apps", "按应用", "汇总每个软件的空间占用、活跃度，支持仅清缓存或直达卸载"),
        )
        first = None
        for key, text, tip in tabs:
            btn = Gtk.ToggleButton(label=text)
            btn.add_css_class("storage-tab-btn")
            if first is None:
                first = btn
            else:
                btn.set_group(first)
            accessible(btn, tip)
            btn.connect("clicked", lambda _, k=key: self.set_tab(k))
            self.tab_buttons[key] = btn
            switcher.append(btn)
        self.tab_buttons["cleanup"].set_active(True)
        bar.append(switcher)
        spacer = box()
        spacer.set_hexpand(True)
        bar.append(spacer)
        self.sub_hint = label("", "secondary", truncate=True)
        bar.append(self.sub_hint)
        self.canvas.append(bar)

    def _make_empty_box(self, icon_name: str, title: str, note: str, *, margin: int = 36) -> tuple[Gtk.Box, Gtk.Label, Gtk.Label]:
        empty = box(10, vertical=True, css="empty")
        empty.set_valign(Gtk.Align.CENTER)
        empty.set_halign(Gtk.Align.CENTER)
        empty.set_margin_top(margin)
        empty.set_margin_bottom(margin)
        empty.append(symbol(icon_name, 40))
        title_lbl = label(title, "empty-title", align=0.5)
        note_lbl = label(note, "secondary", align=0.5)
        empty.append(title_lbl)
        empty.append(note_lbl)
        empty.set_visible(False)
        return empty, title_lbl, note_lbl

    def _build_pages(self):
        self.stack = Gtk.Stack(vexpand=True, hexpand=True, hhomogeneous=False, vhomogeneous=False)
        self.canvas.append(self.stack)

        # 1. 清理建议页
        self.cleanup_box = box(18, vertical=True, css="storage-list-wrap")
        self.stack.add_named(self.cleanup_box, "cleanup")

        # 2. 环境与产物页
        envs_page = box(14, vertical=True)
        env_bar = box(8, css="storage-filter-bar")
        self.env_filter_buttons: dict[str, Gtk.ToggleButton] = {}
        first_env = None
        for key, text in _ARTIFACT_FILTERS:
            btn = Gtk.ToggleButton(label=text)
            btn.add_css_class("storage-chip")
            if first_env is None:
                first_env = btn
            else:
                btn.set_group(first_env)
            btn.connect("clicked", lambda _, k=key: self.set_artifact_filter(k))
            self.env_filter_buttons[key] = btn
            env_bar.append(btn)
        self.env_filter_buttons["all"].set_active(True)
        env_spacer = box()
        env_spacer.set_hexpand(True)
        env_bar.append(env_spacer)
        self.clean_safe_artifacts_btn = action_button(
            "一键清理可重建索引/缓存", self._clean_safe_artifacts, "outline",
            tooltip="只清理可自动重建的 IDE 索引库与构建缓存，不碰虚拟环境",
        )
        self.clean_safe_artifacts_btn.set_visible(False)
        env_bar.append(self.clean_safe_artifacts_btn)
        envs_page.append(env_bar)

        self.envs_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.envs_list.add_css_class("app-list")
        self.envs_list.add_css_class("storage-group-list")
        envs_page.append(self.envs_list)
        self.envs_empty, self.envs_empty_title, self.envs_empty_note = self._make_empty_box(
            "utilities-terminal",
            "没有匹配的环境或项目产物",
            "当前筛选条件下未检测到 20 MB 以上的虚拟环境、IDE 索引库或构建目录。",
        )
        envs_page.append(self.envs_empty)
        self.stack.add_named(envs_page, "envs")

        # 3. 久未使用页
        dormant_page = box(14, vertical=True)
        dorm_bar = box(8, css="storage-filter-bar")
        self.dormant_filter_buttons: dict[int, Gtk.ToggleButton] = {}
        first_dorm = None
        for days, text in _DORMANT_FILTERS:
            btn = Gtk.ToggleButton(label=text)
            btn.add_css_class("storage-chip")
            if first_dorm is None:
                first_dorm = btn
            else:
                btn.set_group(first_dorm)
            btn.connect("clicked", lambda _, d=days: self.set_dormant_days(d))
            self.dormant_filter_buttons[days] = btn
            dorm_bar.append(btn)
        self.dormant_filter_buttons[30].set_active(True)
        dormant_page.append(dorm_bar)

        self.dormant_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.dormant_list.add_css_class("app-list")
        self.dormant_list.add_css_class("storage-group-list")
        dormant_page.append(self.dormant_list)
        self.dormant_empty, self.dormant_empty_title, self.dormant_empty_note = self._make_empty_box(
            "clock",
            "没有超过 30 天未改动的大文件夹",
            "可以切换上方天数筛选，或到「空间分布」按目录大小查看。",
        )
        dormant_page.append(self.dormant_empty)
        self.stack.add_named(dormant_page, "dormant")

        # 4. 空间分布（热力矩形图 + 目录内部智能诊断 + 逐层下钻）页
        explore_page = box(14, vertical=True)
        nav_bar = box(8, css="storage-breadcrumb-bar")
        self.up_btn = action_button("上一级", self._go_parent, "quiet", icon="go-up", tooltip="返回上一级目录")
        nav_bar.append(self.up_btn)
        self.breadcrumbs = box(4)
        self.breadcrumbs.set_hexpand(True)
        crumb_scroll = Gtk.ScrolledWindow(hexpand=True, vscrollbar_policy=Gtk.PolicyType.NEVER,
                                          hscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
        crumb_scroll.set_child(self.breadcrumbs)
        nav_bar.append(crumb_scroll)
        self.dir_banner_size = label("", "storage-size", align=1)
        nav_bar.append(self.dir_banner_size)
        self.open_cur_btn = action_button("打开文件夹", self._open_current_dir, "outline", icon="folder-open")
        nav_bar.append(self.open_cur_btn)
        explore_page.append(nav_bar)

        self.treemap = TreemapChart(self.enter_directory)
        self.treemap_frame = box(0, vertical=True, css="storage-treemap-card")
        self.treemap_frame.append(self.treemap)
        explore_page.append(self.treemap_frame)

        # 目录内部智能诊断横幅（仅在当前目录下发现虚拟环境/索引库/构建产物时出现）
        self.insight_bar = box(10, css="storage-insight-banner")
        self.insight_bar.append(symbol("dialog-information", 18))
        self.insight_label = label("", expand=True, truncate=True)
        self.insight_bar.append(self.insight_label)
        self.insight_view_btn = action_button("查看内部产物", self._jump_folder_insights, "open-action")
        self.insight_bar.append(self.insight_view_btn)
        self.insight_bar.set_visible(False)
        explore_page.append(self.insight_bar)

        self.dir_banner_text = label("", "storage-dir-note", expand=True, truncate=True)
        explore_page.append(self.dir_banner_text)

        self.dir_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.dir_list.add_css_class("app-list")
        self.dir_list.add_css_class("storage-group-list")
        explore_page.append(self.dir_list)
        self.explore_empty, self.explore_empty_title, self.explore_empty_note = self._make_empty_box(
            "folder",
            "该目录为空",
            "试试清空搜索，或点击「上一级」返回。",
        )
        explore_page.append(self.explore_empty)
        self.stack.add_named(explore_page, "explore")

        # 5. 大文件页
        large_page = box(14, vertical=True)
        filter_bar = box(8, css="storage-filter-bar")
        self.cat_buttons: dict[str, Gtk.ToggleButton] = {}
        first_cat = None
        for key, text in LARGE_FILE_CATEGORIES.items():
            btn = Gtk.ToggleButton(label=text)
            btn.add_css_class("storage-chip")
            if first_cat is None:
                first_cat = btn
            else:
                btn.set_group(first_cat)
            btn.connect("clicked", lambda _, k=key: self.set_large_category(k))
            self.cat_buttons[key] = btn
            filter_bar.append(btn)
        self.cat_buttons["all"].set_active(True)
        large_page.append(filter_bar)

        self.large_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.large_list.add_css_class("app-list")
        self.large_list.add_css_class("storage-group-list")
        large_page.append(self.large_list)
        self.large_empty, self.large_empty_title, self.large_empty_note = self._make_empty_box(
            "edit-find",
            "没有找到符合条件的大文件",
            "当前筛选条件下没有超过 50 MB 的单个文件，可切换上方分类查看。",
        )
        large_page.append(self.large_empty)
        self.stack.add_named(large_page, "large")

        # 6. 按应用页
        apps_page = box(14, vertical=True)
        app_bar = box(8, css="storage-filter-bar")
        self.app_filter_buttons: dict[str, Gtk.ToggleButton] = {}
        first_app = None
        for key, text in _APP_FILTERS:
            btn = Gtk.ToggleButton(label=text)
            btn.add_css_class("storage-chip")
            if first_app is None:
                first_app = btn
            else:
                btn.set_group(first_app)
            btn.connect("clicked", lambda _, k=key: self.set_app_filter(k))
            self.app_filter_buttons[key] = btn
            app_bar.append(btn)
        self.app_filter_buttons["all"].set_active(True)
        apps_page.append(app_bar)

        self.apps_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.apps_list.add_css_class("app-list")
        self.apps_list.add_css_class("storage-group-list")
        apps_page.append(self.apps_list)
        self.apps_empty, self.apps_empty_title, self.apps_empty_note = self._make_empty_box(
            "view-grid",
            "没有符合条件的软件记录",
            "可切换上方筛选条件，或在「空间分布」中手动浏览。",
        )
        apps_page.append(self.apps_empty)
        self.stack.add_named(apps_page, "apps")

        # 7. 空状态 / 首次扫描状态
        empty = box(10, vertical=True, css="empty")
        empty.set_valign(Gtk.Align.CENTER)
        empty.set_halign(Gtk.Align.CENTER)
        empty.set_margin_top(48)
        empty.set_margin_bottom(48)
        self.empty_icon = symbol("drive-harddisk", 42)
        empty.append(self.empty_icon)
        self.empty_title = label("正在分析存储空间…", "empty-title", align=0.5)
        self.empty_note = label("扫描只读取文件大小和结构，不会改动任何文件。", "secondary", align=0.5)
        empty.append(self.empty_title)
        empty.append(self.empty_note)
        self.stack.add_named(empty, "empty")
        self.stack.set_visible_child_name("empty")

    def open(self):
        if self.report is None and not self._scanning:
            if self._snapshot_path is not None or not self._scan_kwargs:
                cached = load_storage_snapshot(home=self._scan_kwargs.get("home"), path=self._snapshot_path)
                if cached is not None:
                    self.current_dir = cached.home
                    self._show_report(cached)
                    return
            self.scan()
        else:
            self._sync_header_tools()

    def _save_report(self, report):
        if self._snapshot_path is not None or (not self._scan_kwargs and report.home == Path.home().resolve()):
            save_storage_snapshot(report, self._snapshot_path)

    def _updated_report(self, report, moved_sizes, *, empty_first=False, refresh_system=False):
        # 后台任务只修改副本，GTK 仍可安全读取当前报告。
        updated = replace(report, dir_sizes=report.dir_sizes.copy(), dir_mtimes=report.dir_mtimes.copy())
        if empty_first:
            apply_cleanup_to_report(updated, emptied_trash=True)
        if moved_sizes or refresh_system:
            apply_cleanup_to_report(updated, removed_paths=tuple(moved_sizes), moved_sizes=moved_sizes,
                                    refresh_system=refresh_system)
        self._save_report(updated)
        return updated

    def dispose(self):
        self._cancel.set()

    def update_badge(self):
        badge = self.owner.nav_counts.get("storage")
        if badge is None:
            return
        badge.remove_css_class("storage-warn")
        badge.remove_css_class("storage-danger")
        if self._scanning or self._cleaning:
            badge.set_text("…")
            badge.set_tooltip_text("正在分析或清理存储空间")
            return
        if self.report is None:
            badge.set_text("")
            badge.set_tooltip_text("点击扫描 Ubuntu 存储空间")
            return
        vol = self.report.primary_volume
        if vol:
            badge.set_text(f"{vol.percent:.0f}%")
            badge.set_tooltip_text(f"系统盘已用 {vol.percent:.1f}%，可用 {size_text(vol.free)}")
            if vol.percent >= 90:
                badge.add_css_class("storage-danger")
            elif vol.percent >= 80:
                badge.add_css_class("storage-warn")
        else:
            badge.set_text("")

    def _rescan_or_cancel(self):
        if self._scanning:
            self.cancel_scan()
        else:
            self.scan()

    def cancel_scan(self):
        if self._scanning:
            self._cancel.set()
            self.scan_label.set_text("正在取消扫描…")

    def scan(self, *, home: Path | None = None, include_system: bool = True):
        if self._scanning or self._cleaning:
            return
        self._scanning = True
        self._cancel = threading.Event()
        cancel_ev = self._cancel
        apps_snapshot = tuple(self.owner.apps)
        self.scan_bar.set_visible(True)
        self.scan_spinner.set_spinning(True)
        self.scan_label.set_text("正在扫描主目录、虚拟环境与隐藏文件夹…")
        self.scan_cancel.set_visible(True)
        self.rescan_btn.set_label("取消扫描")
        self.clean_selected_btn.set_sensitive(False)
        self.pick_safe_btn.set_sensitive(False)
        if self.report is None:
            self.ring_chart.set_loading()
        self.update_badge()

        def on_progress(top_name: str, count: int, total_bytes: int):
            def update():
                if self._scanning and not self.owner.disposed:
                    self.scan_label.set_text(
                        f"正在扫描主目录… 当前：{top_name}（已检查 {count:,} 个文件，{size_text(total_bytes)}）"
                    )
                return GLib.SOURCE_REMOVE

            GLib.idle_add(update)

        def job():
            kwargs = dict(self._scan_kwargs)
            if home is not None:
                kwargs["home"] = home
            kwargs.setdefault("include_system", include_system)
            return scan_storage(
                installed_apps=apps_snapshot,
                cancel=cancel_ev,
                on_progress=on_progress,
                **kwargs,
            )

        self.owner._background(job, self._scan_finished)

    def _scan_finished(self, report: StorageReport | None, error: Exception | None):
        self._scanning = False
        self.scan_spinner.set_spinning(False)
        self.scan_bar.set_visible(False)
        self.rescan_btn.set_label("重新扫描")
        if isinstance(error, ScanCancelled):
            self.owner._toast("已取消存储扫描")
            self.update_badge()
            self._sync_header_tools()
            return
        if error or report is None:
            self.empty_title.set_text("存储空间扫描失败")
            self.empty_note.set_text(str(error or "请点击右上角重新扫描"))
            self.stack.set_visible_child_name("empty")
            self.owner._toast(f"存储扫描失败：{error}", error=True)
            self.update_badge()
            self._sync_header_tools()
            return

        self._save_report(report)
        self._show_report(report)

    def _show_report(self, report):
        self.report = report
        self._report_rev += 1
        self._tab_cache.clear()
        if self.current_dir is None or not self.current_dir.is_dir() or not self.current_dir.is_relative_to(report.home):
            self.current_dir = report.home
        valid_ids = {item.id for item in report.cleanup_items}
        self.selected_ids.intersection_update(valid_ids)
        self._render_overview()
        self.update_badge()
        self._refresh_current_tab(reset_scroll=False)
        self._sync_header_tools()

    def _render_overview(self):
        report = self.report
        if report is None:
            return
        vol = report.primary_volume
        safe_artifacts = sum(a.size for a in report.dev_artifacts if a.safety == SAFE)
        review_artifacts = sum(a.size for a in report.dev_artifacts if a.safety != SAFE)
        safe = report.safe_reclaimable + safe_artifacts
        review = report.review_reclaimable + review_artifacts
        home_other = max(0, report.home_total - safe - review)
        sys_other = max(0, (vol.used - report.home_total) if vol else 0)

        if vol:
            self.vol_title.set_text(vol.label)
            self.vol_free.set_text(f"可用 {size_text(vol.free)}")
            self.vol_numbers.set_text(f"已用 {size_text(vol.used)} / 共 {size_text(vol.total)}")
            for css in ("pill-safe", "pill-review", "pill-danger", "pill-muted"):
                self.vol_badge.remove_css_class(css)
            if vol.percent >= 90:
                self.vol_badge.add_css_class("pill-danger")
                self.vol_badge.set_text("空间告急")
            elif vol.percent >= 80:
                self.vol_badge.add_css_class("pill-review")
                self.vol_badge.set_text("建议清理")
            else:
                self.vol_badge.add_css_class("pill-safe")
                self.vol_badge.set_text("空间充足")

            total_ref = max(vol.total, 1)
            used_frac = min(1.0, vol.used / total_ref)
            parts_sum = max(safe + review + home_other + sys_other, 1)
            scale = used_frac / parts_sum
            self.ring_chart.set_data(vol.percent, [
                ("safe", safe * scale),
                ("review", review * scale),
                ("home", home_other * scale),
                ("system", sys_other * scale),
            ])

            notes = []
            if safe >= 100 * 1024 * 1024:
                notes.append(f"可放心清理约 {size_text(safe)}（含缓存与可重建索引）")
            if report.dev_artifacts:
                notes.append(f"发现 {len(report.dev_artifacts)} 项虚拟环境/项目产物")
            if report.dormant_folders:
                notes.append(f"{len(report.dormant_folders)} 个 30 天以上未改动的大文件夹")
            self.hero_note.set_text("  ·  ".join(notes) if notes else "系统缓存较干净，可切换「空间分布」或「大文件」排查。")

        if report.from_cache:
            age = int(time.time() - report.scanned_at)
            if age < 60:
                stamp = "刚刚"
            elif age < 3600:
                stamp = f"{age // 60} 分钟前"
            elif age < 86400:
                stamp = f"{age // 3600} 小时前"
            else:
                stamp = datetime.fromtimestamp(report.scanned_at).strftime("%Y-%m-%d %H:%M")
            self.hero_note.set_text(f"上次扫描：{stamp} · 点击右上角「重新扫描」可刷新最新占用")

        self.leg_safe[1].set_text(size_text(safe))
        self.leg_review[1].set_text(size_text(review))
        self.leg_home[1].set_text(size_text(home_other))
        self.leg_sys[1].set_text(size_text(sys_other))

    def set_tab(self, tab: str):
        if tab == self.active_tab:
            return
        self.active_tab = tab
        self.tab_buttons[tab].set_active(True)
        self._refresh_current_tab(reset_scroll=False)
        self._sync_header_tools()

    def set_artifact_filter(self, category: str):
        if category == self.artifact_filter:
            return
        self.artifact_filter = category
        self.env_filter_buttons[category].set_active(True)
        if self.active_tab == "envs":
            self._render_envs(reset_scroll=False)

    def set_dormant_days(self, days: int):
        if days == self.dormant_min_days:
            return
        self.dormant_min_days = days
        self.dormant_filter_buttons[days].set_active(True)
        if self.active_tab == "dormant":
            self._render_dormant(reset_scroll=False)

    def set_app_filter(self, mode: str):
        if mode == self.app_filter:
            return
        self.app_filter = mode
        self.app_filter_buttons[mode].set_active(True)
        if self.active_tab == "apps":
            self._render_apps(reset_scroll=False)

    def set_large_category(self, category: str):
        if category == self.large_category:
            return
        self.large_category = category
        self.cat_buttons[category].set_active(True)
        if self.active_tab == "large":
            self._render_large(reset_scroll=False)

    def _set_owner_count(self, value: int | None):
        if self.owner.view != "storage":
            return
        if value is None:
            self.owner.count.set_visible(False)
        else:
            self.owner.count.set_text(str(value))
            self.owner.count.set_visible(True)

    def filter(self, text: str, reset_scroll: bool = False):
        self.query = text.strip()
        if self.report is None:
            self._set_owner_count(None)
            return
        self._refresh_current_tab(reset_scroll=reset_scroll)
        self._sync_header_tools()

    def clear_selection(self):
        self.selected_ids.clear()
        self._tab_cache.pop("cleanup", None)
        if self.active_tab == "cleanup":
            self._render_cleanup(reset_scroll=False)
        self._sync_header_tools()

    def toggle_cleanup(self, item_id: str, checked: bool):
        if checked:
            self.selected_ids.add(item_id)
        else:
            self.selected_ids.discard(item_id)
        if "cleanup" in self._tab_cache:
            _old_key, cnt, hint, child = self._tab_cache["cleanup"]
            self._tab_cache["cleanup"] = (self._tab_state_key("cleanup"), cnt, hint, child)
        self._sync_header_tools()

    def select_all_safe(self):
        if self.report is None:
            return
        safe_ids = {
            item.id for item in self.report.cleanup_items
            if item.safety == SAFE and self._matches_cleanup(item)
        }
        if safe_ids and safe_ids.issubset(self.selected_ids):
            self.selected_ids.difference_update(safe_ids)
        else:
            self.selected_ids.update(safe_ids)
        self._tab_cache.pop("cleanup", None)
        self._render_cleanup(reset_scroll=False)
        self._sync_header_tools()

    def _sync_header_tools(self):
        has_report = self.report is not None and not self._scanning and not self._cleaning
        on_cleanup = self.active_tab == "cleanup"
        safe_items = [i for i in (self.report.cleanup_items if self.report else ()) if i.safety == SAFE]
        self.pick_safe_btn.set_visible(on_cleanup and bool(safe_items))
        self.pick_safe_btn.set_sensitive(has_report)
        if safe_items and {i.id for i in safe_items}.issubset(self.selected_ids):
            self.pick_safe_btn.set_label("取消勾选放心项")
        else:
            self.pick_safe_btn.set_label("勾选全部放心项")

        selected = self._selected_items()
        total = sum(i.size for i in selected)
        self.clean_selected_btn.set_visible(on_cleanup)
        self.clean_selected_btn.set_sensitive(has_report and bool(selected))
        self.clean_selected_btn.set_label(f"清理所选 ({size_text(total)})" if selected else "清理所选")
        self.rescan_btn.set_sensitive(not self._cleaning)

    def _selected_items(self) -> list[CleanupItem]:
        if self.report is None:
            return []
        return [item for item in self.report.cleanup_items if item.id in self.selected_ids]

    def _tab_state_key(self, tab: str) -> tuple:
        if tab == "cleanup":
            return (self._report_rev, self.query, frozenset(self.selected_ids))
        if tab == "envs":
            return (self._report_rev, self.query, self.artifact_filter)
        if tab == "dormant":
            return (self._report_rev, self.query, self.dormant_min_days)
        if tab == "explore":
            return (self._report_rev, self.query, self.current_dir)
        if tab == "large":
            return (self._report_rev, self.query, self.large_category)
        if tab == "apps":
            return (self._report_rev, self.query, self.app_filter)
        return (self._report_rev, self.query)

    def _cache_tab(self, tab: str, count: int, hint: str, child: str):
        self._tab_cache[tab] = (self._tab_state_key(tab), count, hint, child)

    def _refresh_current_tab(self, *, reset_scroll: bool):
        if self.report is None:
            self.stack.set_visible_child_name("empty")
            return
        tab = self.active_tab
        cached = self._tab_cache.get(tab)
        if cached is not None and cached[0] == self._tab_state_key(tab):
            _key, count, hint, child = cached
            self._set_owner_count(count)
            self.sub_hint.set_text(hint)
            self.stack.set_visible_child_name(child)
            if reset_scroll:
                self.page_scroll.get_vadjustment().set_value(0)
            return
        if tab == "cleanup":
            self._render_cleanup(reset_scroll=reset_scroll)
        elif tab == "envs":
            self._render_envs(reset_scroll=reset_scroll)
        elif tab == "dormant":
            self._render_dormant(reset_scroll=reset_scroll)
        elif tab == "explore":
            self._render_explore(reset_scroll=reset_scroll)
        elif tab == "large":
            self._render_large(reset_scroll=reset_scroll)
        elif tab == "apps":
            self._render_apps(reset_scroll=reset_scroll)
        if reset_scroll:
            self.page_scroll.get_vadjustment().set_value(0)

    def _clear_box(self, container: Gtk.Box):
        while (child := container.get_first_child()) is not None:
            container.remove(child)

    def _clear_list(self, listbox: Gtk.ListBox):
        while (child := listbox.get_first_child()) is not None:
            listbox.remove(child)

    def _matches_query(self, *fields: str) -> bool:
        if not self.query:
            return True
        hay = "\n".join(fields).casefold()
        return all(part in hay for part in self.query.casefold().split())

    def _matches_cleanup(self, item: CleanupItem) -> bool:
        return self._matches_query(
            item.title, item.summary, item.impact, item.location_hint, SAFETY_LABELS[item.safety],
        )

    def _new_groups(self, key: str, count: int) -> tuple[Gtk.SizeGroup, ...]:
        groups = tuple(Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(count))
        self._row_size_groups[key] = groups
        return groups

    def _render_cleanup(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        self._clear_box(self.cleanup_box)
        matched = [item for item in report.cleanup_items if self._matches_cleanup(item)]
        self._set_owner_count(len(matched))
        hint = "用户缓存先移入回收站（可撤销），系统清理需授权"
        self.sub_hint.set_text(hint)
        if not matched:
            self.empty_icon.set_from_icon_name("object-select-symbolic")
            self.empty_title.set_text("没有匹配的清理建议" if self.query else "目前很干净，没有发现大型可清理缓存")
            self.empty_note.set_text("可切换到「环境与产物」或「久未使用」深入排查。" if not self.query else "请尝试其他关键词。")
            self.stack.set_visible_child_name("empty")
            self._cache_tab("cleanup", 0, hint, "empty")
            return

        groups = self._new_groups("cleanup", 3)
        any_open = any(i.paths or i.location_hint for i in matched)
        for group_key, title, subtitle, dot_css in _CLEANUP_GROUPS:
            group_items = [i for i in matched if i.group == group_key]
            if not group_items:
                continue
            group_total = sum(i.size for i in group_items)
            section = box(8, vertical=True)
            head = box(9, css="storage-group-head")
            head.append(_dot(dot_css))
            head.append(label(title, "storage-group-title"))
            head.append(label(subtitle, "secondary", expand=True, truncate=True))
            head.append(label(size_text(group_total), "storage-group-size", align=1))
            section.append(head)

            listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            listbox.add_css_class("app-list")
            listbox.add_css_class("storage-group-list")
            for item in group_items:
                listbox.append(CleanupRow(
                    self, item, item.id in self.selected_ids,
                    groups=groups, reserve_open=any_open,
                ))
            section.append(listbox)
            self.cleanup_box.append(section)

        self.stack.set_visible_child_name("cleanup")
        self._cache_tab("cleanup", len(matched), hint, "cleanup")

    def _matches_artifact_filter(self, item: DevArtifactItem) -> bool:
        if self.artifact_filter == "all":
            return True
        if self.artifact_filter == "env":
            return item.kind in {"conda_env", "venv"}
        if self.artifact_filter == "ide":
            return item.kind in {"vscode_db", "build_cache"}
        if self.artifact_filter == "build":
            return item.kind in {"node_modules", "rust_target", "cmake_build"}
        return True

    def _render_envs(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        matched = [
            a for a in report.dev_artifacts
            if self._matches_artifact_filter(a)
            and self._matches_query(a.name, a.kind_label, a.project_name, str(a.path), a.detail_meta, a.summary)
        ]
        self._set_owner_count(len(matched))
        total = sum(a.size for a in matched)
        safe_artifacts = [a for a in matched if a.safety == SAFE]
        self.clean_safe_artifacts_btn.set_visible(bool(safe_artifacts))
        if safe_artifacts:
            self.clean_safe_artifacts_btn.set_label(
                f"一键清理可重建索引/缓存 ({size_text(sum(a.size for a in safe_artifacts))})"
            )
        hint = f"共 {len(matched)} 项虚拟环境与项目产物（合计 {size_text(total)}），不触碰项目源码"
        self.sub_hint.set_text(hint)

        self._clear_list(self.envs_list)
        self.envs_list.set_visible(bool(matched))
        self.envs_empty.set_visible(not matched)
        if not matched:
            self.stack.set_visible_child_name("envs")
            self._cache_tab("envs", 0, hint, "envs")
            return
        groups = self._new_groups("envs", 3)
        any_conda = any(a.kind == "conda_env" for a in matched)
        for item in matched:
            self.envs_list.append(DevArtifactRow(
                self, item, report.home, groups=groups, reserve_cmd=any_conda,
            ))
        self.stack.set_visible_child_name("envs")
        self._cache_tab("envs", len(matched), hint, "envs")

    def _clean_safe_artifacts(self):
        if self.report is None or self._cleaning or self._scanning:
            return
        targets = [
            a for a in self.report.dev_artifacts
            if a.safety == SAFE
            and self._matches_artifact_filter(a)
            and self._matches_query(a.name, a.kind_label, a.project_name, str(a.path), a.detail_meta, a.summary)
        ]
        if not targets:
            return
        items = [
            CleanupItem(
                id=f"artifact:{a.id}",
                title=f"{a.name}（{a.project_name}）" if a.project_name else a.name,
                group="safe_dev",
                safety=SAFE,
                size=a.size,
                summary=a.summary,
                impact=a.rebuild_hint,
                icon="utilities-terminal",
                action_kind="trash",
                paths=(a.path,),
                location_hint=_display_home_path(a.path, self.report.home),
            )
            for a in targets
        ]
        self.confirm_cleanup(items)

    def _render_dormant(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        matched = [
            d for d in report.dormant_folders
            if d.dormant_days >= self.dormant_min_days
            and self._matches_query(d.name, str(d.path), d.category, d.explanation.summary)
        ]
        self._set_owner_count(len(matched))
        total = sum(d.size for d in matched)
        hint = f"超过 {self.dormant_min_days} 天未改动的大目录（>= 100 MB），共 {len(matched)} 个，合计 {size_text(total)}"
        self.sub_hint.set_text(hint)

        self._clear_list(self.dormant_list)
        self.dormant_list.set_visible(bool(matched))
        self.dormant_empty.set_visible(not matched)
        if not matched:
            self.dormant_empty_title.set_text(f"没有超过 {self.dormant_min_days} 天未改动的大文件夹")
            self.stack.set_visible_child_name("dormant")
            self._cache_tab("dormant", 0, hint, "dormant")
            return
        groups = self._new_groups("dormant", 2)
        for item in matched:
            self.dormant_list.append(DormantFolderRow(self, item, report.home, groups=groups))
        self.stack.set_visible_child_name("dormant")
        self._cache_tab("dormant", len(matched), hint, "dormant")

    def _render_explore(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        target = self.current_dir or report.home
        if not target.is_dir():
            target = report.home
            self.current_dir = target

        self._clear_box(self.breadcrumbs)
        rel = target.relative_to(report.home)
        crumbs: list[tuple[str, Path]] = [("主目录 (~)", report.home)]
        acc = report.home
        for part in rel.parts:
            acc = acc / part
            crumbs.append((part, acc))
        for idx, (text, path) in enumerate(crumbs):
            if idx > 0:
                self.breadcrumbs.append(label("›", "secondary"))
            if idx == len(crumbs) - 1:
                self.breadcrumbs.append(label(text, "storage-crumb-current"))
            else:
                self.breadcrumbs.append(action_button(text, lambda p=path: self.enter_directory(p), "storage-crumb"))
        self.up_btn.set_sensitive(target != report.home)

        try:
            entries = list_directory_entries(target, report)
        except OSError as exc:
            self.owner._toast(str(exc), error=True)
            entries = ()
        self._dir_entries = entries

        info = describe_path(target, report.home)
        parent_size = report.dir_sizes.get(target, sum(e.size for e in entries))
        self.dir_banner_text.set_text(f"{info.title}：{info.summary} {info.impact}")
        self.dir_banner_size.set_text(size_text(parent_size))

        # 目录内部智能诊断：非主目录根时提示当前文件夹内发现的虚拟环境/索引库/构建产物
        insights = folder_insights(target, report) if target != report.home else ()
        self.insight_bar.set_visible(bool(insights))
        if insights:
            ins_total = sum(i.size for i in insights)
            names = "、".join(i.name for i in insights[:3])
            more = f" 等 {len(insights)} 项" if len(insights) > 3 else ""
            self.insight_label.set_text(
                f"目录内部发现 {len(insights)} 项可单独清理的虚拟环境或产物（共 {size_text(ins_total)}）：{names}{more}"
            )

        matched = [
            e for e in entries
            if self._matches_query(e.name, e.explanation.title, e.explanation.summary, e.explanation.category)
        ]
        self._set_owner_count(len(matched))
        hint = "点击彩色区块或文件夹名称即可逐层深入查看"
        self.sub_hint.set_text(hint)

        sized = [e for e in matched if e.size > 0]
        tm_items: list[TreemapItem] = []
        color_map: dict[Path, int] = {}
        top_n = 8
        for idx, entry in enumerate(sized[:top_n]):
            color_map[entry.path] = idx
            tm_items.append(TreemapItem(
                label=entry.name,
                size=entry.size,
                color_index=idx,
                payload=entry.path if entry.is_dir else None,
                clickable=entry.is_dir,
            ))
        if len(sized) > top_n:
            rest = sum(e.size for e in sized[top_n:])
            if rest > 0:
                tm_items.append(TreemapItem(
                    label=f"其余 {len(sized) - top_n} 项",
                    size=rest,
                    color_index=8,
                    payload=None,
                    clickable=False,
                ))
        self.treemap_frame.set_visible(bool(tm_items))
        if tm_items:
            self.treemap.set_items(tm_items, parent_size)

        self._clear_list(self.dir_list)
        self.dir_list.set_visible(bool(matched))
        self.explore_empty.set_visible(not matched)
        if not matched:
            self.explore_empty_title.set_text("没有匹配的文件或目录" if self.query else "该目录为空")
            self.stack.set_visible_child_name("explore")
            self._cache_tab("explore", 0, hint, "explore")
            return

        visible_entries = matched[:200]
        any_dir = any(e.is_dir for e in visible_entries)
        for entry in visible_entries:
            self.dir_list.append(DirRow(
                self, entry, parent_size, color_map.get(entry.path),
                reserve_enter=any_dir,
            ))
        if len(matched) > 200:
            note_row = Gtk.ListBoxRow(selectable=False, activatable=False, focusable=False)
            note_box = box(8, css="storage-row")
            note_box.append(label(
                f"仅显示占用最大的前 200 项（共 {len(matched)} 项）。可使用上方搜索框筛选，或打开文件夹查看全部。",
                "secondary", expand=True, truncate=True,
            ))
            note_row.set_child(note_box)
            self.dir_list.append(note_row)
        self.stack.set_visible_child_name("explore")
        self._cache_tab("explore", len(matched), hint, "explore")

    def _jump_folder_insights(self):
        if self.current_dir is None or self.report is None:
            return
        self.artifact_filter = "all"
        self.env_filter_buttons["all"].set_active(True)
        self.owner.search.set_text(self.current_dir.name)
        self.set_tab("envs")

    def enter_directory(self, path: Path):
        if self.report is None or not path.is_dir():
            return
        if not path.is_relative_to(self.report.home):
            return
        self.current_dir = path
        self._render_explore(reset_scroll=False)

    def jump_to_directory(self, path: Path):
        if self.report is None:
            return
        target = path if path.is_dir() else path.parent
        if target.is_dir() and target.is_relative_to(self.report.home):
            self.current_dir = target
            self.set_tab("explore")
        else:
            self.open_location(target)

    def _go_parent(self):
        if self.report is None or self.current_dir is None:
            return
        if self.current_dir != self.report.home:
            self.current_dir = self.current_dir.parent
            self._render_explore(reset_scroll=False)

    def _open_current_dir(self):
        if self.current_dir:
            self.open_location(self.current_dir)

    def _render_large(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        matched = [
            f for f in report.large_files
            if (self.large_category == "all" or f.category == self.large_category)
            and self._matches_query(f.path.name, str(f.path), f.explanation.summary, LARGE_FILE_CATEGORIES.get(f.category, ""))
        ]
        self._set_owner_count(len(matched))
        total = sum(f.size for f in matched)
        hint = f"主目录内 50 MB 以上单文件，当前 {len(matched)} 个（合计 {size_text(total)}）"
        self.sub_hint.set_text(hint)
        self._clear_list(self.large_list)
        self.large_list.set_visible(bool(matched))
        self.large_empty.set_visible(not matched)
        if not matched:
            self.stack.set_visible_child_name("large")
            self._cache_tab("large", 0, hint, "large")
            return
        for item in matched:
            self.large_list.append(LargeFileRow(self, item, report.home))
        self.stack.set_visible_child_name("large")
        self._cache_tab("large", len(matched), hint, "large")

    def _matches_app_filter(self, app: AppStorageItem) -> bool:
        if self.app_filter == "all":
            return True
        if self.app_filter == "cache":
            return app.cache_size >= 1024 * 1024
        if self.app_filter == "dormant":
            return app.dormant_days >= 30
        if self.app_filter == "leftover":
            return app.installed is False
        return True

    def _render_apps(self, *, reset_scroll: bool):
        report = self.report
        if report is None:
            return
        matched = [
            app for app in report.app_usage
            if self._matches_app_filter(app)
            and self._matches_query(app.name, app.note, app.source_label, *(str(p) for p in app.all_paths))
        ]
        self._set_owner_count(len(matched))
        hint = "紫色为数据与配置，绿色为可安全清理缓存；已装软件可直接发起安全卸载"
        self.sub_hint.set_text(hint)
        self._clear_list(self.apps_list)
        self.apps_list.set_visible(bool(matched))
        self.apps_empty.set_visible(not matched)
        if not matched:
            self.stack.set_visible_child_name("apps")
            self._cache_tab("apps", 0, hint, "apps")
            return
        groups = self._new_groups("apps", 4)
        any_cache = any(a.cache_paths and a.cache_size >= 1024 * 1024 for a in matched)
        any_uninstall = any(a.desktop_id and a.desktop_id in self.owner.states for a in matched)
        for item in matched:
            self.apps_list.append(AppStorageRow(
                self, item, report.home,
                groups=groups, reserve_cache=any_cache, reserve_uninstall=any_uninstall,
            ))
        self.stack.set_visible_child_name("apps")
        self._cache_tab("apps", len(matched), hint, "apps")

    def copy_command(self, command: str):
        self.owner.get_clipboard().set(command)
        self.owner._toast(f"已复制命令：{command}")

    def open_location(self, path: Path):
        if path.exists():
            self.owner._open_folder(path if path.is_dir() else path.parent)
        else:
            self.owner._toast(f"位置已不存在：{path}", error=True)

    def _clean_selected(self):
        items = self._selected_items()
        if items:
            self.confirm_cleanup(items)

    def confirm_cleanup(self, items: list[CleanupItem]):
        if self._cleaning or self._scanning or not items:
            return
        total = sum(i.size for i in items)
        has_trash = any(i.action_kind == "trash" for i in items)
        has_empty = any(i.action_kind == "empty_trash" for i in items)
        has_cmd = any(i.action_kind == "command" for i in items)

        notes = [f"共 {len(items)} 项，预计处理约 {size_text(total)}。"]
        if has_trash:
            notes.append("缓存和用户文件会先移到系统回收站（可随时还原）。移入回收站后，需清空回收站才会真正释放磁盘可用空间。")
        if has_empty:
            notes.append("将先永久清空回收站内已有的文件，无法还原。本次新移入的文件会保留。")
        if has_cmd:
            notes.append("包含系统级清理，执行时会请求管理员授权。")
        if any(i.process_hint for i in items):
            notes.append("建议先关闭对应的浏览器或桌面软件再清理缓存，避免文件被占用。")

        detail_parts: list[str] = []
        for item in items:
            block = [f"【{item.title}】  约 {size_text(item.size)}", f"影响：{item.impact}"]
            if item.action_kind == "command":
                block.append("执行命令：" + shlex.join(item.command))
            elif item.paths:
                shown_paths = [str(p) for p in item.paths[:8]]
                if len(item.paths) > 8:
                    shown_paths.append(f"… 共 {len(item.paths)} 个文件/目录")
                block.append("涉及路径：\n" + "\n".join(shown_paths))
            detail_parts.append("\n".join(block))

        title = f"确认清理这 {len(items)} 项？" if len(items) > 1 else f"确认清理“{items[0].title}”？"
        btn = "永久清空并清理" if has_empty else ("确认清理" if has_cmd else "移到回收站")
        self.owner._confirm(
            title,
            "\n".join(notes),
            btn,
            lambda: self._run_cleanup(items),
            detail="\n\n".join(detail_parts),
            destructive=has_empty,
        )

    def _run_cleanup(self, items: list[CleanupItem]):
        if self._scanning or self._cleaning or self.report is None:
            return
        report = self.report
        home = report.home
        self._cleaning = True
        self.scan_bar.set_visible(True)
        self.scan_spinner.set_spinning(True)
        self.scan_cancel.set_visible(False)
        self.scan_label.set_text(f"正在清理 {len(items)} 项，请稍候…")
        self._sync_header_tools()
        self.update_badge()

        def work():
            succeeded_items = []
            failed = []
            moved = {}
            # 先清空原有回收站，避免同批移入的文件被永久删除。
            for item in sorted(items, key=lambda i: i.action_kind != "empty_trash"):
                try:
                    ok, msg = execute_cleanup_item(item, home, moved_sizes=moved)
                except (OSError, ValueError) as exc:
                    ok, msg = False, str(exc)
                if ok:
                    succeeded_items.append(item)
                else:
                    failed.append(msg)
            updated = report
            if succeeded_items or moved:
                updated = self._updated_report(
                    report, moved,
                    empty_first=any(i.action_kind == "empty_trash" for i in succeeded_items),
                    refresh_system=any(i.action_kind == "command" for i in succeeded_items),
                )
            return succeeded_items, failed, bool(moved), updated

        def done(result, error):
            self._cleaning = False
            self.scan_spinner.set_spinning(False)
            self.scan_bar.set_visible(False)
            if error:
                self.owner._toast(f"清理出错：{error}", error=True)
            else:
                succeeded, failed, moved_to_trash, updated = result
                self.selected_ids.difference_update(i.id for i in succeeded)
                if failed and not succeeded:
                    self.owner._toast(failed[0], error=True)
                elif failed:
                    self.owner._show_info("部分清理未完成", "\n".join(failed))
                    self.owner._toast(f"已完成 {len(succeeded)} 项，{len(failed)} 项未完成", error=True)
                else:
                    tail = "。如需立即释放磁盘可用空间，可再清空回收站" if moved_to_trash else ""
                    self.owner._toast(f"已完成 {len(succeeded)} 项清理{tail}", until_active=True)
            self._show_report(report if error else updated)

        self.owner._background(work, done, keep_alive=True)

    def confirm_trash_entry(self, path: Path, name: str, size: int, impact: str):
        if self._cleaning or self._scanning or self.report is None:
            return
        message = (
            f"将“{name}”（约 {size_text(size)}）移到系统回收站？\n"
            "移到回收站后仍可从文件管理器还原；清空回收站后才会彻底释放磁盘空间。"
        )
        detail = f"路径\n{path}\n\n说明\n{impact}"
        self.owner._confirm(
            f"将“{name}”移到回收站？",
            message,
            "移到回收站",
            lambda: self._run_trash_single(path, name, size),
            detail=detail,
            destructive=True,
        )

    def _run_trash_single(self, path: Path, name: str, size: int = 0):
        if self._scanning or self._cleaning or self.report is None:
            return
        report = self.report
        home = report.home
        self._cleaning = True
        self.scan_bar.set_visible(True)
        self.scan_spinner.set_spinning(True)
        self.scan_cancel.set_visible(False)
        self.scan_label.set_text(f"正在将 {name} 移到回收站…")
        self._sync_header_tools()

        def work():
            sizes = {}
            moved, errors = trash_user_paths([path], home, moved_sizes=sizes)
            updated = report
            if moved:
                sizes[path] = sizes.get(path) or size
                updated = self._updated_report(report, sizes)
            return moved, errors, updated

        def done(result, error):
            self._cleaning = False
            self.scan_spinner.set_spinning(False)
            self.scan_bar.set_visible(False)
            if error:
                self.owner._toast(f"移到回收站失败：{error}", error=True)
            else:
                moved, errors, updated = result
                if errors:
                    self.owner._toast(errors[0], error=True)
                elif moved:
                    self.owner._toast(f"已将“{name}”移到回收站，清空回收站后可彻底释放空间")
                else:
                    self.owner._toast("文件已不存在")
            self._show_report(report if error else updated)

        self.owner._background(work, done, keep_alive=True)
