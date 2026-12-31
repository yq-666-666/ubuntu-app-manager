"""对手动安装的本地应用做可回收、可验证的清理。

这类应用没有 APT/Snap/Flatpak 的包记录。模块只处理能够从用户自己的
启动脚本、菜单入口和桌面快捷方式逐项核实的文件，不执行启动脚本，也不
删除配置目录或用户文档。
"""

from __future__ import annotations

import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path

from gi.repository import GLib

import running_apps
from catalog import AppEntry, USER_APPLICATIONS, _exec_argv, _load_desktop
from operations import DesktopIndex, FileVersion, trash_confirmed_files


@dataclass(frozen=True)
class LocalRemoval:
    """用户确认时的完整清单。所有路径均是确认时读取的版本。"""

    bundle: FileVersion
    wrapper: FileVersion
    icon: FileVersion | None
    launcher: FileVersion
    shortcut: FileVersion | None
    warning: str = ""

    @property
    def files(self) -> tuple[tuple[str, FileVersion], ...]:
        values = (
            ("程序目录", self.bundle),
            ("启动脚本", self.wrapper),
            ("应用图标", self.icon),
            ("应用菜单入口", self.launcher),
            ("桌面快捷方式", self.shortcut),
        )
        return tuple((label, version) for label, version in values if version is not None)


def _user_data_root() -> Path:
    root = Path(GLib.get_user_data_dir())
    if not root.is_absolute():
        raise OSError("用户数据目录不是绝对路径")
    return root


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _owned_regular(path: Path, *, executable: bool = False) -> bool:
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and (not executable or os.access(path, os.X_OK)))
    except OSError:
        return False


def _script_target(wrapper: Path, root: Path) -> tuple[Path, Path]:
    """从脚本中读取 ``exec /data/app/app-binary``，从不执行脚本。"""
    if not _owned_regular(wrapper, executable=True) or wrapper.stat().st_size > 1024 * 1024:
        raise ValueError("无法确认应用启动脚本")
    try:
        text = wrapper.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError("应用启动脚本无法读取") from error

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            argv = shlex.split(stripped, comments=False, posix=True)
        except ValueError:
            continue
        if len(argv) < 2 or argv[0] != "exec":
            continue
        target = Path(argv[1])
        if not target.is_absolute() or ".." in target.parts:
            continue
        target = target.absolute()
        if not _owned_regular(target, executable=True):
            continue
        bundle = target.parent
        # 仅允许程序目录位于用户数据目录下，避免把脚本指向的任意文件
        # 当成应用本体移入回收站。目录本身也必须是用户拥有的真实目录。
        try:
            bundle_info = bundle.lstat()
        except OSError:
            continue
        if (not bundle.is_dir() or bundle_info.st_uid != os.getuid() or bundle.is_symlink()
                or bundle == root or not _inside(bundle, root)):
            continue
        return bundle, target
    raise ValueError("无法从启动脚本确认程序目录")


def local_app_candidate(entry: AppEntry) -> bool:
    """判断入口是否像可核实的手动安装应用，不改动任何文件。"""
    if entry.source != "other" or not entry.desktop_path or entry.desktop_path.parent != USER_APPLICATIONS:
        return False
    command = _exec_argv(entry.exec_line)
    if not command or not command[0].startswith("/"):
        return False
    try:
        _script_target(Path(command[0]), _user_data_root())
    except (OSError, ValueError):
        return False
    return True


def _icon_path(entry: AppEntry, root: Path) -> Path | None:
    value = entry.icon or ""
    if not value.startswith("/"):
        return None
    path = Path(value)
    if not _inside(path, root) or not _owned_regular(path):
        return None
    return path


def _same_entry(path: Path, entry: AppEntry) -> bool:
    try:
        return _load_desktop(path, {}) == entry
    except OSError:
        return False


def plan_local_removal(entry: AppEntry, desktop: Path) -> LocalRemoval:
    """返回手动安装应用的可恢复卸载清单。

    只接受用户级菜单入口。程序目录必须由该入口的启动脚本明确指向，
    菜单、图标和桌面快捷方式都会在移动前再次校验。
    """
    if entry.source != "other" or not entry.desktop_path or entry.desktop_path.parent != USER_APPLICATIONS:
        raise ValueError("无法确认手动安装应用的菜单入口")
    menu = entry.desktop_path
    if not _owned_regular(menu) or not _same_entry(menu, entry):
        raise OSError("应用菜单入口已改变，请刷新后重新确认")
    command = _exec_argv(entry.exec_line)
    if not command or not command[0].startswith("/"):
        raise ValueError("无法确认应用启动脚本")
    wrapper = Path(command[0])
    root = _user_data_root()
    bundle, _binary = _script_target(wrapper, root)
    bundle_version = FileVersion.read(bundle)
    wrapper_version = FileVersion.read(wrapper)
    launcher_version = FileVersion.read(menu)
    if (_same_entry(menu, entry) is False or FileVersion.read(menu) != launcher_version
            or FileVersion.read(wrapper) != wrapper_version or FileVersion.read(bundle) != bundle_version):
        raise OSError("应用文件已改变，请刷新后重新确认")

    icon = _icon_path(entry, root)
    if icon and _inside(icon, bundle):
        icon = None
    icon_version = FileVersion.read(icon) if icon else None
    warning = ""
    try:
        shortcut = DesktopIndex(desktop).lookup(entry)
    except FileExistsError as error:
        shortcut, warning = None, str(error)
    if shortcut and not _owned_regular(shortcut.path):
        shortcut, warning = None, "无法确认桌面快捷方式的归属，将保留该文件"
    running_apps.require_files_stopped(entry.name, wrapper, directory=bundle)
    return LocalRemoval(bundle_version, wrapper_version, icon_version, launcher_version, shortcut, warning)


def trash_local_app(entry: AppEntry, desktop: Path, expected: LocalRemoval) -> None:
    """再次核对后，把清单逐项移到回收站，失败时绝不永久删除。"""
    def recheck() -> None:
        if plan_local_removal(entry, desktop) != expected:
            raise OSError("程序目录、启动器或快捷方式已改变，请重新确认")

    def before_move(version: FileVersion) -> None:
        if version == expected.launcher and not _same_entry(version.path, entry):
            raise OSError("应用菜单入口已改变，请重新确认")

    trash_confirmed_files(expected.files, recheck, before_move)
