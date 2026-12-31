"""Ubuntu 存储空间扫描引擎、按应用统计与安全清理执行器。"""
from __future__ import annotations

import heapq
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import get_type_hints

from gi.repository import Gio, GLib

from storage_rules import (
    APP_STORAGE_SPECS,
    ARTIFACT_RULES,
    CONDA_ROOTS,
    CACHE_SUBDIR_INFO,
    ELECTRON_CACHE_SUBDIRS,
    KNOWN_USER_CACHE_RULES,
    PROTECTED,
    REVIEW,
    SAFE,
    PathExplanation,
    classify_large_file,
    describe_path,
    is_hidden_rel,
    is_protected_path,
)

# 扫描时纳入目录缓存的最小阈值，避免为几十万个极小目录占用过多内存。
_DIR_CACHE_MIN_BYTES = 512 * 1024
_LARGE_FILE_DEFAULT_MIN = 50 * 1024 * 1024  # 50 MB
_LARGE_FILE_LIMIT = 150
_DOWNLOAD_INSTALLER_EXTS = frozenset({".deb", ".appimage", ".iso", ".img", ".run", ".whl", ".rpm", ".snap", ".flatpak"})
_DOWNLOAD_ARCHIVE_EXTS = frozenset({".zip", ".tar", ".gz", ".tgz", ".xz", ".bz2", ".zst", ".7z", ".rar"})


class ScanCancelled(Exception):
    """用户取消了正在进行的存储扫描。"""


@dataclass(frozen=True)
class DiskVolume:
    mount: str
    label: str
    total: int
    used: int
    free: int

    @property
    def percent(self) -> float:
        return (self.used / self.total * 100.0) if self.total > 0 else 0.0


@dataclass(frozen=True)
class LargeFileItem:
    path: Path
    size: int
    modified: float
    category: str
    is_hidden: bool
    explanation: PathExplanation


@dataclass(frozen=True)
class CleanupItem:
    id: str
    title: str
    group: str  # "safe_cache" | "safe_dev" | "system" | "review"
    safety: str  # SAFE | REVIEW
    size: int
    summary: str
    impact: str
    icon: str
    action_kind: str  # "trash" | "empty_trash" | "command"
    paths: tuple[Path, ...] = ()
    command: tuple[str, ...] = ()
    location_hint: str = ""
    process_hint: str = ""


@dataclass(frozen=True)
class AppStorageItem:
    key: str
    name: str
    icon: str
    total_size: int
    cache_size: int
    data_size: int
    cache_paths: tuple[Path, ...]
    all_paths: tuple[Path, ...]
    note: str
    installed: bool | None = None
    last_active: float = 0.0
    dormant_days: int = 0
    desktop_id: str | None = None
    source_label: str = ""


@dataclass(frozen=True)
class DevArtifactItem:
    id: str
    name: str
    kind: str
    kind_label: str
    project_name: str
    path: Path
    size: int
    last_modified: float
    dormant_days: int
    safety: str
    summary: str
    rebuild_hint: str
    detail_meta: str = ""


@dataclass(frozen=True)
class DormantFolderItem:
    path: Path
    name: str
    size: int
    last_modified: float
    dormant_days: int
    category: str
    explanation: PathExplanation
    internal_cleanable_size: int = 0
    internal_artifact_count: int = 0


@dataclass(frozen=True)
class DirEntryInfo:
    path: Path
    name: str
    size: int
    is_dir: bool
    is_symlink: bool
    is_hidden: bool
    protected: bool
    explanation: PathExplanation


@dataclass
class StorageReport:
    home: Path
    scanned_at: float
    volumes: tuple[DiskVolume, ...]
    home_total: int
    dir_sizes: dict[Path, int]
    cleanup_items: tuple[CleanupItem, ...]
    large_files: tuple[LargeFileItem, ...]
    app_usage: tuple[AppStorageItem, ...]
    skipped_entries: int = 0
    breakdown: dict[str, int] = field(default_factory=dict)
    dir_mtimes: dict[Path, float] = field(default_factory=dict)
    dev_artifacts: tuple[DevArtifactItem, ...] = ()
    dormant_folders: tuple[DormantFolderItem, ...] = ()
    from_cache: bool = False

    @property
    def safe_reclaimable(self) -> int:
        return sum(item.size for item in self.cleanup_items if item.safety == SAFE)

    @property
    def review_reclaimable(self) -> int:
        return sum(item.size for item in self.cleanup_items if item.safety == REVIEW)

    @property
    def primary_volume(self) -> DiskVolume | None:
        return self.volumes[0] if self.volumes else None


def _allocated_size(info: os.stat_result) -> int:
    blocks = getattr(info, "st_blocks", 0)
    if blocks > 0:
        return blocks * 512
    return info.st_size


def _display_path(path: Path, home: Path) -> str:
    try:
        rel = path.relative_to(home)
        return "~" if not rel.parts else "~/" + "/".join(rel.parts)
    except ValueError:
        return str(path)


def read_disk_volumes(home: Path | None = None) -> tuple[DiskVolume, ...]:
    """读取根分区与主目录所在挂载点的空间统计。"""
    home_path = (home or Path.home()).resolve()
    volumes: list[DiskVolume] = []
    seen_devs: set[int] = set()
    candidates = [(home_path, "主目录分区"), (Path("/"), "系统根分区 (/)")]
    for target, fallback_label in candidates:
        try:
            st = os.stat(target)
            if st.st_dev in seen_devs:
                continue
            seen_devs.add(st.st_dev)
            vfs = os.statvfs(target)
        except OSError:
            continue
        total = vfs.f_blocks * vfs.f_frsize
        free = vfs.f_bavail * vfs.f_frsize
        used = max(0, (vfs.f_blocks - vfs.f_bfree) * vfs.f_frsize)
        mount = "/" if target == Path("/") else str(target)
        # 如果 / 和 home 在同一分区，优先用简洁的系统主分区标签。
        if target == home_path:
            try:
                if os.stat("/").st_dev == st.st_dev:
                    mount = "/"
                    fallback_label = "Ubuntu 系统盘 (/)"
            except OSError:
                pass
        volumes.append(DiskVolume(mount, fallback_label, total, used, free))
    return tuple(volumes)


_VENV_NAMES = {".venv", "venv", "env", ".env"}
_PROJECT_CACHES = {"DerivedDataCache", ".pytest_cache", ".mypy_cache"}
_ARTIFACT_NAMES = _VENV_NAMES | _PROJECT_CACHES | {"target", "node_modules", "ipch", "build"}


@dataclass
class _WalkDetails:
    mtimes: dict[Path, float] = field(default_factory=dict)
    databases: dict[Path, tuple[int, float]] = field(default_factory=dict)
    package_counts: dict[Path, int] = field(default_factory=dict)
    python_versions: dict[Path, str] = field(default_factory=dict)


@dataclass
class _Frame:
    path: Path
    entries: Iterator[os.DirEntry]
    mtime: float
    size: int = 0
    latest: float | None = None

    def include(self, size: int, modified: float | None) -> None:
        self.size += size
        if modified is not None and (self.latest is None or modified > self.latest):
            self.latest = modified


def _walk_home(
    home: Path,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    large_file_min: int = _LARGE_FILE_DEFAULT_MIN,
    details: _WalkDetails | None = None,
) -> tuple[int, dict[Path, int], list[tuple[int, float, Path]], int]:
    """单次非递归遍历用户主目录，不跟随符号链接、不跨文件系统，硬链接去重。"""
    root_stat = os.lstat(home)
    root_dev = root_stat.st_dev
    dir_sizes: dict[Path, int] = {}
    seen_inodes: set[tuple[int, int]] = set()
    large_heap: list[tuple[int, float, Path]] = []
    skipped = 0
    scanned_files = 0
    scanned_bytes = 0
    last_progress = 0.0
    current_top = home.name

    details = details or _WalkDetails()
    conda_dirs = {home / root / "envs" for root in CONDA_ROOTS}
    app_dirs = {home / rel for spec in APP_STORAGE_SPECS
                for rel in (*spec.config_dirs, *spec.cache_dirs, *spec.data_dirs)}
    try:
        root_iter = os.scandir(home)
    except OSError:
        details.mtimes[home] = root_stat.st_mtime
        return 0, {home: 0}, [], 1

    stack = [_Frame(home, root_iter, root_stat.st_mtime)]
    try:
        while stack:
            if cancel and cancel.is_set():
                raise ScanCancelled()
            frame = stack[-1]
            cur_path = frame.path
            depth = len(stack) - 1
            try:
                entry = next(frame.entries)
            except (StopIteration, OSError) as exc:
                frame.entries.close()
                if isinstance(exc, OSError):
                    skipped += 1
                elif (depth <= 2 or frame.size >= _DIR_CACHE_MIN_BYTES
                      or cur_path.name in _ARTIFACT_NAMES or cur_path.name.startswith("cmake-build-")
                      or (depth == 3 and cur_path.parent in conda_dirs) or (depth == 3 and cur_path in app_dirs)):
                    dir_sizes[cur_path] = frame.size
                    details.mtimes[cur_path] = frame.latest if frame.latest is not None else frame.mtime
                stack.pop()
                if stack:
                    # 空目录的时间仅用于自身，不能掩盖父目录里旧文件的实际时间。
                    stack[-1].include(frame.size, frame.latest)
                continue

            if depth == 0:
                current_top = entry.name

            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                skipped += 1
                continue

            mode = info.st_mode
            if stat.S_ISLNK(mode):
                continue
            if stat.S_ISDIR(mode):
                if info.st_dev != root_dev:
                    continue
                child_path = Path(entry.path)
                try:
                    child_iter = os.scandir(child_path)
                except OSError:
                    skipped += 1
                    continue
                stack.append(_Frame(child_path, child_iter, info.st_mtime))
            elif stat.S_ISREG(mode):
                size = _allocated_size(info)
                if depth == 4 and cur_path.name == "conda-meta" and entry.name.endswith(".json"):
                    env = cur_path.parent
                    if env.parent in conda_dirs:
                        details.package_counts[env] = details.package_counts.get(env, 0) + 1
                        match = re.match(r"python-([0-9]+[.][0-9]+)(?:[.-]|$)", entry.name)
                        if match:
                            details.python_versions[env] = match.group(1)
                if info.st_nlink > 1:
                    key = (info.st_dev, info.st_ino)
                    if key in seen_inodes:
                        frame.include(0, info.st_mtime)
                        continue
                    seen_inodes.add(key)
                frame.include(size, info.st_mtime)
                if entry.name == "browse.vc.db" and cur_path.name == ".vscode":
                    details.databases[Path(entry.path)] = (size, info.st_mtime)
                scanned_files += 1
                scanned_bytes += size
                if size >= large_file_min:
                    item = (size, info.st_mtime, Path(entry.path))
                    if len(large_heap) < _LARGE_FILE_LIMIT:
                        heapq.heappush(large_heap, item)
                    elif size > large_heap[0][0]:
                        heapq.heapreplace(large_heap, item)
                if on_progress and (scanned_files & 255) == 0:
                    now = time.monotonic()
                    if now - last_progress >= 0.12:
                        last_progress = now
                        on_progress(current_top, scanned_files, scanned_bytes)
    finally:
        for frame in stack:
            try:
                frame.entries.close()
            except Exception:
                pass

    home_total = dir_sizes.get(home, scanned_bytes)
    large_heap.sort(key=lambda x: (-x[0], str(x[2])))
    return home_total, dir_sizes, large_heap, skipped


def _quick_dir_size(path: Path, *, cancel: threading.Event | None = None, same_dev: int | None = None) -> int:
    """对指定目录执行轻量体积统计，不跟随符号链接。"""
    try:
        root_info = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISLNK(root_info.st_mode):
        return 0
    if stat.S_ISREG(root_info.st_mode):
        return _allocated_size(root_info)
    if not stat.S_ISDIR(root_info.st_mode):
        return 0
    dev = same_dev if same_dev is not None else root_info.st_dev
    total = 0
    seen: set[tuple[int, int]] = set()
    pending = [path]
    while pending:
        if cancel and cancel.is_set():
            raise ScanCancelled()
        cur = pending.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if info.st_dev == dev:
                            pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        if info.st_nlink > 1:
                            key = (info.st_dev, info.st_ino)
                            if key in seen:
                                continue
                            seen.add(key)
                        total += _allocated_size(info)
        except OSError:
            continue
    return total


def _lookup_size(path: Path, dir_sizes: dict[Path, int], *, cancel: threading.Event | None = None) -> int:
    if path in dir_sizes:
        return dir_sizes[path]
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISLNK(info.st_mode):
        return 0
    if stat.S_ISREG(info.st_mode):
        return _allocated_size(info)
    if stat.S_ISDIR(info.st_mode):
        # 扫描时未进缓存的目录通常 < 512 KB，按需补查很快。
        return _quick_dir_size(path, cancel=cancel, same_dev=info.st_dev)
    return 0


def _dedupe_nested_paths(paths: list[Path]) -> tuple[Path, ...]:
    """移除已被父目录包含的子路径，避免重复计费或重复清理。"""
    unique = sorted(set(paths), key=lambda p: (len(p.parts), str(p)))
    candidates = set(unique)
    return tuple(path for path in unique if candidates.isdisjoint(path.parents))


def _has_symlink_component(path: Path, root: Path) -> bool:
    """检查从 root 到 path 的每一级组件是否存在符号链接。"""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return True
    cur = root
    if cur.is_symlink():
        return True
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _find_electron_caches(app_dir: Path, dir_sizes: dict[Path, int], cancel: threading.Event | None) -> tuple[tuple[Path, ...], int]:
    """在 ~/.config/<App> 中精准找出 Electron/Chromium 缓存子目录，不触碰账号配置。"""
    found: list[Path] = []
    for sub in ELECTRON_CACHE_SUBDIRS:
        candidate = app_dir / sub
        if _has_symlink_component(candidate, app_dir) or not candidate.is_dir():
            continue
        found.append(candidate)
    # 同时也检查 Browser Profile (Profile 1/2/3...) 中的 Cache / Code Cache / GPUCache。
    try:
        with os.scandir(app_dir) as it:
            for entry in it:
                if not entry.name.startswith("Profile "):
                    continue
                prof = Path(entry.path)
                if prof.is_symlink() or not prof.is_dir():
                    continue
                for sub in ("Cache", "Code Cache", "GPUCache", "Service Worker/CacheStorage"):
                    cand = prof / sub
                    if not _has_symlink_component(cand, prof) and cand.is_dir():
                        found.append(cand)
    except OSError:
        pass
    deduped = _dedupe_nested_paths(found)
    total = sum(_lookup_size(p, dir_sizes, cancel=cancel) for p in deduped)
    return deduped, total


def _download_dirs_for(home: Path) -> tuple[Path, ...]:
    candidates = []
    if home == Path.home():
        xdg = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if xdg:
            candidates.append(Path(xdg))
    for name in ("下载", "Downloads"):
        candidates.append(home / name)
    seen: list[Path] = []
    for path in candidates:
        if path.is_dir() and not path.is_symlink():
            resolved = path.resolve()
            if resolved != home and resolved not in seen and resolved.is_relative_to(home):
                seen.append(resolved)
    return tuple(seen)


def _detect_system_cleanups(
    *,
    cancel: threading.Event | None = None,
    apt_cache_dir: Path = Path("/var/cache/apt/archives"),
    journal_dir: Path = Path("/var/log/journal"),
    snap_dir: Path = Path("/var/lib/snapd/snaps"),
    include_snap_cli: bool = True,
) -> list[CleanupItem]:
    """只读检测系统级可安全清理空间（APT 缓存、systemd 日志、Snap 旧版本）。"""
    items: list[CleanupItem] = []

    # 1. APT 软件包缓存 (/var/cache/apt/archives/*.deb)
    if apt_cache_dir.is_dir() and not apt_cache_dir.is_symlink():
        apt_bytes = 0
        deb_count = 0
        try:
            with os.scandir(apt_cache_dir) as it:
                for entry in it:
                    if entry.name.endswith(".deb") and not entry.is_symlink():
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISREG(info.st_mode):
                            apt_bytes += _allocated_size(info)
                            deb_count += 1
        except OSError:
            pass
        if apt_bytes >= 5 * 1024 * 1024:
            items.append(CleanupItem(
                id="sys:apt-cache",
                title=f"APT 软件包缓存（{deb_count} 个已下载安装包）",
                group="system",
                safety=SAFE,
                size=apt_bytes,
                summary="此前通过 apt 安装或更新软件时缓存的 .deb 文件。",
                impact="完全安全，不影响已安装的软件。执行 apt-get clean 需要管理员授权。",
                icon="package-x-generic",
                action_kind="command",
                command=("pkexec", "/usr/bin/apt-get", "clean"),
                location_hint=str(apt_cache_dir),
            ))

    # 2. systemd 系统日志 (/var/log/journal)
    if journal_dir.is_dir() and not journal_dir.is_symlink():
        journal_bytes = _quick_dir_size(journal_dir, cancel=cancel)
        keep_bytes = 100 * 1024 * 1024
        if journal_bytes > 150 * 1024 * 1024:
            reclaimable = max(0, journal_bytes - keep_bytes)
            items.append(CleanupItem(
                id="sys:journal",
                title="systemd 系统日志（保留最近 100 MB）",
                group="system",
                safety=SAFE,
                size=reclaimable,
                summary=f"系统运行日志当前总计约 {journal_bytes // (1024 * 1024)} MB，长期累积可占数 GB。",
                impact="仅裁剪过旧的系统日志并保留最近 100 MB，不影响系统运行。需要管理员授权。",
                icon="text-x-generic",
                action_kind="command",
                command=("pkexec", "/usr/bin/journalctl", "--vacuum-size=100M"),
                location_hint=str(journal_dir),
            ))

    # 3. Snap 已禁用的旧版本快照
    if include_snap_cli and shutil.which("snap") and snap_dir.is_dir():
        try:
            res = subprocess.run(
                ["snap", "list", "--all"],
                env={**os.environ, "LC_ALL": "C"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
                check=False,
            )
            if res.returncode == 0:
                disabled_snaps: list[tuple[int, str, str]] = []
                for line in res.stdout.splitlines()[1:]:
                    parts = line.split()
                    if len(parts) < 6:
                        continue
                    name, _ver, rev, _track, _pub, notes = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
                    if "disabled" not in notes.split(","):
                        continue
                    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) and rev.isdecimal()):
                        continue
                    snap_file = snap_dir / f"{name}_{rev}.snap"
                    try:
                        snap_size = _allocated_size(snap_file.lstat()) if snap_file.exists() else 0
                    except OSError:
                        snap_size = 0
                    disabled_snaps.append((snap_size, name, rev))
                disabled_snaps.sort(key=lambda x: -x[0])
                for snap_size, name, rev in disabled_snaps[:12]:
                    if snap_size < 1024 * 1024:
                        continue
                    items.append(CleanupItem(
                        id=f"sys:snap:{name}:{rev}",
                        title=f"Snap 旧版本残留 · {name} (r{rev})",
                        group="system",
                        safety=SAFE,
                        size=snap_size,
                        summary=f"Snap 升级后保留的旧版镜像 {name}（修订版 {rev}），当前已停用。",
                        impact="移除停用的旧版本不影响当前正在使用的软件。需要管理员授权。",
                        icon="application-x-addon",
                        action_kind="command",
                        command=("pkexec", "/usr/bin/snap", "remove", name, f"--revision={rev}"),
                        location_hint=str(snap_dir / f"{name}_{rev}.snap"),
                    ))
        except (OSError, subprocess.TimeoutExpired):
            pass

    return items


def _build_cleanup_items(
    home: Path,
    dir_sizes: dict[Path, int],
    *,
    cancel: threading.Event | None = None,
    include_system: bool = True,
    min_cache_bytes: int = 1024 * 1024,
    min_electron_bytes: int = 10 * 1024 * 1024,
    min_misc_cache_bytes: int = 20 * 1024 * 1024,
) -> tuple[CleanupItem, ...]:
    items: list[CleanupItem] = []
    covered_paths: set[Path] = set()

    # 1. 固定已知的用户级规则（回收站、缩略图、开发包缓存等）
    for rule in KNOWN_USER_CACHE_RULES:
        existing: list[Path] = []
        for rel in rule.rel_paths:
            candidate = home / rel
            if candidate.exists() and not candidate.is_symlink():
                existing.append(candidate)
        if not existing:
            continue
        deduped = _dedupe_nested_paths(existing)
        size = sum(_lookup_size(p, dir_sizes, cancel=cancel) for p in deduped)
        threshold = 1 if rule.group == "trash" else min_cache_bytes
        if size < threshold:
            continue
        covered_paths.update(deduped)
        if rule.group == "trash":
            group = "review"
            action_kind = "empty_trash"
        elif rule.safety == REVIEW:
            group = "review"
            action_kind = "trash"
        elif rule.group == "dev":
            group = "safe_dev"
            action_kind = "trash"
        else:
            group = "safe_cache"
            action_kind = "trash"
        items.append(CleanupItem(
            id=rule.id,
            title=rule.title,
            group=group,
            safety=rule.safety,
            size=size,
            summary=rule.summary,
            impact=rule.impact,
            icon=rule.icon,
            action_kind=action_kind,
            paths=deduped,
            location_hint="，".join(_display_path(p, home) for p in deduped[:2]),
        ))

    # 2. ~/.cache 下其余较大的子目录（浏览器缓存、客户端缓存等）
    cache_root = home / ".cache"
    if cache_root.is_dir() and not cache_root.is_symlink():
        try:
            with os.scandir(cache_root) as it:
                for entry in it:
                    path = Path(entry.path)
                    if path.is_symlink() or path in covered_paths:
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    size = _lookup_size(path, dir_sizes, cancel=cancel)
                    if size < min_misc_cache_bytes:
                        continue
                    covered_paths.add(path)
                    if entry.name in CACHE_SUBDIR_INFO:
                        title, summary, impact = CACHE_SUBDIR_INFO[entry.name]
                    else:
                        title = f"{entry.name} 应用缓存"
                        summary = f"软件 {entry.name} 存放在 ~/.cache 中的临时缓存。"
                        impact = "通常可放心清理，软件下次运行时会按需重建，不丢失登录和文档。"
                    items.append(CleanupItem(
                        id=f"cache:{entry.name}",
                        title=title,
                        group="safe_cache",
                        safety=SAFE,
                        size=size,
                        summary=summary,
                        impact=impact,
                        icon="folder",
                        action_kind="trash",
                        paths=(path,),
                        location_hint=_display_path(path, home),
                        process_hint=entry.name,
                    ))
        except OSError:
            pass

    # 3. 藏在 ~/.config/<App>/ 里的 Electron / Chromium 缓存子目录
    config_root = home / ".config"
    if config_root.is_dir() and not config_root.is_symlink():
        try:
            with os.scandir(config_root) as it:
                for entry in it:
                    if entry.name == "ubuntu-app-manager":
                        continue
                    app_dir = Path(entry.path)
                    if app_dir.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    cache_paths, size = _find_electron_caches(app_dir, dir_sizes, cancel)
                    if size < min_electron_bytes or not cache_paths:
                        continue
                    items.append(CleanupItem(
                        id=f"config-cache:{entry.name}",
                        title=f"{entry.name} 内部缓存（~/.config）",
                        group="safe_cache",
                        safety=SAFE,
                        size=size,
                        summary=f"藏在 ~/.config/{entry.name} 中的浏览器内核/代码/着色器缓存，共 {len(cache_paths)} 个缓存目录。",
                        impact="仅清理缓存子目录，不触碰账号、书签、设置或聊天记录。建议关闭该应用后清理。",
                        icon="folder",
                        action_kind="trash",
                        paths=cache_paths,
                        location_hint=_display_path(app_dir, home),
                        process_hint=entry.name,
                    ))
        except OSError:
            pass

    # 4. 下载目录中的遗留安装包与大型压缩包
    installers: list[tuple[int, Path]] = []
    archives: list[tuple[int, Path]] = []
    for dl_dir in _download_dirs_for(home):
        try:
            with os.scandir(dl_dir) as it:
                for entry in it:
                    path = Path(entry.path)
                    if path.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    try:
                        size = _allocated_size(entry.stat(follow_symlinks=False))
                    except OSError:
                        continue
                    if size < 5 * 1024 * 1024:
                        continue
                    low = entry.name.casefold()
                    suffix = path.suffix.casefold()
                    if low.endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")) or suffix in _DOWNLOAD_ARCHIVE_EXTS:
                        archives.append((size, path))
                    elif suffix in _DOWNLOAD_INSTALLER_EXTS:
                        installers.append((size, path))
        except OSError:
            pass

    if installers:
        installers.sort(key=lambda x: -x[0])
        total = sum(s for s, _ in installers)
        if total >= 10 * 1024 * 1024:
            items.append(CleanupItem(
                id="review:download-installers",
                title=f"下载目录中的遗留安装包与镜像（{len(installers)} 个）",
                group="review",
                safety=REVIEW,
                size=total,
                summary="位于下载目录中的 .deb、.AppImage、.iso、.whl 等安装文件，安装完成后通常可以移走。",
                impact="移到回收站不影响已安装的软件（注意：正在直接运行的 AppImage 请先确认位置）。",
                icon="folder-download",
                action_kind="trash",
                paths=tuple(p for _, p in installers),
                location_hint=_display_path(installers[0][1].parent, home),
            ))

    if archives:
        archives.sort(key=lambda x: -x[0])
        total = sum(s for s, _ in archives)
        if total >= 20 * 1024 * 1024:
            items.append(CleanupItem(
                id="review:download-archives",
                title=f"下载目录中的大型压缩包（{len(archives)} 个）",
                group="review",
                safety=REVIEW,
                size=total,
                summary="下载目录中 5 MB 以上的压缩归档文件（.zip/.tar.gz/.7z 等）。",
                impact="移到回收站后可随时恢复。请确认其中资料已解压或不再需要。",
                icon="package-x-generic",
                action_kind="trash",
                paths=tuple(p for _, p in archives),
                location_hint=_display_path(archives[0][1].parent, home),
            ))

    # 5. ~/.local/share 下带有 .bak / .old 后缀的旧版备份目录
    local_share = home / ".local/share"
    if local_share.is_dir() and not local_share.is_symlink():
        try:
            with os.scandir(local_share) as it:
                for entry in it:
                    path = Path(entry.path)
                    if path.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    if not (entry.name.endswith((".bak", ".old")) or ".bak." in entry.name):
                        continue
                    size = _lookup_size(path, dir_sizes, cancel=cancel)
                    if size < 20 * 1024 * 1024:
                        continue
                    items.append(CleanupItem(
                        id=f"review:bak:{entry.name}",
                        title=f"疑似旧版备份 · {entry.name}",
                        group="review",
                        safety=REVIEW,
                        size=size,
                        summary="位于 ~/.local/share 中带有备份后缀的目录，常见于软件升级残留。",
                        impact="移到回收站后可随时还原。建议先打开文件夹确认当前版本运行正常。",
                        icon="folder",
                        action_kind="trash",
                        paths=(path,),
                        location_hint=_display_path(path, home),
                    ))
        except OSError:
            pass

    # 6. 系统级可清理项
    if include_system:
        items.extend(_detect_system_cleanups(cancel=cancel))

    # 同组内按可释放空间从大到小排序
    group_order = {"safe_cache": 0, "safe_dev": 1, "system": 2, "review": 3}
    items.sort(key=lambda item: (group_order.get(item.group, 9), -item.size, item.title))
    return tuple(items)


def _days_since(now: float, modified: float) -> int:
    return max(0, int((now - modified) // 86400))


def _regular_marker(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _artifact_kind(path: Path, rel: tuple[str, ...]) -> str | None:
    if len(rel) >= 3 and rel[0] in CONDA_ROOTS and rel[1] == "envs":
        return "conda_env" if len(rel) == 3 else None
    name = path.name
    if name in _VENV_NAMES and ".cache" not in rel and _regular_marker(path / "pyvenv.cfg"):
        return "venv"
    if name == "node_modules" and "node_modules" not in rel[:-1] and _regular_marker(path.parent / "package.json"):
        return "node_modules"
    if name == "target" and _regular_marker(path.parent / "Cargo.toml"):
        return "rust_target"
    if (name == "build" or name.startswith("cmake-build-")) and _regular_marker(path.parent / "CMakeLists.txt"):
        return "cmake_build"
    if name == "ipch" and path.parent.name == ".vscode":
        return "vscode_db"
    if name in _PROJECT_CACHES:
        return "build_cache"
    return None


def _build_artifacts(report: StorageReport, details: _WalkDetails, minimum: int) -> tuple[DevArtifactItem, ...]:
    items = []

    def add(path: Path, kind: str, size: int, modified: float) -> None:
        if _has_symlink_component(path, report.home) or is_protected_path(path, report.home):
            return
        rule = ARTIFACT_RULES[kind]
        project = path.parent.name
        meta = ""
        if kind == "conda_env":
            project = path.parent.parent.name
            version = details.python_versions.get(path)
            meta = (f"Python {version} · " if version else "") + f"{details.package_counts.get(path, 0)} 个包"
        elif kind == "vscode_db":
            project = path.parent.parent.name
            meta = "C++ IntelliSense 数据库" if path.name == "browse.vc.db" else "C++ 预编译头缓存"
        items.append(DevArtifactItem(
            id=f"{kind}:{path.relative_to(report.home)}", name=rule.title.format(name=path.name),
            kind=kind, kind_label=rule.label, project_name=project, path=path, size=size,
            last_modified=modified, dormant_days=_days_since(report.scanned_at, modified),
            safety=rule.safety, summary=rule.summary, rebuild_hint=rule.hint.format(name=shlex.quote(path.name)),
            detail_meta=meta,
        ))

    for path, size in report.dir_sizes.items():
        if size < minimum or path == report.home:
            continue
        kind = _artifact_kind(path, path.relative_to(report.home).parts)
        if kind:
            add(path, kind, size, details.mtimes[path])
    for path, (size, modified) in details.databases.items():
        if size >= minimum:
            add(path, "vscode_db", size, modified)
    return tuple(sorted(items, key=lambda item: (-item.size, item.path)))


def folder_insights(directory: Path, report: StorageReport) -> tuple[DevArtifactItem, ...]:
    """列出目录内部可单独检查的项目产物，不包含目录本身。"""
    nested = (item for item in report.dev_artifacts if item.path != directory and item.path.is_relative_to(directory))
    return tuple(sorted(nested, key=lambda item: -item.size))


def _dormant_folders(report: StorageReport, minimum: int, days: int) -> tuple[DormantFolderItem, ...]:
    roots = {report.home / name for name in ("下载", "Downloads", "文档", "Documents", "桌面", "Desktop")}
    roots.add(report.home)
    excluded = CONDA_ROOTS | {".config", ".cache", ".local", ".ssh", ".gnupg"}
    artifacts = {item.path: item for item in report.dev_artifacts}
    candidates = []
    for path, size in report.dir_sizes.items():
        if size < minimum or path.name in excluded or path in artifacts or path.parent not in roots:
            continue
        modified = report.dir_mtimes[path]
        age = _days_since(report.scanned_at, modified)
        if age < days or is_protected_path(path, report.home) or _has_symlink_component(path, report.home):
            continue
        explanation = describe_path(path, report.home)
        if explanation.safety != PROTECTED:
            candidates.append((size, path, modified, age, explanation))

    result = []
    for size, path, modified, age, explanation in sorted(candidates, key=lambda c: (-c[0], c[1]))[:60]:
        nested = folder_insights(path, report)
        # 子产物已计入外层目录大小，空间只统计一次。
        outer = (item for item in nested if not any(p in artifacts for p in item.path.parents if p.is_relative_to(path)))
        result.append(DormantFolderItem(
            path=path, name=path.name, size=size, last_modified=modified, dormant_days=age,
            category=explanation.category, explanation=explanation,
            internal_cleanable_size=sum(item.size for item in outer), internal_artifact_count=len(nested),
        ))
    return tuple(result)


def _app_token(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalnum())


def _build_app_usage(
    home: Path,
    dir_sizes: dict[Path, int],
    installed_apps=(),
    *,
    cancel: threading.Event | None = None,
    min_app_bytes: int = 10 * 1024 * 1024,
    dir_mtimes: dict[Path, float] | None = None,
    scanned_at: float | None = None,
) -> tuple[AppStorageItem, ...]:
    """按应用汇总分散在主目录中的空间占用。"""
    now = time.time() if scanned_at is None else scanned_at
    mtimes = dir_mtimes or {}
    by_token = {}
    snaps = {}
    for entry in installed_apps or ():
        stem = entry.desktop_id.removesuffix(".desktop")
        for raw in (entry.name, entry.package or "", stem):
            token = _app_token(raw)
            if token:
                by_token.setdefault(token, entry)
        source = getattr(entry, "source", "") or getattr(entry, "source_label", "")
        if source.casefold() == "snap":
            snaps.setdefault(entry.package or stem.partition("_")[0], entry)
            by_token.setdefault(_app_token(stem.partition("_")[0]), entry)

    def usage(paths, match, *, uncertain=False):
        latest = max((mtimes[path] for path in paths if path in mtimes), default=None)
        return dict(
            installed=None if uncertain or not by_token else match is not None,
            desktop_id=match.desktop_id if match else None,
            source_label=getattr(match, "source_label", ""),
            last_active=latest or 0.0, dormant_days=_days_since(now, latest) if latest is not None else 0,
        )

    def existing(rels):
        return [home / rel for rel in rels if not _has_symlink_component(home / rel, home) and (home / rel).is_dir()]

    results: list[AppStorageItem] = []
    claimed_dirs: set[Path] = set()

    # 1. 先汇总已知的常见桌面/开发应用规格
    for spec in APP_STORAGE_SPECS:
        config_paths = existing(spec.config_dirs)
        cache_paths_list = existing(spec.cache_dirs)
        data_paths = existing(spec.data_dirs)
        extra_safe = existing(spec.extra_safe_subpaths)

        all_paths = _dedupe_nested_paths(config_paths + cache_paths_list + data_paths)
        if not all_paths:
            continue
        claimed_dirs.update(all_paths)

        electron_caches: list[Path] = []
        for cdir in config_paths:
            ec, _ = _find_electron_caches(cdir, dir_sizes, cancel)
            electron_caches.extend(ec)
        safe_cache_paths = _dedupe_nested_paths(cache_paths_list + electron_caches + extra_safe)

        total_size = sum(_lookup_size(p, dir_sizes, cancel=cancel) for p in all_paths)
        if total_size < min_app_bytes:
            continue
        cache_size = min(total_size, sum(_lookup_size(p, dir_sizes, cancel=cancel) for p in safe_cache_paths))
        data_size = max(0, total_size - cache_size)

        tokens = map(_app_token, spec.match_tokens)
        match = next((by_token[t] for t in tokens if t in by_token), None)
        results.append(AppStorageItem(
            key=spec.key,
            name=spec.name,
            icon=spec.icon,
            total_size=total_size,
            cache_size=cache_size,
            data_size=data_size,
            cache_paths=safe_cache_paths,
            all_paths=all_paths,
            note=spec.note,
            **usage(all_paths, match, uncertain=spec.key in {"conda", "omniverse"}),
        ))

    # 复用遍历时记录的二级目录，跳过已归入固定规则的应用。
    config_root, snap_root = home / ".config", home / "snap"
    for path, size in dir_sizes.items():
        if len(path.parts) != len(home.parts) + 2 or path.parent not in (config_root, snap_root) or path in claimed_dirs:
            continue
        if _has_symlink_component(path, home) or is_protected_path(path, home):
            continue
        name = path.name
        token = _app_token(name)
        if path.parent == snap_root:
            if size < min_app_bytes:
                continue
            match = snaps.get(name)
            key = f"snap:{name}"
            note = f"Snap 用户数据位于 ~/snap/{name}，可能包含个人文件和设置。"
            all_paths = (path,)
            safe_cache_paths = ()
        else:
            match = by_token.get(token)
            key = f"auto:{name}"
            note = f"配置位于 ~/.config/{name}"
            cache = home / ".cache" / name
            extra = [cache] if cache in dir_sizes and cache not in claimed_dirs and not _has_symlink_component(cache, home) else []
            all_paths = (path, *extra)
            if extra:
                size += dir_sizes[cache]
                note += f"，缓存位于 ~/.cache/{name}"
            if size < min_app_bytes:
                continue
            ec, _ = _find_electron_caches(path, dir_sizes, cancel)
            safe_cache_paths = _dedupe_nested_paths([*ec, *(p for p in extra if describe_path(p, home).safety == SAFE)])
        cache_size = min(size, sum(_lookup_size(p, dir_sizes, cancel=cancel) for p in safe_cache_paths))
        results.append(AppStorageItem(
            key=key, name=match.name if match else name, icon=match.icon if match else "application-x-executable",
            total_size=size, cache_size=cache_size, data_size=size - cache_size,
            cache_paths=safe_cache_paths, all_paths=all_paths, note=note, **usage(all_paths, match),
        ))

    results.sort(key=lambda item: (-item.total_size, item.name.casefold()))
    return tuple(results)


def scan_storage(
    *,
    home: Path | None = None,
    installed_apps=(),
    cancel: threading.Event | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    include_system: bool = True,
    large_file_min: int = _LARGE_FILE_DEFAULT_MIN,
    min_cache_bytes: int = 1024 * 1024,
    min_electron_bytes: int = 10 * 1024 * 1024,
    min_misc_cache_bytes: int = 20 * 1024 * 1024,
    min_app_bytes: int = 10 * 1024 * 1024,
    min_artifact_bytes: int = 20 * 1024 * 1024,
    min_dormant_bytes: int = 100 * 1024 * 1024,
    min_dormant_days: int = 30,
) -> StorageReport:
    """执行一次完整的本机存储分析，返回概览、清理建议、大文件、目录树和按应用统计。"""
    home_root = (home or Path.home()).resolve()
    volumes = read_disk_volumes(home_root)
    details = _WalkDetails()
    home_total, dir_sizes, raw_large, skipped = _walk_home(
        home_root, cancel=cancel, on_progress=on_progress, large_file_min=large_file_min, details=details,
    )
    cleanup_items = _build_cleanup_items(
        home_root, dir_sizes, cancel=cancel, include_system=include_system,
        min_cache_bytes=min_cache_bytes, min_electron_bytes=min_electron_bytes,
        min_misc_cache_bytes=min_misc_cache_bytes,
    )
    large_files = tuple(
        LargeFileItem(
            path=path,
            size=size,
            modified=mtime,
            category=classify_large_file(path),
            is_hidden=is_hidden_rel(path.relative_to(home_root)),
            explanation=describe_path(path, home_root),
        )
        for size, mtime, path in raw_large
    )
    scanned_at = time.time()
    app_usage = _build_app_usage(
        home_root, dir_sizes, installed_apps, cancel=cancel, min_app_bytes=min_app_bytes,
        dir_mtimes=details.mtimes, scanned_at=scanned_at,
    )

    report = StorageReport(
        home=home_root,
        scanned_at=scanned_at,
        dir_mtimes=details.mtimes,
        volumes=volumes,
        home_total=home_total,
        dir_sizes=dir_sizes,
        cleanup_items=cleanup_items,
        large_files=large_files,
        app_usage=app_usage,
        skipped_entries=skipped,
        breakdown=_breakdown(cleanup_items),
    )
    report.dev_artifacts = _build_artifacts(report, details, min_artifact_bytes)
    report.dormant_folders = _dormant_folders(report, min_dormant_bytes, min_dormant_days)
    return report


def list_directory_entries(
    directory: Path,
    report: StorageReport,
    *,
    cancel: threading.Event | None = None,
    compute_missing: bool = False,
) -> tuple[DirEntryInfo, ...]:
    """列出指定目录的直接子项并按大小降序排列，复用扫描缓存（默认不在主线程递归补算极小目录）。"""
    home = report.home
    entries: list[DirEntryInfo] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                path = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_link = stat.S_ISLNK(info.st_mode)
                is_dir = False if is_link else stat.S_ISDIR(info.st_mode)
                if is_link:
                    size = 0
                elif is_dir:
                    if path in report.dir_sizes:
                        size = report.dir_sizes[path]
                    elif compute_missing:
                        size = _lookup_size(path, report.dir_sizes, cancel=cancel)
                    else:
                        size = 0
                elif stat.S_ISREG(info.st_mode):
                    size = _allocated_size(info)
                else:
                    size = 0
                try:
                    hidden = is_hidden_rel(path.relative_to(home))
                except ValueError:
                    hidden = entry.name.startswith(".")
                protected = is_link or is_protected_path(path, home)
                entries.append(DirEntryInfo(
                    path=path,
                    name=entry.name,
                    size=size,
                    is_dir=is_dir,
                    is_symlink=is_link,
                    is_hidden=hidden,
                    protected=protected,
                    explanation=describe_path(path, home),
                ))
    except OSError as exc:
        raise OSError(f"无法读取目录 {directory}：{exc}") from exc
    entries.sort(key=lambda item: (-item.size, not item.is_dir, item.name.casefold()))
    return tuple(entries)


def _verify_user_trash_target(path: Path, home: Path) -> Path:
    """确认路径位于用户主目录内、无任何中间符号链接、未受保护且属于当前用户。"""
    home_root = home.resolve()
    abs_path = Path(os.path.abspath(str(path)))
    try:
        abs_path.relative_to(home_root)
    except ValueError as exc:
        raise OSError(f"拒绝清理主目录之外的路径：{path}") from exc
    if _has_symlink_component(abs_path, home_root):
        raise OSError(f"路径或其父目录包含符号链接，已停止清理：{abs_path}")
    if is_protected_path(abs_path, home_root):
        raise OSError(f"受保护的关键路径不能直接移除：{abs_path}")
    if not os.path.lexists(abs_path):
        raise FileNotFoundError(f"文件或目录已不存在：{abs_path}")
    info = abs_path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise OSError(f"已跳过符号链接，不删除其指向目标：{abs_path}")
    if info.st_uid != os.getuid():
        raise OSError(f"路径不属于当前用户，已保留：{abs_path}")
    resolved_parent = abs_path.parent.resolve(strict=True)
    if not resolved_parent.is_relative_to(home_root) or is_protected_path(resolved_parent / abs_path.name, home_root):
        raise OSError(f"目标实际路径受保护或位置异常，已停止清理：{abs_path}")
    return abs_path


def trash_user_paths(paths: tuple[Path, ...] | list[Path], home: Path | None = None, *,
                     moved_sizes: dict[Path, int] | None = None) -> tuple[int, list[str]]:
    """安全地将用户目录内的文件或缓存目录移入系统回收站。返回 (成功数, 错误列表)。"""
    home_root = (home or Path.home()).resolve()
    moved = 0
    errors: list[str] = []
    for raw in _dedupe_nested_paths(list(paths)):
        try:
            target = _verify_user_trash_target(raw, home_root)
            info = target.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(str(exc))
            continue
        try:
            ok = Gio.File.new_for_path(str(target)).trash()
        except GLib.Error as exc:
            errors.append(f"{target.name}：{exc.message}")
            continue
        if not ok:
            errors.append(f"无法将 {target} 移到回收站")
            continue
        if moved_sizes is not None:
            moved_sizes[target] = _allocated_size(info) if stat.S_ISREG(info.st_mode) else 0
        moved += 1
    return moved, errors


def empty_trash(home: Path | None = None) -> tuple[int, list[str]]:
    """清空当前用户的回收站（永久删除 ~/.local/share/Trash/{files,info} 中的内容）。"""
    home_root = (home or Path.home()).resolve()
    trash_root = home_root / ".local/share/Trash"
    if not trash_root.exists():
        return 0, []
    if trash_root.is_symlink() or not trash_root.is_dir():
        raise OSError("回收站路径异常，已停止清空")
    if not trash_root.resolve(strict=True).is_relative_to(home_root):
        raise OSError("回收站路径不在主目录内，已停止清空")

    removed = 0
    errors: list[str] = []

    def _on_rm_error(func, path, exc_info):
        try:
            parent = os.path.dirname(path)
            if parent and not os.path.islink(parent):
                os.chmod(parent, 0o700)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
            func(path)
        except OSError as exc:
            errors.append(f"{Path(path).name}：{exc}")

    for sub in ("files", "info"):
        folder = trash_root / sub
        if not folder.exists():
            continue
        if folder.is_symlink() or not folder.is_dir():
            errors.append(f"跳过异常回收站子目录：{folder}")
            continue
        try:
            entries = list(os.scandir(folder))
        except OSError as exc:
            errors.append(str(exc))
            continue
        for entry in entries:
            target = Path(entry.path)
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    target.unlink()
                else:
                    shutil.rmtree(target, onerror=_on_rm_error)
                if sub == "files":
                    removed += 1
            except OSError as exc:
                errors.append(f"{target.name}：{exc}")
    return removed, errors


def _validate_system_command(command: tuple[str, ...]) -> None:
    if command == ("pkexec", "/usr/bin/apt-get", "clean"):
        return
    if command == ("pkexec", "/usr/bin/journalctl", "--vacuum-size=100M"):
        return
    if (len(command) == 5
            and command[:3] == ("pkexec", "/usr/bin/snap", "remove")
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*", command[3])
            and re.fullmatch(r"--revision=[0-9]+", command[4])):
        return
    raise ValueError(f"未在允许列表中的系统清理命令：{' '.join(command)}")


def execute_cleanup_item(item: CleanupItem, home: Path | None = None, *,
                         moved_sizes: dict[Path, int] | None = None) -> tuple[bool, str]:
    """执行单个清理项，返回 (是否成功, 状态描述)。"""
    home_root = (home or Path.home()).resolve()
    if item.action_kind == "empty_trash":
        count, errors = empty_trash(home_root)
        if errors:
            return False, f"{item.title} 部分失败：{errors[0]}"
        return True, f"已清空回收站（{count} 项）"
    if item.action_kind == "trash":
        moved, errors = trash_user_paths(item.paths, home_root, moved_sizes=moved_sizes)
        if errors:
            return False, f"{item.title} 未完全清理：{errors[0]}"
        return True, f"已将 {item.title} 移到回收站（{moved} 处）"
    if item.action_kind == "command":
        _validate_system_command(item.command)
        if not shutil.which(item.command[0]):
            return False, f"找不到授权工具 {item.command[0]}"
        try:
            res = subprocess.run(
                list(item.command),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                start_new_session=True,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{item.title} 执行失败：{exc}"
        if res.returncode == 126:
            return False, "已取消系统授权"
        if res.returncode == 127:
            return False, "未找到可用的系统授权代理，无法执行系统级清理"
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip().splitlines()
            return False, f"{item.title} 失败：{detail[-1] if detail else f'退出码 {res.returncode}'}"
        return True, f"已完成：{item.title}"
    return False, "不支持的清理操作"


_SNAPSHOT_LIMIT = 20 * 1024 * 1024
_SNAPSHOT_ROWS = {
    "cleanup_items": CleanupItem, "large_files": LargeFileItem, "app_usage": AppStorageItem,
    "dev_artifacts": DevArtifactItem, "dormant_folders": DormantFolderItem,
}


def snapshot_path(path: Path | None = None) -> Path:
    return path or Path(GLib.get_user_cache_dir()) / "ubuntu-app-manager" / "storage-snapshot.json"


@contextmanager
def _snapshot_directory(path: Path, *, create: bool):
    # 逐层打开并固定目录，避免检查后目录被替换成符号链接。
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(path.anchor or ".", flags)
    try:
        for part in path.parent.relative_to(path.anchor or ".").parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def save_storage_snapshot(report: StorageReport, path: Path | None = None) -> None:
    """仅保存扫描结果。缓存写入失败不影响本次扫描或清理。"""
    path = snapshot_path(path)
    home = report.home
    sizes = {p: n for p, n in report.dir_sizes.items()
             if n >= _DIR_CACHE_MIN_BYTES or len(p.parts) <= len(home.parts) + 2}
    data = dict(version=1, home=str(home), scanned_at=report.scanned_at,
                home_total=report.home_total, skipped_entries=report.skipped_entries,
                breakdown=report.breakdown,
                dir_sizes={str(p.relative_to(home)): n for p, n in sizes.items()},
                dir_mtimes={str(p.relative_to(home)): report.dir_mtimes[p]
                            for p in sizes if p in report.dir_mtimes})
    for key, cls in _SNAPSHOT_ROWS.items():
        names = [f.name for f in fields(cls) if f.name != "explanation"]
        data[key] = [{name: getattr(row, name) for name in names} for row in getattr(report, key)]
    try:
        payload = json.dumps(data, default=os.fspath, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > _SNAPSHOT_LIMIT:
            return
        with _snapshot_directory(path, create=True) as fd:
            try:
                if not stat.S_ISREG(os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode):
                    return
            except FileNotFoundError:
                pass
            with tempfile.NamedTemporaryFile(dir=f"/proc/self/fd/{fd}", delete=False) as tmp:
                try:
                    tmp.write(payload)
                    tmp.close()
                    os.replace(tmp.name, path.name, dst_dir_fd=fd)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
    except (OSError, ValueError):
        return


def _snapshot_number(value, *, integer=False):
    if integer:
        if type(value) is not int or not 0 <= value <= 2**64 - 1:
            raise ValueError
    elif type(value) not in (float, int) or not math.isfinite(value) or abs(value) > 253402300799:
        raise ValueError
    return value


def _snapshot_rows(rows, cls, home):
    if not isinstance(rows, list):
        raise ValueError
    schema = get_type_hints(cls)

    def user_path(value):
        if not isinstance(value, str) or "\0" in value:
            raise ValueError
        path = Path(value)
        if ".." in path.parts or path == home or not path.is_relative_to(home):
            raise ValueError
        return path

    for row in rows:
        if not isinstance(row, dict) or row.keys() != schema.keys() - {"explanation"}:
            raise ValueError
        for name, kind in schema.items():
            if kind is PathExplanation:
                row[name] = describe_path(row["path"], home)
                continue
            value = row[name]
            if kind is Path:
                row[name] = user_path(value)
            elif kind == tuple[Path, ...] or kind == tuple[str, ...]:
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError
                row[name] = tuple(map(user_path, value)) if kind == tuple[Path, ...] else tuple(value)
            elif kind in (int, float):
                _snapshot_number(value, integer=kind is int)
            elif not isinstance(value, kind) or isinstance(value, str) and "\0" in value:
                raise ValueError
        item = cls(**row)
        if cls is CleanupItem:
            if item.group not in {"system", "safe_cache", "safe_dev", "review"} or item.safety not in {SAFE, REVIEW}:
                raise ValueError
            if item.action_kind == "command":
                if item.group != "system" or item.paths:
                    raise ValueError
                _validate_system_command(item.command)
            elif item.action_kind == "empty_trash":
                if item.id != "user:trash" or item.safety != REVIEW:
                    raise ValueError
            elif item.action_kind != "trash" or not item.paths or item.command:
                raise ValueError
        yield item


def load_storage_snapshot(home: Path | None = None, path: Path | None = None, *,
                          refresh_volumes: bool = True) -> StorageReport | None:
    path = snapshot_path(path)
    try:
        root = (home or Path.home()).resolve()
        with _snapshot_directory(path, create=False) as fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > _SNAPSHOT_LIMIT:
                    return None
                data = json.loads(stream.read(_SNAPSHOT_LIMIT))
        if _snapshot_number(data["version"], integer=True) != 1 or data["home"] != str(root):
            return None

        def directories(key):
            result = {}
            for rel, value in data[key].items():
                p = Path(rel)
                if p.is_absolute() or ".." in p.parts or "\0" in rel or str(p) != rel:
                    raise ValueError
                result[root / p] = _snapshot_number(value, integer=key == "dir_sizes")
            return result

        report = StorageReport(
            home=root, volumes=(), from_cache=True, scanned_at=_snapshot_number(data["scanned_at"]),
            home_total=_snapshot_number(data["home_total"], integer=True),
            skipped_entries=_snapshot_number(data["skipped_entries"], integer=True),
            dir_sizes=directories("dir_sizes"), dir_mtimes=directories("dir_mtimes"),
            breakdown={k: _snapshot_number(n, integer=True) for k, n in data["breakdown"].items()},
            **{key: tuple(_snapshot_rows(data[key], cls, root)) for key, cls in _SNAPSHOT_ROWS.items()},
        )
        if report.scanned_at < 0 or not report.dir_mtimes.keys() <= report.dir_sizes.keys():
            return None
        if refresh_volumes:
            report.volumes = read_disk_volumes(root)
        return report
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError, RuntimeError):
        return None


def _breakdown(items):
    return {
        "safe_cache": sum(i.size for i in items if i.group in {"safe_cache", "safe_dev"}),
        "system": sum(i.size for i in items if i.group == "system"),
        "review": sum(i.size for i in items if i.group == "review"),
    }


def apply_cleanup_to_report(report: StorageReport, items: Sequence[CleanupItem] | None = None, *,
                            removed_paths: Sequence[Path] = (), emptied_trash: bool = False,
                            refresh_system: bool = False, moved_sizes: dict[Path, int] | None = None) -> StorageReport:
    """按成功操作更新扫描结果。移到主目录内的回收站并不会释放磁盘空间。"""
    home = report.home
    report.volumes = read_disk_volumes(home)
    items = items or ()
    emptied_trash |= any(i.action_kind == "empty_trash" for i in items)
    refresh_system |= any(i.action_kind == "command" for i in items)
    removed = list(removed_paths)
    removed.extend(p for i in items if i.action_kind == "trash" for p in i.paths)
    roots = _dedupe_nested_paths([p for p in removed if home in p.parents and ".." not in p.parts
                                  and not p.is_relative_to(home / ".local/share/Trash")])
    if roots or emptied_trash:
        _apply_user_cleanup(report, items, roots, emptied_trash, moved_sizes)
    if refresh_system:
        user_items = tuple(i for i in report.cleanup_items if i.group != "system")
        report.cleanup_items = user_items + tuple(_detect_system_cleanups())
    report.breakdown = _breakdown(report.cleanup_items)
    return report


def _apply_user_cleanup(report, items, roots, emptied_trash, moved_sizes):
    home = report.home
    trash = home / ".local/share/Trash"
    trash_files = trash / "files"
    sizes = {i.path: i.size for i in (*report.large_files, *report.dev_artifacts, *report.dormant_folders)}
    sizes.update({p: n for p, n in (moved_sizes or {}).items() if n})
    root_set = set(roots)
    for item in (*items, *report.cleanup_items):
        if item.action_kind != "trash":
            continue
        # 多路径清理项可能含未达到目录缓存或大文件阈值的条目。
        unknown = [p for p in item.paths if p not in report.dir_sizes and p not in sizes]
        if unknown and root_set.issuperset(unknown):
            known = sum(report.dir_sizes.get(p, sizes.get(p, 0)) for p in item.paths)
            sizes[unknown[0]] = max(0, item.size - known)

    losses = {p: report.dir_sizes.get(p, sizes.get(p, 0)) for p in roots}
    moved = sum(losses.values())
    old_trash = next((i for i in report.cleanup_items if i.id == "user:trash"), None)
    trash_size = old_trash.size if old_trash else report.dir_sizes.get(trash, 0)
    if emptied_trash:
        losses[trash] = trash_size
    root_set = set(losses)
    ancestor_losses = {}
    for path, size in losses.items():
        for parent in path.parents:
            if parent == home:
                break
            ancestor_losses[parent] = ancestor_losses.get(parent, 0) + size

    def gone(path):
        return path in root_set or not root_set.isdisjoint(path.parents)

    def remaining(paths):
        return tuple(p for p in paths if not gone(p))

    def reduced(size, paths):
        kept = remaining(paths)
        if not kept:
            return 0
        if len(kept) < len(paths) and all(p in report.dir_sizes or p in sizes for p in kept):
            return sum(report.dir_sizes.get(p, sizes.get(p, 0)) for p in kept)
        return max(0, size - sum(losses.get(p, ancestor_losses.get(p, 0)) for p in paths))

    for p in tuple(report.dir_sizes):
        if gone(p):
            report.dir_sizes.pop(p)
            report.dir_mtimes.pop(p, None)
    for parent, size in ancestor_losses.items():
        if parent in report.dir_sizes:
            report.dir_sizes[parent] = max(0, report.dir_sizes[parent] - size)

    if emptied_trash:
        trash_size = 0
    if moved and not emptied_trash:
        report.dir_sizes.setdefault(trash, trash_size)
        report.dir_sizes.setdefault(trash_files, max(0, trash_size - report.dir_sizes.get(trash / "info", 0)))
        for parent in (trash_files, trash, trash.parent, trash.parent.parent):
            report.dir_sizes[parent] = report.dir_sizes.get(parent, 0) + moved
            report.dir_mtimes[parent] = time.time()
        trash_size += moved
    if emptied_trash:
        report.home_total = max(0, report.home_total - sum(losses.values()))
    report.dir_sizes[home] = report.home_total

    report.large_files = tuple(i for i in report.large_files if not gone(i.path))
    report.dev_artifacts = tuple(replace(i, size=size) for i in report.dev_artifacts
                                 if (size := reduced(i.size, (i.path,))))
    folders = []
    for folder in report.dormant_folders:
        size = reduced(folder.size, (folder.path,))
        if size:
            nested = folder_insights(folder.path, report)
            paths = {i.path for i in nested}
            cleanable = sum(i.size for i in nested if paths.isdisjoint(i.path.parents))
            folders.append(replace(folder, size=size, internal_artifact_count=len(nested),
                                   internal_cleanable_size=cleanable))
    report.dormant_folders = tuple(folders)
    apps = []
    for app in report.app_usage:
        total = reduced(app.total_size, app.all_paths)
        if total:
            cache = min(total, reduced(app.cache_size, app.cache_paths))
            apps.append(replace(app, all_paths=remaining(app.all_paths), cache_paths=remaining(app.cache_paths),
                                total_size=total, cache_size=cache, data_size=total - cache))
    report.app_usage = tuple(sorted(apps, key=lambda a: -a.total_size))

    cleanups = []
    for item in report.cleanup_items:
        if item.id == "user:trash":
            continue
        if item.group == "system":
            cleanups.append(item)
        elif size := reduced(item.size, item.paths):
            paths = remaining(item.paths)
            hint = item.location_hint if paths == item.paths else "，".join(_display_path(p, home) for p in paths[:2])
            cleanups.append(replace(item, paths=paths, size=size, location_hint=hint))
    if trash_size:
        rule = next(r for r in KNOWN_USER_CACHE_RULES if r.id == "user:trash")
        cleanups.append(CleanupItem(
            id=rule.id, title=rule.title, group="review", safety=rule.safety, size=trash_size,
            summary=rule.summary, impact=rule.impact, icon=rule.icon, action_kind="empty_trash",
            paths=tuple(home / rel for rel in rule.rel_paths), location_hint=_display_path(trash, home),
        ))
    report.cleanup_items = tuple(cleanups)
