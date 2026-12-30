"""扫描用户级命令入口。发现时只读本地文件，不执行被扫描的程序。"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import stat
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

import cli_npm
from cli_files import COMMAND, metadata, revision
from cli_npm import NpmPackage
from update_model import UpdateTarget


@dataclass(frozen=True)
class CliTool:
    name: str
    command: str
    path: Path
    entrypoint: Path
    aliases: tuple[str, ...]
    version: str = ""
    manager: str = "用户目录"
    package: str | None = None
    npm: NpmPackage | None = None
    update_command: tuple[str, ...] = ()
    note: str = "未确认安装来源。可复制命令或打开所在目录，请使用原安装方式更新或卸载。"
    revision: str = ""
    removal_files: tuple[Path, ...] = ()

    @property
    def uninstall_command(self):
        return self.npm.uninstall() if self.npm else ()

    @property
    def target(self) -> UpdateTarget | None:
        return self.npm.target if self.npm and self.npm.runner else None


_BACKUPS = (".bak", ".old", ".orig", ".save", ".disabled", ".tmp", ".swp")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:-[a-zA-Z0-9.-]+)?")
_NAMES = {"agy": "AGY CLI", "trae-cli": "TRAE CLI", "qoderclicn": "Qoder CLI",
          "t3": "T3 Code CLI", "codex": "Codex CLI", "copilot": "Copilot CLI"}


def _small_text(path: Path) -> str:
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size <= 4096:
            return path.read_text(errors="replace").strip()
    except OSError:
        pass
    return ""


def _release_version(path: Path) -> str:
    if path.parent.parent.name == "releases":
        match = re.match(r"v?(\d+\.\d+(?:\.\d+){0,2})(?:-|$)", path.parent.name)
        if match:
            return match[1]
    return ""


def _directories(home, path_value):
    # 只把专用的用户命令目录作为入口。避免列出 /usr/bin、Conda 环境、项目依赖等。
    candidates = [home / name for name in (".local/bin", "bin", ".cargo/bin", "go/bin", ".bun/bin")]
    search = os.environ.get("PATH", "") if path_value is None else path_value
    for part in search.split(os.pathsep):
        directory = Path(part)
        if (directory.is_relative_to(home) and directory.name in ("bin", "entry")
                and not (directory.parent / "pyvenv.cfg").exists()
                and not (directory.parent / "conda-meta").is_dir()):
            candidates.append(directory)
    candidates.extend(prefix / "bin" for prefix in cli_npm.prefixes(home, path_value))
    for directory in dict.fromkeys(candidates):
        try:
            if (directory.is_dir() and directory.resolve(strict=True).is_relative_to(home)
                    and directory.stat().st_uid == os.getuid() and str(directory).isprintable()):
                yield directory
        except (OSError, RuntimeError):
            continue


def _commands(home, path_value):
    found = defaultdict(list)
    for directory in _directories(home, path_value):
        try:
            files = sorted(directory.iterdir())
        except OSError:
            continue
        for child in files:
            if not COMMAND.fullmatch(child.name) or child.name.casefold().endswith(_BACKUPS):
                continue
            try:
                real = child.resolve(strict=True)
                if (real.is_file() and os.access(real, os.X_OK) and str(real).isprintable()
                        and not real.name.casefold().endswith(_BACKUPS)):
                    found[real].append(child)
            except (OSError, RuntimeError):
                continue
    return found


def _native(home: Path, tool: CliTool, entries: list[Path]) -> CliTool:
    """只为已核实的安装布局提供自更新。不能从同名的命令推断安装器。"""
    path, link = tool.path, tool.entrypoint
    if link != home / ".local/bin" / tool.command or link.parent.resolve() != link.parent:
        return tool
    if tool.command == "t3" and path == home / ".t3/bin/t3":
        return replace(tool, manager="T3 Code 桌面版", note="这是桌面版附带的入口，请在 T3 Code 桌面版中管理。")
    args = ("update",)
    removable = False
    if tool.command == "agy" and path == home / ".gemini/bin/agy":
        receipt = path.with_name("agy.version.json")
        record = metadata(receipt, 32768)
        info = path.stat()
        timestamp = record.get("mtimeMs")
        if (record.get("schemaVersion") != 1 or record.get("ino") != info.st_ino
                or record.get("size") != info.st_size or not isinstance(timestamp, (float, int))
                or not abs(timestamp - info.st_mtime_ns / 1e6) < 1):
            return tool
        version, manager = record.get("version"), "AGY 安装器"
        records = (receipt,)
        removable = True
    elif tool.command == "qoderclicn" and path.parent == home / ".qoder-cn/bin/qoderclicn":
        records = (path.parent / "version.txt", path.parent / ".qoderclicn-install-resource")
        version = _small_text(records[0])
        if path.name != "qoderclicn-" + version or _small_text(records[1]) != "curl-bash":
            return tool
        manager, removable = "Qoder CLI 安装器", True
    elif tool.command == "trae-cli" and path.name == "traex":
        base = home / ".local/share/traecli"
        records = (base / "current_version", path.parent / "trae-installation.json")
        version = _small_text(records[0])
        if (path.parent.parent != base / "releases" or version != _release_version(path)
                or (base / "current/traex").resolve(strict=True) != path
                or metadata(records[1]).get("channel") != "public"):
            return tool
        manager = "TRAE CLI 安装器"
    elif tool.command in ("uv", "uvx") and path == link:
        records = (home / ".config/uv/uv-receipt.json",)
        receipt = metadata(records[0])
        source, binaries = receipt.get("source"), receipt.get("binaries")
        if (receipt.get("install_prefix") != str(path.parent) or not isinstance(binaries, list)
                or tool.command not in binaries or not isinstance(source, dict)
                or source.get("name") != "uv" or source.get("owner") != "astral-sh"):
            return tool
        version, manager = receipt.get("version"), "uv 安装器"
        args = ("self", "update") if tool.command == "uv" else ()
    else:
        return tool
    if not isinstance(version, str) or not _VERSION.fullmatch(version) or len(version) > 80:
        return tool
    if link.lstat().st_uid != os.getuid() or link.resolve(strict=True) != path:
        return tool
    for file in (path, *records):
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & stat.S_IWOTH or file.resolve(strict=True) != file):
            return tool
    with path.open("rb") as stream:
        if stream.read(4) != b"\x7fELF":
            return tool
    files = (link, path, *records)
    removal = files if removable and len(entries) == 1 and link.is_symlink() else ()
    note = ("可在更多操作中运行自带更新器。" if args else "随 uv 一起更新。")
    note += ("卸载时仅将此版本的程序、命令链接和安装记录移到回收站。" if removal
             else "如需卸载，请使用原安装方式。")
    return replace(tool, version=version, manager=manager, note=note, revision=revision(files),
                   update_command=(str(path), *args) if args else (), removal_files=removal)


def _python_scripts(home):
    """只在用户级 pip 安装记录和当前命令脚本的摘要相同时标明来源。"""
    matches = defaultdict(set)
    for record in home.glob(".local/lib/python*/site-packages/*.dist-info/RECORD"):
        folder = record.parent
        name, _, version = folder.name.removesuffix(".dist-info").rpartition("-")
        if (not name or not version or not folder.name.isprintable()
                or _small_text(folder / "INSTALLER") != "pip"):
            continue
        try:
            info = record.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4 * 1024 * 1024:
                continue
            with record.open(errors="replace") as rows:
                for row in rows:
                    if not row.startswith("../../../bin/"):
                        continue
                    fields = row.strip().split(",")
                    if len(fields) != 3 or not fields[1].startswith("sha256="):
                        continue
                    command = fields[0].removeprefix("../../../bin/")
                    if not COMMAND.fullmatch(command):
                        continue
                    script = home / ".local/bin" / command
                    try:
                        size = script.lstat()
                        if (not stat.S_ISREG(size.st_mode) or size.st_size > 65536
                                or fields[2] != str(size.st_size)):
                            continue
                        digest = hashlib.sha256(script.read_bytes()).digest()
                    except OSError:
                        continue
                    if fields[1] == "sha256=" + base64.urlsafe_b64encode(digest).decode().rstrip("="):
                        matches[script].add((name, version))
        except OSError:
            continue
    return {path: next(iter(records)) for path, records in matches.items() if len(records) == 1}


def _tool(home, path, entries, npm, python):
    names = tuple(sorted({entry.name for entry in entries}))
    package = next((npm[e] for e in entries if e in npm), None)
    preferred = package.name.split("/")[-1] if package else None
    canonical = next((n for n in (preferred, *_NAMES) if n in names), names[0])
    link = next(e for e in entries if e.name == canonical)
    display = _NAMES.get(canonical, canonical)
    if package:
        display = {("@openai/codex", "codex"): "Codex CLI",
                   ("@tencent-ai/codebuddy-code", "codebuddy-code"): "CodeBuddy CLI"}.get(
                       (package.name, canonical), canonical)
        note = ("可在“应用更新”中检查新版。卸载这个包会同时移除它提供的所有命令。" if package.runner
                else "这是 Node 运行环境组件，或部分命令归属无法核实。请通过原安装工具管理。")
        return CliTool(display, canonical, path, link, names, package.version, "npm 全局包",
                       package.name, package, note=note)
    tool = CliTool(display, canonical, path, link, names, _release_version(path))
    if path in python:
        name, version = python[path]
        return replace(tool, manager="pip 用户包", package=name, version=version,
                       note="此命令来自用户级 Python 包，其他程序也可能依赖它。请用原 Python 环境管理。")
    try:
        return _native(home, tool, entries)
    except (OSError, RuntimeError, OverflowError):
        return tool


def discover(home: Path | None = None, path_value: str | None = None) -> list[CliTool]:
    home = Path(home or Path.home())
    npm = {pkg.prefix / "bin" / name: pkg
           for pkg in cli_npm.packages(home, path_value).values() for name in pkg.commands}
    python = _python_scripts(home)
    tools = [_tool(home, real, entries, npm, python) for real, entries in _commands(home, path_value).items()]
    return sorted(tools, key=lambda tool: (tool.name.casefold(), tool.command, str(tool.path)))


def confirm_tool(expected: CliTool) -> None:
    if expected not in discover():
        raise OSError("命令、版本或安装来源已变化，请刷新列表后重新确认")
