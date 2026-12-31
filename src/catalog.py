"""发现本机应用并建立可搜索的目录。扫描不启动应用，也不执行启动器的内容。"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import stat
import subprocess
import unicodedata
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from gi.repository import GLib
from apt_updates import desktop_defaults
from cli_tools import CliTool, discover as discover_cli_tools


HOME = Path.home()
USER_APPLICATIONS = Path(GLib.get_user_data_dir()) / "applications"
_DEB_MENU = Path("/usr/share/applications")
_FLATPAK_USER = USER_APPLICATIONS.parent / "flatpak/exports/share/applications"
_FLATPAK_SYSTEM = Path("/var/lib/flatpak/exports/share/applications")
_SNAP_DIR = Path("/var/lib/snapd/desktop/applications")
_INSTALLER = Path("/var/log/installer")
_SEED = Path("/var/lib/snapd/seed")
APPLICATION_DIRS = list(dict.fromkeys([
    USER_APPLICATIONS,
    _FLATPAK_USER,
    *(Path(directory) / "applications" for directory in GLib.get_system_data_dirs()),
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
    _FLATPAK_SYSTEM,
    _SNAP_DIR,
]))

_SOURCES = {
    "apt": "APT / DEB",
    "snap": "Snap",
    "flatpak": "Flatpak",
    "appimage": "AppImage",
    "web": "网页应用",
    "other": "其他来源",
    "cli": "命令行工具",
}

_CATEGORY_WORDS = {
    "system": ("系统自带", "预装"),
    "personal": ("自己安装", "后装"),
    "cli": ("命令行工具",),
}

# 补充 .desktop 通常没有提供的常用叫法，其余名称和关键词来自各应用自身。
_ALIASES = {
    "google-chrome": "谷歌浏览器 谷歌 Chrome",
    "microsoft-edge": "微软浏览器 微软 Edge",
    "bytedance-feishu": "飞书 feishu Lark 办公 聊天",
    "wechat": "微信 wechat weixin wx 聊天",
    "qq": "腾讯QQ 聊天",
    "wemeetapp": "腾讯会议 Tencent Meeting",
    "com.microsoft.VSCode": "VS Code VSCode 代码编辑器",
    "org.gnome.Nautilus": "文件管理器 资源管理器 Files",
    "org.gnome.Terminal": "终端 命令行 控制台 Terminal",
    "gnome-system-monitor": "任务管理器 系统监视器",
    "gnome-control-center": "控制面板 系统设置",
    "org.gnome.gedit": "记事本 文本编辑器",
    "ubuntu-app-manager": "应用管家 软件管家 应用管理器",
}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _compact(text: str) -> str:
    return re.sub(r"[ \t._-]+", "", text)


@dataclass(frozen=True)
class WebApp:
    browser: str
    app_id: str
    profile: str

    @property
    def browser_name(self) -> str:
        return {"chrome": "Chrome", "msedge": "Edge", "chromium": "Chromium"}[self.browser]

    @property
    def profile_label(self) -> str:
        return "默认配置" if self.profile == "Default" else self.profile


@dataclass
class AppEntry:
    name: str
    desktop_id: str
    desktop_path: Path | None
    exec_line: str
    icon: str
    source: str
    package: str | None = None
    appimage_path: Path | None = None
    comment: str = ""
    aliases: tuple[str, ...] = ()
    flatpak_scope: str | None = None
    web_app: WebApp | None = None
    # 个人入口的主程序经 dpkg 双重核对，只用于检查更新，不改变卸载归属。
    update_package: str | None = None
    cli: CliTool | None = None
    # 只用于浏览和搜索。安装记录变化不会改变包归属、更新或卸载权限。
    preinstalled: bool | None = field(default=None, compare=False)
    desktop_default: bool = field(default=False, compare=False)
    category_override: str | None = field(default=None, compare=False)

    @property
    def automatic_category(self) -> str:
        if self.source == "cli":
            return "cli"
        return "system" if self.preinstalled or self.desktop_default else "personal"

    @property
    def category(self) -> str:
        return self.category_override or self.automatic_category

    @property
    def source_label(self) -> str:
        return _SOURCES.get(self.source, self.source)

    def matches(self, query: str) -> bool:
        words = _normalize(query).split()
        if not words:
            return True
        stem = self.desktop_id.removesuffix(".desktop")
        category = _CATEGORY_WORDS[self.category]
        fields = _normalize("\n".join((
            self.name, self.desktop_id, self.comment, self.package or self.update_package or "",
            self.source, self.source_label, _ALIASES.get(stem, ""), *self.aliases,
        )))
        compact = _compact(fields)
        return all(word in category or word in fields or (_compact(word) or word) in compact for word in words)


def _desktop_value(key_file: GLib.KeyFile, key: str, fallback: str = "") -> str:
    try:
        return key_file.get_locale_string("Desktop Entry", key, None)
    except GLib.Error:
        return fallback


def _plain(key_file: GLib.KeyFile, key: str) -> str:
    try:
        return key_file.get_string("Desktop Entry", key)
    except GLib.Error:
        return ""


def _exec_argv(exec_line: str) -> list[str]:
    """保留转义的百分号，移除仅在打开文件或网址时才需要的参数。"""
    cleaned = re.sub(r"%[%fFuUdDnNickvmh]", lambda m: "%" if m[0] == "%%" else "", exec_line)
    try:
        return GLib.shell_parse_argv(cleaned)[1]
    except GLib.Error:
        return []


def _desktop_file(path: Path) -> GLib.KeyFile | None:
    key_file = GLib.KeyFile()
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size >= 4 * 1024 * 1024:
            return None
        key_file.load_from_file(str(path), GLib.KeyFileFlags.KEEP_TRANSLATIONS)
        return key_file
    except (GLib.Error, OSError, UnicodeError):
        return None


def _system_original(path: Path) -> tuple[Path, Path, GLib.KeyFile] | None:
    """包查询的两个路径均取自系统，不使用个人启动器指定的路径。"""
    original = _DEB_MENU / path.name
    if path.parent != USER_APPLICATIONS or not _owned_file(path) or original.is_symlink():
        return None
    system = _desktop_file(original)
    if system is None:
        return None
    argv = _exec_argv(_plain(system, "Exec"))
    if not argv:
        return None
    program = Path(argv[0])
    if not program.is_absolute():
        if not re.fullmatch(r"[\w.+-]+", argv[0]) or shutil.which(argv[0]) != "/usr/bin/" + argv[0]:
            return None
        program = Path("/usr/bin") / program
    if ".." in program.parts or not program.is_file() or not os.access(program, os.X_OK):
        return None
    return original, program, system


def _custom_update_package(path, user, owners):
    """允许自定义图标和附加操作，保留完全相同的主启动命令和应用身份。"""
    if _DEB_MENU / path.name not in owners or not (source := _system_original(path)):
        return None
    original, program, system = source
    keys = ("Type", "Name", "Exec", "TryExec", "StartupWMClass", "DBusActivatable",
            "Path", "Terminal", "Hidden", "NoDisplay")
    if (owners.get(program) != owners[original] or _desktop_value(user, "Name") != _desktop_value(system, "Name")
            or any(_plain(user, key) != _plain(system, key) for key in keys)):
        return None
    return owners[original]


def _proxy_package(path: Path, user: GLib.KeyFile, owners: dict[Path, str]) -> str | None:
    """用当前应用的同一份内容判断，避免查询软件包期间个人入口被替换。"""
    if _DEB_MENU / path.name not in owners or not (source := _system_original(path)):
        return None
    original, program, system = source
    if owners.get(program) != owners[original] or _plain(user, "TryExec") != str(program):
        return None
    command = _plain(system, "Exec")
    if not re.fullmatch(r"(/[\w./+-]+)( %[uUfF])?", command):
        return None
    args = _plain(user, "Exec").split()
    if args[:1] != ["/usr/bin/env"]:
        return None
    i = 1
    while i < len(args) and re.fullmatch(r"(?:HTTP|HTTPS|ALL|NO)_PROXY=[\w.:/,+-]+", args[i]):
        i += 1
    if i == 1 or args[i:i + 1] != [str(program)]:
        return None
    rest = args[i + 1:]
    if rest and re.fullmatch(r"--proxy-server=[\w.:/+-]+", rest[0]):
        rest = rest[1:]
    if rest != command.split()[1:]:
        return None
    user.remove_key("Desktop Entry", "TryExec")
    system.set_string("Desktop Entry", "Exec", _plain(user, "Exec"))
    if user.to_data()[0] != system.to_data()[0]:
        return None
    return owners[original]


def _package_owners(paths: Iterable[Path]) -> dict[Path, str]:
    # 同名不足以推断卸载对象。代理副本需要系统启动器和程序同时属于同一个包。
    candidates = set()
    for path in paths:
        if path.is_relative_to("/usr/share") or path.is_relative_to("/usr/local/share"):
            candidates.add(path)
        elif path.parent == USER_APPLICATIONS and (_DEB_MENU / path.name).is_file():
            user = _desktop_file(path)
            if user and (source := _system_original(path)):
                original, program, system = source
                if _plain(user, "TryExec") or _plain(user, "Exec") == _plain(system, "Exec"):
                    candidates.update((original, program))
    if not candidates or not shutil.which("dpkg-query"):
        return {}
    try:
        result = subprocess.run(
            ["dpkg-query", "-S", "--", *map(str, sorted(candidates))],
            text=True, errors="replace", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=6, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    owners = {}
    for line in result.stdout.splitlines():
        package, separator, filename = line.partition(": ")
        path = Path(filename)
        # 排除多重所有者、转移记录及带指令选项的无效包名。
        if separator and path in candidates and re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?", package):
            owners[path] = package
    return owners


def _command(argv: list[str]) -> list[str]:
    if argv[:2] == ["/usr/bin/setsid", "--"]:
        return argv[2:]
    if argv and argv[0] in ("env", "/usr/bin/env"):
        argv = argv[1:]
        while argv and re.match(r"^[A-Za-z_]\w*=", argv[0]):
            argv = argv[1:]
    return argv


def _snap_package(key_file: GLib.KeyFile, path: Path, command: list[str]) -> str | None:
    """Snap 的程序名（例如 name.tool）和要卸载的实例名不同。"""
    if command and command[0].startswith("/snap/bin/"):
        launcher = command[0].removeprefix("/snap/bin/")
    elif len(command) >= 3 and command[:2] in (["snap", "run"], ["/usr/bin/snap", "run"]):
        launcher = command[2]
    else:
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:_[a-z0-9]+)?(?:\.[A-Za-z0-9_-]+)?", launcher):
        return None
    instance = launcher.partition(".")[0]
    declared = _plain(key_file, "X-SnapInstanceName")
    if not path.stem.startswith(instance + "_") or declared not in ("", instance):
        return None
    return instance


def _flatpak_package(key_file: GLib.KeyFile, path: Path, command: list[str]) -> str | None:
    # 匹配真实导出的桌面文件名，避免把 --branch、--arch 等参数当作应用 ID。
    app_id = path.stem
    if (command[:2] not in (["flatpak", "run"], ["/usr/bin/flatpak", "run"])
            or _plain(key_file, "X-Flatpak") not in ("", app_id)
            or not re.fullmatch(r"(?:[A-Za-z_]\w*\.){2,}[A-Za-z_][\w-]*", app_id, re.ASCII)):
        return None
    first_arg = next((arg for arg in command[2:] if not arg.startswith("-")), None)
    return app_id if first_arg == app_id else None


def download_dirs() -> tuple[Path, ...]:
    configured = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    paths = []
    if configured and Path(configured).is_absolute() and Path(configured) != HOME:
        paths.append(Path(configured))
    paths.extend((HOME / "Downloads", HOME / "下载"))
    return tuple(dict.fromkeys(paths))


def appimage_dirs() -> tuple[Path, ...]:
    return tuple(dict.fromkeys((HOME / "Applications", *download_dirs())))


def _owned_file(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
    except OSError:
        return False


def _web_app(path: Path, key_file: GLib.KeyFile, argv: list[str]) -> WebApp | None:
    """按浏览器、配置目录和应用 ID 识别，不依赖显示名或启动脚本是否存在。"""
    match = re.fullmatch(r"(chrome|msedge|chromium)-([a-p]{32})-(Default|Profile[ _][0-9]+)\.desktop", path.name)
    if not match or not argv or path.parent != USER_APPLICATIONS or not _owned_file(path):
        return None
    browser, app_id, profile = match.groups()
    profile = profile.replace("_", " ")
    executable = Path(argv[0]).name
    if executable in ("chromium", "chromium-browser") and browser == "chrome":
        browser = "chromium"
    if ((executable in ("google-chrome", "google-chrome-stable") and browser != "chrome")
            or (executable in ("microsoft-edge", "microsoft-edge-stable", "msedge") and browser != "msedge")
            or (executable in ("chromium", "chromium-browser") and browser != "chromium")):
        return None
    ids = [part.partition("=")[2] for part in argv if part.startswith("--app-id=")]
    profiles = [part.partition("=")[2] for part in argv if part.startswith("--profile-directory=")]
    window_class = _plain(key_file, "StartupWMClass")
    # 自定义命令（如 dsh-web-app）可能没有 --app-id，但保留了浏览器的窗口类名。
    if not ids and not window_class:
        return None
    if ids and ids != [app_id]:
        return None
    if window_class and window_class not in {"crx_" + app_id, "crx__" + app_id}:
        return None
    if profiles and profiles != [profile]:
        return None
    if any(arg.split("=", 1)[0] == "--user-data-dir" or arg in ("--profile-directory", "--app-id")
           for arg in argv):
        return None
    return WebApp(browser, app_id, profile)


def is_managed_appimage(path: Path) -> bool:
    return (path.is_absolute() and path.parent in appimage_dirs()
            and path.suffix.casefold() == ".appimage"
            and str(path).isprintable()
            and _owned_file(path))


def appimage_target(entry: AppEntry) -> Path | None:
    """启动命令提供的文件线索，只用于去重、提示和对比用户选择。"""
    if entry.source != "appimage":
        return None
    command = _command(_exec_argv(entry.exec_line))
    return Path(command[0]) if command and os.path.isabs(command[0]) else None


def _load_desktop(path: Path, owners: dict[Path, str] | None = None) -> AppEntry | None:
    key_file = _desktop_file(path)
    if key_file is None or _plain(key_file, "Type") != "Application":
        return None
    if any(_plain(key_file, key).casefold() == "true" for key in ("NoDisplay", "Hidden")):
        return None
    # 软件包卸载后，个人菜单副本仍可能存在，遵守其 TryExec 约束。
    required = _plain(key_file, "TryExec")
    if path.parent == USER_APPLICATIONS and required.startswith("/") and not shutil.which(required):
        return None
    exec_line = _plain(key_file, "Exec")
    if not exec_line:
        return None

    argv = _exec_argv(exec_line)
    command = _command(argv)
    web_app = _web_app(path, key_file, command)
    appimage_path = None
    update_package = None
    scope = None
    if web_app:
        source, package = "web", None
    elif path.parent == _SNAP_DIR:
        source, package = "snap", _snap_package(key_file, path, command)
    elif path.parent in (_FLATPAK_USER, _FLATPAK_SYSTEM):
        scope = "user" if path.parent == _FLATPAK_USER else "system"
        source, package = "flatpak", _flatpak_package(key_file, path, command)
    elif command and command[0].casefold().endswith(".appimage"):
        source, package = "appimage", None
        marker = _plain(key_file, "X-UbuntuAppManager-AppImage")
        if (path.parent == USER_APPLICATIONS and _owned_file(path)
                and command == [marker] and exec_line == _appimage_exec(Path(marker))
                and is_managed_appimage(Path(marker))
                and path.name == _appimage_entry(Path(marker)).desktop_id):
            appimage_path = Path(marker)
    else:
        if owners is None:
            owners = _package_owners([path])
        package = owners.get(path)
        if path.parent == USER_APPLICATIONS and required:
            package = _proxy_package(path, key_file, owners)
        if path.parent == USER_APPLICATIONS and not package:
            update_package = _custom_update_package(path, key_file, owners)
        source = "apt" if package else "other"

    name = _desktop_value(key_file, "Name", path.stem)
    comment = _desktop_value(key_file, "Comment")
    aliases = [web_app.browser_name, web_app.profile, web_app.profile_label, "网页应用 Web PWA"] if web_app else []
    for key in ("Name", "GenericName", "Keywords", "Comment"):
        aliases.extend((_plain(key_file, key), _desktop_value(key_file, key), _plain(key_file, key + "[zh_CN]")))
    return AppEntry(
        name=name, desktop_id=path.name, desktop_path=path, exec_line=exec_line,
        icon=_desktop_value(key_file, "Icon", "application-x-executable"),
        source=source, package=package, appimage_path=appimage_path, comment=comment,
        aliases=tuple(dict.fromkeys(a for a in aliases if a not in ("", name, comment))),
        flatpak_scope=scope, web_app=web_app, update_package=update_package,
    )


def _appimage_exec(path: Path) -> str:
    text = str(path)
    if re.fullmatch(r"[\w./-]+", text):
        return text
    # Desktop Entry 的保留字符必须使用双引号。GIO 检查可执行文件时尚未将
    # %% 换回 %，这类路径改作 setsid 的单个参数，避免误判可执行文件不存在。
    prefix = "/usr/bin/setsid -- " if "%" in text else ""
    escaped = re.sub(r'["$\x60\\]', lambda m: "\\" + m[0], text.replace("%", "%%"))
    return f'{prefix}"{escaped}"'


def _appimage_entry(path: Path) -> AppEntry:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", path.stem).strip("-").lower()[:120] or "appimage"
    # 两个同名下载的 ID 各自稳定，移走其中一个不会改变另一个的桌面快捷方式。
    suffix = hashlib.blake2s(os.fsencode(path), digest_size=6).hexdigest()
    return AppEntry(
        name=path.stem,
        desktop_id=f"app-manager-{safe_name}-{suffix}.desktop",
        desktop_path=None,
        exec_line=_appimage_exec(path),
        icon="application-x-executable",
        source="appimage",
        appimage_path=path,
        comment="尚未集成到应用菜单的 AppImage",
    )


_INITIAL_DEBS_CACHE: tuple[tuple[str, int, int], frozenset[str]] | None = None


def _initial_debs() -> set[str] | frozenset[str] | None:
    """Ubuntu 安装器保存的 dpkg 初始状态。手动安装标记也常用于预装软件。"""
    global _INITIAL_DEBS_CACHE
    for name, opener in (("initial-status.gz", gzip.open), ("initial-status", open)):
        path = _INSTALLER / name
        try:
            info = path.stat()
        except OSError:
            continue
        stamp = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        if info.st_size >= 4096 and _INITIAL_DEBS_CACHE and _INITIAL_DEBS_CACHE[0] == stamp:
            return _INITIAL_DEBS_CACHE[1]
        try:
            with opener(path, "rb") as stream:
                data = stream.read(32 * 1024 * 1024 + 1)
        except (OSError, EOFError, zlib.error):
            continue
        if len(data) > 32 * 1024 * 1024:
            continue
        packages = set()
        for record in data.replace(b"\r\n", b"\n").split(b"\n\n"):
            package = re.search(rb"(?m)^Package: ([a-z0-9][a-z0-9+.-]*)$", record)
            if package and re.search(rb"(?m)^Status: (?:install|hold) ok installed$", record):
                packages.add(package[1].decode("ascii"))
        if packages:
            frozen = frozenset(packages)
            if info.st_size >= 4096:
                _INITIAL_DEBS_CACHE = (stamp, frozen)
            return frozen
    return None


def _initial_snaps() -> set[str] | None:
    """只读取 Snap 预装清单中的名称。缺少清单时可从种子包文件名核对。"""
    try:
        with (_SEED / "seed.yaml").open(errors="replace") as stream:
            names = set(re.findall(r'(?m)^[ \t]*(?:-[ \t]*)?name:[ \t]*["\']?([a-z0-9-]+)["\']?[ \t]*$',
                                   stream.read(1024 * 1024)))
        if names:
            return names
    except OSError:
        pass
    try:
        return {p.name.split("_", 1)[0] for p in (_SEED / "snaps").glob("*_*.snap")} or None
    except OSError:
        return None


def _classify(apps: list[AppEntry]) -> set[str] | frozenset[str] | None:
    """标记图形应用的初装归属，返回同一份初装清单供命令行工具筛选。"""
    debs = _initial_debs()
    snaps = _initial_snaps()
    defaults = set()
    if debs is None:
        defaults = desktop_defaults({package.partition(":")[0] for app in apps
                                     if (app.source == "apt" or app.update_package)
                                     and (package := app.package or app.update_package)})
    for app in apps:
        app.preinstalled = None
        app.desktop_default = False
        if app.source == "snap":
            if snaps is not None and app.package:
                app.preinstalled = app.package in snaps
        elif app.source == "apt" or app.update_package:
            package = app.package or app.update_package
            if package:
                name = package.partition(":")[0]
                if debs is None:
                    app.desktop_default = name in defaults
                else:
                    app.preinstalled = name in debs
        elif (app.source in ("web", "appimage") or app.flatpak_scope == "user"
              or (app.desktop_path and app.desktop_path.parent == USER_APPLICATIONS)):
            app.preinstalled = False
    return debs


def discover_apps() -> list[AppEntry]:
    """按用户菜单优先级扫描，每次只批量查询一次系统包。"""
    paths: dict[str, Path] = {}
    for directory in APPLICATION_DIRS:
        try:
            for path in directory.glob("*.desktop"):
                # 用户的 Hidden / NoDisplay 覆盖项同样应屏蔽下层入口。
                paths.setdefault(path.name, path)
        except OSError:
            continue
    owners = _package_owners(paths.values())
    apps = [entry for path in paths.values() if (entry := _load_desktop(path, owners))]

    seen_appimages = {os.path.realpath(target) for entry in apps if (target := appimage_target(entry))}
    for directory in appimage_dirs():
        try:
            files = sorted(path for path in directory.iterdir() if path.suffix.casefold() == ".appimage")
        except OSError:
            continue
        for path in files:
            if not is_managed_appimage(path):
                continue
            resolved = os.path.realpath(path)
            if resolved in seen_appimages:
                continue
            entry = _appimage_entry(path)
            if entry.desktop_id not in paths:
                apps.append(entry)
                seen_appimages.add(resolved)

    initial_debs = _classify(apps)
    # 已有独立桌面入口的启动脚本不再重复展示。保留有其他命令别名或安装记录的工具。
    launchers = {Path(argv[0]) for app in apps if (argv := _command(_exec_argv(app.exec_line)))}
    for tool in discover_cli_tools(HOME, initial_debs=initial_debs or ()):
        if (tool.entrypoint in launchers and len(tool.aliases) == 1
                and not tool.package and not tool.update_command):
            continue
        apps.append(_cli_entry(tool))

    return sorted(apps, key=lambda entry: (entry.name.casefold(), entry.desktop_id))


def _cli_entry(tool: CliTool) -> AppEntry:
    command_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", tool.command).strip("-") or "tool"
    # 自更新可能改变实际程序所在的版本目录。收藏跟随命令入口。
    suffix = hashlib.blake2s(os.fsencode(tool.entrypoint), digest_size=6).hexdigest()
    comment = f"{tool.command} · {tool.manager}"
    if tool.version:
        comment += f" · {tool.version}"
    return AppEntry(
        name=tool.name,
        desktop_id=f"cli-{command_id}-{suffix}",
        desktop_path=None,
        exec_line=tool.command,
        icon="utilities-terminal-symbolic",
        source="cli",
        package=tool.package,
        comment=comment,
        aliases=(*tool.aliases, str(tool.entrypoint), str(tool.path),
                 "支持更新 可更新" if tool.target or tool.update_command else "仅查看",
                 "可卸载" if tool.uninstall_command or tool.removal_files else ""),
        cli=tool,
    )
