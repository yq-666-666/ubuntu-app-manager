"""原生 Steam 启动器与用户自行下载的客户端分开处理。"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from catalog import AppEntry, _desktop_file, _owned_file, _plain
from operations import (
    FileVersion, apt_removal_command, apt_removal_state, preview_apt_removal, trash_confirmed_files,
)


_LAUNCHERS = ("steam-launcher", "steam-installer", "steam")
_PROC = Path("/proc")
# 不按名称相似度猜测其他客户端、兼容工具或用户备份的归属。
_CLIENT_DIRS = frozenset("""
    appcache bin clientui config controller_base friends graphics legacycompat linux32 linux64
    logs package public resource steam steamapps steamrt32 steamrt64 steamui tenfoot
    ubuntu12_32 ubuntu12_64 userdata
""".split())
_CLIENT_FILES = frozenset("""
    GameOverlayRenderer64.dll ThirdPartyLegalNotices-Chromium.html ThirdPartyLegalNotices.css
    ThirdPartyLegalNotices.doc ThirdPartyLegalNotices.html bootstrap.tar.xz fossilize_engine_filters.json
    local.vdf steam.sh steam_msg.sh steam_subscriber_agreement.txt steamclient.dll steamclient64.dll
    update_hosts_cached.vdf
""".split())
_SETTINGS = frozenset("""
    bin bin32 bin64 exportedsettings.json registry.vdf root sdk32 sdk64 steam steam.pid steam.pipe steam.token
""".split())
_USER_DATA = {"7", "config", "gamerecordings", "inventorymsgcache", "querycache", "ugcmsgcache", "ugsmsgcache"}


def is_launcher(entry: AppEntry) -> bool:
    return entry.source == "apt" and (entry.package or "").partition(":")[0] in _LAUNCHERS


def includes_launcher(packages) -> bool:
    return any(name.partition(":")[0] in _LAUNCHERS for name in packages)


def client_exists() -> bool:
    """仅用于显示入口。点击后才检查进程、软件包和目录内容。"""
    root = Path.home() / ".local/share/Steam"
    return (not root.is_symlink() and _owned_file(root / "steam.sh") and any(
        not (root / folder).is_symlink() and _owned_file(root / folder / "steam")
        for folder in ("steamrt64", "ubuntu12_32")
    ))


def require_stopped() -> None:
    root = Path.home() / ".local/share/Steam"
    for proc in _PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            try:
                running = (proc / "exe").readlink().is_relative_to(root)
            except (PermissionError, FileNotFoundError):
                running = False
            if not running:
                running = (proc / "comm").read_bytes().strip() in {b"steam", b"steamwebhelper"}
        except (FileNotFoundError, ProcessLookupError):
            continue
        if running:
            raise OSError("Steam 仍在运行，请在 Steam 菜单中选择“退出”，再重试")


@dataclass(frozen=True)
class SteamRemoval:
    files: tuple[tuple[str, FileVersion], ...]
    size: int
    changed: int
    launcher_config: bool = False


def _link_to(link: Path, target: Path) -> bool:
    return (link.is_symlink() and link.lstat().st_uid == os.getuid()
            and link.parent / link.readlink() == target)


def _check_roots(client: Path, settings: Path) -> None:
    for path in (client, settings):
        if (path.resolve(strict=True) != path or not path.is_dir()
                or path.lstat().st_uid != os.getuid()):
            raise OSError(f"无法确认 Steam 目录的归属，已保留 {path}")
    if not all(_link_to(settings / link, client) for link in ("root", "steam")):
        raise OSError("Steam 使用了其他安装目录，已保留本地文件")
    if not client_exists():
        raise OSError("无法核实 Steam 客户端文件")
    # 同一文件系统的绑定挂载也不允许随目录移动。
    for line in (_PROC / "self/mountinfo").read_text(errors="replace").splitlines():
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
        if mount.is_relative_to(client) or mount.is_relative_to(settings):
            raise OSError("Steam 目录中有挂载点，已保留本地文件")


def _check_games(client: Path) -> None:
    for child in client.iterdir():
        if child.is_symlink() or child.name not in (_CLIENT_DIRS if child.is_dir() else _CLIENT_FILES):
            raise OSError("Steam 目录中有无法确认归属的文件，请先手动核对")
        if child.name not in {"steamapps", "userdata"}:
            continue
        for item in child.iterdir():
            if child.name == "steamapps":
                if item.name == "libraryfolders.vdf" and _owned_file(item):
                    continue
                if item.is_symlink() or not item.is_dir() or any(item.iterdir()):
                    raise OSError("Steam 游戏库中还有文件，请先核对游戏、模组和下载内容")
            else:
                if item.is_symlink() or not item.is_dir() or not item.name.isdecimal():
                    raise OSError("无法确认 Steam 用户数据的范围，请先备份")
                for data in item.iterdir():
                    # 7 是客户端自身的设置。其他应用编号可能包含本地存档。
                    if (data.is_symlink() or data.name not in _USER_DATA or not data.is_dir()
                            or (data.name == "gamerecordings" and any(data.iterdir()))):
                        raise OSError("Steam 中可能还有游戏存档、截图或录像，请先备份并手动核对")


def _related_files(home: Path, client: Path, desktop: Path):
    for name, target in ((".steampid", "steam.pid"), (".steampath", "sdk32/steam")):
        path = home / name
        if _link_to(path, home / ".steam" / target):
            yield name, FileVersion.read(path)
    shortcut = desktop / "steam.desktop"
    if desktop.is_relative_to(home) and desktop.resolve() == desktop and _owned_file(shortcut):
        key = _desktop_file(shortcut)
        if (key and _plain(key, "Type") == "Application" and _plain(key, "Name") == "Steam"
                and _plain(key, "Exec") in {"/usr/bin/steam %U", "/usr/games/steam %U", "steam %U"}):
            yield "桌面快捷方式", FileVersion.read(shortcut)
    layers = home / ".local/share/vulkan/implicit_layer.d"
    if layers.resolve() != layers:
        return
    for arch, folder in (("i386", "steamrt32"), ("x86_64", "steamrt64")):
        for name, library in (("steamoverlay", "steamoverlayvulkanlayer.so"),
                              ("steamfossilize", "libVkLayer_steam_fossilize.so")):
            path = layers / f"{name}_{arch}.json"
            if not _owned_file(path) or path.stat().st_size > 65536:
                continue
            try:
                target = json.loads(path.read_text(encoding="utf-8"))["layer"]["library_path"]
            except (ValueError, KeyError, TypeError):
                continue
            if target == str(client / folder / library):
                yield "Vulkan 图层", FileVersion.read(path)


def _raise(error):
    raise error


def _check_launchers() -> bool:
    if shutil.which("steam") or Path("/usr/games/steam").exists():
        raise OSError("仍能找到 Steam 启动器，请先核对安装来源")
    states = {package: apt_removal_state(package) for package in _LAUNCHERS}
    return states["steam-launcher"] == "config-files"


def plan_removal(desktop: Path) -> SteamRemoval:
    """只支持默认原生安装，拒绝重装、运行中、游戏库非空和自定义目录。"""
    home = Path.home()
    client, settings = home / ".local/share/Steam", home / ".steam"
    require_stopped()
    launcher_config = _check_launchers()
    _check_roots(client, settings)
    if any(p.name not in _SETTINGS or (not p.is_symlink() and p.is_dir()) for p in settings.iterdir()):
        raise OSError("Steam 配置目录中有未识别的内容，请先手动核对")
    _check_games(client)
    files = (("本地客户端及用户数据", FileVersion.read(client)),
             ("Steam 配置和链接", FileVersion.read(settings)),
             *_related_files(home, client, desktop))
    size = changed = 0
    linked = set()
    for root in (client, settings):
        size += root.lstat().st_blocks * 512
        for folder, dirs, names, fd in os.fwalk(root, onerror=_raise):
            # 运行库会链接系统目录。即便禁止递归，旧版 fwalk 仍会先尝试打开链接。
            children = dirs + names
            dirs.clear()
            for name in children:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if info.st_uid != os.getuid():
                    raise OSError("Steam 目录中有其他用户的文件，已停止清理")
                if stat.S_ISDIR(info.st_mode):
                    if (name.casefold() in {"steamapps", "steamlibrary", "backups", "saves", "screenshots"}
                            and Path(folder) != client):
                        raise OSError("检测到嵌套的游戏库或备份，请先手动核对")
                    dirs.append(name)
                elif info.st_nlink > 1:
                    key = info.st_dev, info.st_ino
                    if key in linked:
                        continue
                    linked.add(key)
                size += info.st_blocks * 512
                changed = max(changed, info.st_ctime_ns)
    return SteamRemoval(files, size, changed, launcher_config)


def _purge_old_config() -> None:
    """仅当旧版卸载留下配置时才允许单独清除，绝不代替新安装的启动器卸载。"""
    package = "steam-launcher"
    if preview_apt_removal(package) != [package] or apt_removal_state(package) != "config-files":
        raise OSError("Steam 启动器状态已变化，请重新确认")
    result = subprocess.run(apt_removal_command(package), stdin=subprocess.DEVNULL,
                            capture_output=True, start_new_session=True)
    if result.returncode == 126:
        raise OSError("已取消系统授权，本地文件已保留")
    if result.returncode or apt_removal_state(package) != "not-installed":
        raise OSError("未确认 Steam 启动器配置已清除，本地文件已保留")


def trash_steam(desktop: Path, expected: SteamRemoval, *, purge_config=False) -> None:
    def recheck():
        if plan_removal(desktop) != expected:
            raise OSError("Steam 本地文件已变化，请重新确认")
        if purge_config:
            if not expected.launcher_config:
                raise OSError("确认清单中没有 Steam 启动器配置")
            _purge_old_config()
            if plan_removal(desktop) != replace(expected, launcher_config=False):
                raise OSError("已清除启动器配置。授权期间本地文件已变化，请重新确认")

    def before_move(version):
        if version.path.parent.resolve(strict=True) != version.path.parent:
            raise OSError("Steam 文件位置已变化，请重新确认")
        if version in (expected.files[0][1], expected.files[1][1]):
            require_stopped()
            _check_games(expected.files[0][1].path)

    try:
        trash_confirmed_files(expected.files, recheck, before_move)
    except OSError as exc:
        client, settings = (v.path for _, v in expected.files[:2])
        if client.exists() and not os.path.lexists(settings):
            raise OSError(f"{exc} 请先从回收站还原 .steam 及已移走的项目，再重试。") from exc
        raise
