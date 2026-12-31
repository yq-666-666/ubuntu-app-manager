"""应用管家的本地文件操作。所有移除都必须与用户确认时的对象一致。"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gi.repository import Gio, GLib

import cli_tools
import running_apps
import store_updates
from catalog import (
    AppEntry, USER_APPLICATIONS, WebApp, _appimage_entry, _exec_argv, _load_desktop, _owned_file,
    appimage_target, is_managed_appimage,
)


def desktop_directory() -> Path:
    location = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
    return Path(location) if location else Path.home() / "Desktop"


def launcher_path(directory: Path, entry: AppEntry) -> Path:
    name = entry.desktop_id
    if Path(name).name != name or not name.endswith(".desktop"):
        raise ValueError("启动器文件名无效")
    return directory / name


@dataclass(frozen=True)
class FileVersion:
    path: Path
    device: int
    inode: int
    changed: int
    size: int

    @classmethod
    def read(cls, path: Path) -> FileVersion:
        return cls.from_stat(path, path.lstat())

    @classmethod
    def from_stat(cls, path: Path, info: os.stat_result) -> FileVersion:
        return cls(path, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)


class DesktopIndex:
    """同一轮刷新只读取一次目录，也识别 MuJoCo.desktop 之类的大小写差异。"""

    def __init__(self, directory: Path):
        self.directory = directory
        self.names: dict[str, list[Path]] = {}
        try:
            for path in directory.iterdir():
                if path.suffix.casefold() == ".desktop":
                    self.names.setdefault(path.name.casefold(), []).append(path)
        except FileNotFoundError:
            pass

    def lookup(self, entry: AppEntry) -> FileVersion | None:
        matches = self.names.get(entry.desktop_id.casefold(), [])
        if not matches:
            return None
        exact = launcher_path(self.directory, entry)
        if len(matches) > 1 and exact not in matches:
            raise FileExistsError("桌面有多个相似文件，请先在桌面文件夹中核对")
        path = exact if exact in matches else matches[0]
        try:
            version = FileVersion.read(path)
        except FileNotFoundError:
            return None
        if entry.desktop_path and (
            path.parent.samefile(entry.desktop_path.parent)
            or (not path.is_symlink() and path.samefile(entry.desktop_path))
        ):
            raise OSError("已保留应用菜单中的原始启动器")
        key = GLib.KeyFile()
        try:
            valid = (
                path.is_file()
                and path.stat().st_size < 4 * 1024 * 1024
                and key.load_from_file(str(path), GLib.KeyFileFlags.NONE)
                and key.get_string("Desktop Entry", "Type") == "Application"
                and key.get_string("Desktop Entry", "Exec") == entry.exec_line
            )
        except GLib.Error:
            valid = False
        if not valid:
            raise FileExistsError(f"桌面已有同名文件，无法确认归属，已保留 {path.name}")
        return version


def desktop_content(entry: AppEntry, *, integrate: bool = False) -> str:
    if entry.source == "cli":
        raise ValueError("命令行工具不创建桌面快捷方式")
    if entry.desktop_path:
        text = entry.desktop_path.read_text(encoding="utf-8")
        key = GLib.KeyFile()
        key.load_from_data(text, len(text.encode("utf-8")), GLib.KeyFileFlags.NONE)
        if key.get_string("Desktop Entry", "Exec") != entry.exec_line:
            raise OSError("启动器已更改，请刷新后再试")
        return text
    key = GLib.KeyFile()
    for name, value in (
        ("Type", "Application"), ("Name", entry.name), ("Exec", entry.exec_line),
        ("Icon", entry.icon or "application-x-executable"), ("Categories", "Utility;"),
    ):
        key.set_string("Desktop Entry", name, value)
    key.set_boolean("Desktop Entry", "Terminal", False)
    if integrate and entry.appimage_path:
        key.set_string("Desktop Entry", "X-UbuntuAppManager-AppImage", str(entry.appimage_path))
    return key.to_data()[0]


def _write_launcher(path: Path, content: str) -> None:
    # 排他创建，单个与批量操作都不覆盖用户文件，也不沿既有链接写入。
    with path.open("x", encoding="utf-8") as stream:
        stream.write(content)
        stream.flush()
        os.fchmod(stream.fileno(), 0o755)


def appimage_approval(entry: AppEntry) -> FileVersion | None:
    """尚未加入应用菜单，或需要赋予执行权限的独立文件应先由用户确认。"""
    path = entry.appimage_path
    if path and (not entry.desktop_path or not path.stat().st_mode & stat.S_IXUSR):
        if not is_managed_appimage(path):
            raise OSError("无法确认 AppImage 的位置或所有者")
        return FileVersion.read(path)
    return None


def ensure_appimage_executable(entry: AppEntry, approved: FileVersion | None = None) -> None:
    if not entry.appimage_path:
        return
    if not is_managed_appimage(entry.appimage_path):
        raise OSError("AppImage 路径或所有者已更改，请先刷新")
    with os.fdopen(
        os.open(entry.appimage_path, os.O_RDONLY | os.O_NOFOLLOW), "rb"
    ) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("AppImage 文件已更改")
        current = FileVersion.from_stat(entry.appimage_path, info)
        if approved or not entry.desktop_path or not info.st_mode & stat.S_IXUSR:
            if current != approved:
                raise OSError("请先确认当前的 AppImage 文件")
        if not info.st_mode & stat.S_IXUSR:
            os.fchmod(file.fileno(), stat.S_IMODE(info.st_mode) | stat.S_IXUSR)


def create_shortcut(entry: AppEntry, directory: Path, approved: FileVersion | None = None) -> bool:
    """返回桌面环境是否已成功标记快捷方式为可信。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = launcher_path(directory, entry)
    if DesktopIndex(directory).lookup(entry):
        raise FileExistsError(path)
    ensure_appimage_executable(entry, approved)
    _write_launcher(path, desktop_content(entry))
    try:
        return Gio.File.new_for_path(str(path)).set_attribute_string(
            "metadata::trusted", "true", Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS
        )
    except GLib.Error:
        return False


def trash_shortcut(entry: AppEntry, directory: Path, expected: FileVersion) -> None:
    current = DesktopIndex(directory).lookup(entry)
    if current is None:
        raise FileNotFoundError("快捷方式已不在桌面")
    if current != expected:
        raise OSError("快捷方式已更改，未移除。请重新确认")
    if not Gio.File.new_for_path(str(current.path)).trash():
        raise OSError("无法将快捷方式移到回收站")


@dataclass(frozen=True)
class AppImageRemoval:
    image: FileVersion
    launcher: FileVersion | None
    shortcut: FileVersion | None
    warning: str = ""

    @property
    def files(self) -> tuple[tuple[str, FileVersion], ...]:
        files = (("程序文件", self.image), ("应用菜单入口", self.launcher), ("桌面快捷方式", self.shortcut))
        return tuple((label, version) for label, version in files if version is not None)


def appimage_selection_target(entry: AppEntry) -> Path | None:
    """其他工具创建的用户级启动器必须由用户手选原文件，不能单凭 Exec 卸载。"""
    if (entry.source != "appimage" or entry.appimage_path
            or not entry.desktop_path or entry.desktop_path.parent != USER_APPLICATIONS):
        return None
    path = appimage_target(entry)
    if path and is_managed_appimage(path) and _owned_file(entry.desktop_path):
        return path
    return None


def _other_appimage_launchers(entry: AppEntry, path: Path) -> int:
    count = 0
    target = os.path.realpath(path)
    for candidate in USER_APPLICATIONS.glob("*.desktop"):
        if candidate == entry.desktop_path:
            continue
        other = _load_desktop(candidate, {})
        if other and (executable := appimage_target(other)) and os.path.realpath(executable) == target:
            count += 1
    return count


def plan_appimage_removal(entry: AppEntry, desktop: Path, *, selected: Path | None = None) -> AppImageRemoval:
    """核对下载文件、管家集成的入口，或用户另外选定的原文件。"""
    path = entry.appimage_path
    if path is None and selected is not None:
        if selected != appimage_selection_target(entry):
            raise ValueError("选择的文件与启动器不匹配，请核对原文件")
        path = selected
    if entry.source != "appimage" or not path or not is_managed_appimage(path):
        raise ValueError("无法确认 AppImage 的位置或所有者，请刷新后重试")
    image = FileVersion.read(path)
    menu = launcher_path(USER_APPLICATIONS, entry)
    launcher = None
    if entry.desktop_path:
        if entry.desktop_path != menu or not _owned_file(menu):
            raise ValueError("无法确认 AppImage 的菜单入口")
        launcher = FileVersion.read(menu)
        if _load_desktop(menu, {}) != entry or FileVersion.read(menu) != launcher:
            raise OSError("应用菜单入口已改变，请刷新后重新确认")
    elif entry != _appimage_entry(path) or os.path.lexists(menu):
        raise OSError("AppImage 入口已改变，请刷新后重新确认")

    warning = ""
    try:
        shortcut = DesktopIndex(desktop).lookup(entry)
    except FileExistsError as error:
        shortcut, warning = None, str(error)
    if shortcut and not _owned_file(shortcut.path):
        shortcut, warning = None, "无法确认桌面快捷方式的归属，将保留该文件"
    shared = _other_appimage_launchers(entry, path)
    if shared:
        warning = (warning + f"\n另有 {shared} 个用户菜单入口也使用这个文件。卸载后将无法通过它们启动程序。").strip()
    if not is_managed_appimage(path) or FileVersion.read(path) != image:
        raise OSError("AppImage 文件已改变，请刷新后重新确认")
    running_apps.require_files_stopped(entry.name, image.path, image=True)
    return AppImageRemoval(image, launcher, shortcut, warning)


def trash_appimage(entry: AppEntry, desktop: Path, expected: AppImageRemoval) -> None:
    def recheck():
        selected = expected.image.path if not entry.appimage_path else None
        if plan_appimage_removal(entry, desktop, selected=selected) != expected:
            raise OSError("程序文件或快捷方式已改变，请重新确认")

    def before_move(version):
        if version == expected.launcher and _load_desktop(version.path, {}) != entry:
            raise OSError("应用菜单入口已改变，请重新确认")

    trash_confirmed_files(expected.files, recheck, before_move)


def trash_confirmed_files(files: tuple[tuple[str, FileVersion], ...],
                          recheck: Callable[[], None], before_move: Callable[[FileVersion], None]) -> None:
    """核对整份清单，再逐个移入回收站。先处理入口，最后才移动程序本体。"""
    for label, version in files:
        info = Gio.File.new_for_path(str(version.path)).query_info(
            "access::can-trash", Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS
        )
        if info.has_attribute("access::can-trash") and not info.get_attribute_boolean("access::can-trash"):
            raise OSError(f"{label}无法移到回收站，已停止卸载")

    recheck()
    moved = []
    for label, version in reversed(files):
        try:
            before_move(version)
            if FileVersion.read(version.path) != version:
                raise OSError(f"{label}已改变，请重新确认")
            if not Gio.File.new_for_path(str(version.path)).trash():
                raise OSError(f"{label}无法移到回收站")
            moved.append(label)
            if os.path.lexists(version.path):
                raise OSError(f"原位置仍有文件，请核对 {version.path}")
        except (OSError, GLib.Error) as error:
            if moved:
                raise OSError(f"{'、'.join(moved)}已移到回收站。{error}") from error
            raise


@dataclass(frozen=True)
class WebRemoval:
    launcher: FileVersion
    shortcut: FileVersion | None
    warning: str = ""
    profile_identity: tuple[int, int] | None = None


def plan_web_removal(entry: AppEntry, desktop: Path) -> WebRemoval:
    """仅允许清理已核实的用户级启动器，浏览器负责真正卸载网页应用。"""
    path = launcher_path(USER_APPLICATIONS, entry)
    if entry.source != "web" or not entry.web_app or entry.desktop_path != path:
        raise ValueError("无法确认网页应用的来源")
    launcher = FileVersion.read(path)
    if _load_desktop(path, {}) != entry or launcher != FileVersion.read(path):
        raise OSError("网页应用入口已改变，请刷新后重新确认")
    # 等待浏览器退出期间，配置可能被删除并以同名目录重建。
    # 浏览器正常使用会改变目录时间，所以这里仅比较设备和 inode。
    profile = web_profile_path(entry.web_app)
    identity = None
    if profile:
        try:
            info = profile.stat()
            identity = (info.st_dev, info.st_ino)
        except OSError:
            pass
    try:
        shortcut = DesktopIndex(desktop).lookup(entry)
    except FileExistsError as error:
        return WebRemoval(launcher, None, str(error), identity)
    return WebRemoval(launcher, shortcut, profile_identity=identity)


def trash_web_launchers(entry: AppEntry, desktop: Path, expected: WebRemoval) -> None:
    if plan_web_removal(entry, desktop) != expected:
        raise OSError("网页应用入口或桌面快捷方式已改变，请重新确认")
    if expected.shortcut:
        trash_shortcut(entry, desktop, expected.shortcut)
    path = expected.launcher.path
    try:
        if FileVersion.read(path) != expected.launcher:
            raise OSError("应用菜单入口已改变，未移除")
        if not Gio.File.new_for_path(str(path)).trash():
            raise OSError("无法将应用菜单入口移到回收站")
    except (OSError, GLib.Error) as error:
        if expected.shortcut:
            raise OSError(f"桌面快捷方式已移到回收站，菜单入口清理失败。{error}") from error
        raise


def web_management_url(app: WebApp) -> str:
    if not re.fullmatch(r"[a-p]{32}", app.app_id):
        raise ValueError("网页应用 ID 无效")
    if app.browser == "msedge":
        return "edge://apps/details/app/" + app.app_id
    if app.browser in ("chrome", "chromium"):
        return "chrome://app-settings/" + app.app_id
    raise ValueError("不支持此浏览器")


def web_profile_path(app: WebApp) -> Path | None:
    directories = {"chrome": "google-chrome", "msedge": "microsoft-edge", "chromium": "chromium"}
    if app.browser not in directories or not re.fullmatch(r"Default|Profile [0-9]+", app.profile):
        return None
    config = Path(os.environ.get("CHROME_CONFIG_HOME") or GLib.get_user_config_dir())
    if not config.is_absolute() or os.environ.get("CHROME_USER_DATA_DIR"):
        return None
    profile = config / directories[app.browser] / app.profile
    return profile if profile.is_dir() else None


def web_resources_missing(app: WebApp) -> bool:
    """资源文件缺失是清理入口的提示，单凭它不能断定浏览器已卸载。"""
    profile = web_profile_path(app)
    if profile is None or not re.fullmatch(r"[a-p]{32}", app.app_id):
        return False
    resources = profile / "Web Applications" / "Manifest Resources"
    return resources.is_dir() and not (resources / app.app_id).exists()


_WEB_BROWSERS = {
    "chrome": ("/usr/bin/google-chrome-stable", "/usr/bin/google-chrome", "/opt/google/chrome/google-chrome"),
    "msedge": ("/usr/bin/microsoft-edge-stable", "/usr/bin/microsoft-edge", "/opt/microsoft/msedge/microsoft-edge"),
    "chromium": ("/usr/bin/chromium", "/usr/bin/chromium-browser"),
}


def standard_web_launcher(entry: AppEntry) -> bool:
    """自定义脚本和环境变量可能改用其他浏览器配置，只能用来识别本机入口。"""
    app = entry.web_app
    argv = _exec_argv(entry.exec_line)
    if not app or not argv or argv[0] not in _WEB_BROWSERS.get(app.browser, ()):
        return False
    flags = argv[1:]
    if app.browser == "msedge" and flags and flags[-1].startswith("--app-url="):
        flags = flags[:-1]
    return len(flags) == 2 and set(flags) == {"--app-id=" + app.app_id, "--profile-directory=" + app.profile}


def web_browser_command(app: WebApp) -> list[str] | None:
    """只打开现有的浏览器配置。绝不把启动器的自定义命令交给卸载操作。"""
    if web_profile_path(app) is None:
        return None
    for binary in _WEB_BROWSERS[app.browser]:
        if Path(binary).is_file() and os.access(binary, os.X_OK):
            # 外部传入的浏览器内部地址通常会被过滤。
            return [binary, "--profile-directory=" + app.profile, "--new-window", "about:blank"]
    return None


def integrate_appimage(entry: AppEntry, approved: FileVersion | None = None) -> Path:
    if not entry.appimage_path or entry.desktop_path:
        raise ValueError("仅支持尚未加入菜单的 AppImage")
    ensure_appimage_executable(entry, approved)
    USER_APPLICATIONS.mkdir(parents=True, exist_ok=True)
    target = launcher_path(USER_APPLICATIONS, entry)
    _write_launcher(target, desktop_content(entry, integrate=True))
    return target


def open_application(entry: AppEntry, approved: FileVersion | None = None) -> None:
    ensure_appimage_executable(entry, approved)
    if entry.desktop_path:
        try:
            info = Gio.DesktopAppInfo.new_from_filename(str(entry.desktop_path))
        except TypeError:
            info = None
        if not info:
            argv = _exec_argv(entry.exec_line)
            if argv and not shutil.which(argv[0]):
                raise FileNotFoundError(f"找不到可执行程序 {argv[0]}")
            raise ValueError(f"无法读取启动器 {entry.desktop_id}，请刷新后重试")
        info.launch([], None)
    elif entry.appimage_path:
        subprocess.Popen([str(entry.appimage_path)], start_new_session=True)
    else:
        raise ValueError("找不到应用启动器")


def _apt_removal_action(package: str) -> str:
    # Valve 的启动器将软件源作为配置文件安装。仅对此包预演并明确确认清除配置。
    return "purge" if package.partition(":")[0] == "steam-launcher" else "remove"


def apt_removal_command(package: str) -> list[str]:
    return ["pkexec", "/usr/bin/apt-get", _apt_removal_action(package), "-y", "--", package]


def uninstall_command(entry: AppEntry) -> list[str] | None:
    if entry.source == "cli":
        if entry.cli and entry.package == entry.cli.package and entry.cli.uninstall_command:
            return list(entry.cli.uninstall_command)
        return None
    package = entry.package
    if not package:
        return None
    if entry.source == "apt" and re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?", package):
        return apt_removal_command(package)
    if entry.source == "snap" and re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:_[a-z0-9]+)?", package):
        return ["pkexec", "/usr/bin/snap", "remove", package]
    if (entry.source == "flatpak" and entry.flatpak_scope in {"user", "system"}
            and re.fullmatch(r"(?:[A-Za-z_]\w*\.){2,}[A-Za-z_][\w-]*", package, re.ASCII)):
        return ["flatpak", "uninstall", f"--{entry.flatpak_scope}", "-y", package]
    return None


def trash_cli(tool: cli_tools.CliTool) -> None:
    """仅移动安装记录逐项核实的独立 CLI 文件，配置目录和其他版本保留。"""
    if not tool.removal_files:
        raise ValueError("该工具没有可确认的程序文件清单")
    cli_tools.confirm_tool(tool)
    link, program, *records = tool.removal_files
    files = (("程序文件", FileVersion.read(program)),
             *(("安装记录", FileVersion.read(path)) for path in records),
             ("命令链接", FileVersion.read(link)))

    def before_move(version):
        if version.path.parent.resolve(strict=True) != version.path.parent:
            raise OSError("安装目录已改变，已停止卸载")

    def recheck():
        cli_tools.confirm_tool(tool)
        running_apps.require_cli_stopped(tool)

    trash_confirmed_files(files, recheck, before_move)


def run_cli_command(tool: cli_tools.CliTool, *, uninstall=False):
    """仅在确认后运行已核对的原生更新器或指定前缀的 npm 卸载命令。"""
    command = tool.uninstall_command if uninstall else tool.update_command
    if not command:
        raise ValueError("没有可确认的操作命令")
    cli_tools.confirm_tool(tool)
    if uninstall:
        running_apps.require_cli_stopped(tool)
    package = tool.npm
    result = subprocess.run(command, cwd=package.prefix if package else Path.home(),
                            env=package.environment() if package else None,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            errors="replace", start_new_session=True, timeout=900)
    if uninstall and result.returncode == 0 and os.path.lexists(package.directory):
        raise OSError("npm 仍保留着原安装目录，请刷新后检查卸载结果")
    return result


def preview_apt_removal(package: str) -> list[str]:
    """仅读取 APT 的模拟结果，列出系统准备一并移除的包。"""
    action = _apt_removal_action(package)
    result = subprocess.run(
        ["/usr/bin/apt-get", "-s", action, "--", package],
        env={**os.environ, "LC_ALL": "C"}, text=True, errors="replace",
        capture_output=True, timeout=20, check=False,
    )
    lines = result.stdout.splitlines()
    requests = [line.split() for line in lines if line.startswith(("Remv ", "Purg "))]
    removed = [parts[1] for parts in requests if len(parts) >= 2]
    target = {package, package.partition(":")[0]}
    if (result.returncode or len(removed) != len(requests) or not target.intersection(removed)
            or "essential packages will be removed" in result.stdout
            or any(line.startswith("Inst ") for line in lines)
            or (action == "purge" and len(removed) != 1)
            or any(parts[0] != ("Purg" if action == "purge" else "Remv") for parts in requests)):
        raise OSError("无法确认卸载影响，已停止操作。请在系统软件管理器中检查该软件包")
    return removed


def apt_removal_state(package: str) -> str:
    """只接受明确的未安装或仅余配置状态。dpkg 查询失败不能视为未安装。"""
    try:
        result = subprocess.run(
            ["/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status} ${db:Status-Eflag}\\n", "--", package],
            env={**os.environ, "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
            text=True, errors="replace", capture_output=True, timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(f"无法读取 {package} 的安装状态") from exc
    if (result.returncode == 1 and not result.stdout.strip()
            and result.stderr.strip() == f"dpkg-query: no packages found matching {package}"):
        return "not-installed"
    if not result.returncode and not result.stderr.strip():
        states = set(result.stdout.splitlines())
        if states and states <= {"config-files ok", "not-installed ok"}:
            return "config-files" if "config-files ok" in states else "not-installed"
        if "installed ok" in states:
            raise OSError(f"软件包 {package} 仍在系统中")
    raise OSError(f"无法确认 {package} 的安装状态")


def verify_package_removal(entry: AppEntry) -> str:
    """在对应软件源及安装范围内重新查询。返回需要告知用户的剩余配置。"""
    if entry.source == "apt":
        if apt_removal_state(entry.package) == "config-files":
            if _apt_removal_action(entry.package) == "purge":
                raise OSError("Steam 启动器已移除，但仍有系统配置，请核对 Steam 软件源")
            return "仍保留系统配置"
    elif store_updates.store_app_installed(entry.source, entry.package, entry.flatpak_scope):
        raise OSError(f"软件包 {entry.package} 仍在系统中")
    return ""


def settings_path(filename: str) -> Path:
    return Path(GLib.get_user_config_dir()) / "ubuntu-app-manager" / filename


def load_favorites() -> set[str]:
    try:
        data = json.loads(settings_path("favorites.json").read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {item for item in data if isinstance(item, str)}
    except (OSError, ValueError):
        pass
    return set()


def _save_config(filename: str, data) -> None:
    path = settings_path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False)
            file.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def save_favorites(favorites: set[str]) -> None:
    _save_config("favorites.json", sorted(favorites))


def load_categories() -> dict[str, str]:
    try:
        data = json.loads(settings_path("categories.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value in ("personal", "system")}
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def save_categories(choices: dict[str, str]) -> None:
    _save_config("categories.json", choices)


def load_view() -> tuple[bool, int]:
    try:
        data = json.loads(settings_path("view.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            order = data.get("sort")
            return data.get("grid") is True, order if type(order) is int and 0 <= order <= 2 else 0
    except (OSError, ValueError):
        pass
    return False, 0


def save_view(grid: bool, sort_index: int) -> None:
    _save_config("view.json", {"grid": grid, "sort": sort_index})
