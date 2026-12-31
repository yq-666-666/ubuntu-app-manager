"""只在卸载时核对当前用户的进程，不执行启动器、不结束进程。"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import store_updates
from catalog import AppEntry, _command, _exec_argv
from cli_tools import CliTool, apt_record_paths


_PROC = Path("/proc")
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?")
_INTERPRETER = re.compile(r"python(?:[23](?:\.\d+)?)?|node(?:js)?|perl|ruby|(?:ba|da|z)?sh|java|dotnet|electron")


class AppRunning(OSError):
    def __init__(self, name: str, pid: str = ""):
        if pid == str(os.getpid()):
            super().__init__("应用管家正在运行，请先退出管家，再通过系统软件管理器卸载")
            return
        detail = f"（进程 {pid}）" if pid else ""
        super().__init__(f"“{name}”仍在运行{detail}。请保存工作并完全退出应用，包括托盘中的后台进程，再重试。")


def _processes():
    """进程可能在读取期间退出。不能读取整个进程表时停止卸载。"""
    try:
        for proc in _PROC.iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                if proc.stat().st_uid != os.getuid():
                    continue
                try:
                    path = os.readlink(proc / "exe").removesuffix(" (deleted)")
                except PermissionError:
                    # 有些沙盒不公开 exe，但仍有可核对的应用标签。
                    path = ""
            except (ProcessLookupError, FileNotFoundError, PermissionError):
                continue
            yield proc, path
    except OSError as exc:
        raise OSError("无法读取运行中的应用，已停止卸载") from exc


def _script(args: list[str], interpreter: str) -> str:
    """只取解释器的脚本位置，避免把普通参数、打开的文档或内联代码当成程序。"""
    tokens = iter(args)
    for arg in tokens:
        if interpreter == "java":
            if arg == "-jar":
                return next(tokens, "")
            if not arg.startswith("-"):
                return ""
            continue
        if arg == "--":
            return next(tokens, "")
        if not arg.startswith("-"):
            return arg
        if interpreter.startswith("python"):
            if arg in {"-X", "-W"}:
                next(tokens, None)
                continue
            if arg.startswith(("-X", "-W")) or re.fullmatch(r"-[BbEisSIuOxv]+", arg):
                continue
        if interpreter in {"node", "nodejs"}:
            if arg in {"--no-warnings", "--enable-source-maps", "--no-deprecation", "--experimental-modules"}:
                continue
            if arg in {"-r", "--require", "--import", "--loader"}:
                next(tokens, None)
                continue
            if arg.startswith(("--require=", "--import=", "--loader=", "--max-old-space-size=")):
                continue
        if interpreter.endswith("sh") and re.fullmatch(r"-[euxv]+", arg):
            continue
        return ""
    return ""


def _programs(proc: Path, exe: str, *, image=False):
    if exe:
        yield exe
    name = os.path.basename(exe)
    mounted = image and "/.mount_" in exe
    if exe and not mounted and not _INTERPRETER.fullmatch(name):
        return
    # 仅对解释器或挂载中的镜像解析启动参数，不收集环境变量或记录命令行。
    try:
        with (proc / "cmdline").open("rb") as stream:
            raw = stream.read(8192).split(b"\0")[:-1]
        if not raw:
            return
        first = os.fsdecode(raw[0])
        if not exe or mounted:
            if os.path.isabs(first):
                yield os.path.realpath(first)
            if not exe:
                name = os.path.basename(first)
        if _INTERPRETER.fullmatch(name):
            script = _script([os.fsdecode(a) for a in raw[1:]], name)
            if script:
                path = Path(script)
                if not path.is_absolute():
                    path = (proc / "cwd").readlink() / path
                yield os.path.realpath(path)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return


def require_files_stopped(name: str, *files: Path, directory: Path | None = None, image=False):
    paths = {str(path) for path in files} | {os.path.realpath(path) for path in files}
    prefix = os.path.realpath(directory) + "/" if directory else None
    for proc, exe in _processes():
        for program in _programs(proc, exe, image=image):
            if program in paths or (prefix and program.startswith(prefix)):
                raise AppRunning(name, proc.name)


def require_cli_stopped(tool: CliTool):
    require_files_stopped(tool.name, tool.path, tool.entrypoint,
                          directory=tool.npm.directory if tool.npm else None)


def _launcher(entry: AppEntry) -> str | None:
    argv = _command(_exec_argv(entry.exec_line))
    if not argv:
        return None
    command = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
    if not command:
        return None
    path = os.path.realpath(command)
    name = os.path.basename(path)
    if _INTERPRETER.fullmatch(name):
        script = _script(argv[1:], name)
        return os.path.realpath(script) if os.path.isabs(script) else None
    return path


def _require_apt_stopped(entry: AppEntry, packages):
    # 主启动器可能只是脚本。把真正运行的程序和本轮所有待移除包的文件清单比对。
    running = {}
    for proc, exe in _processes():
        for program in _programs(proc, exe):
            running[program] = proc.name
    launcher = _launcher(entry)
    if launcher in running:
        raise AppRunning(entry.name, running[launcher])
    info = apt_record_paths()[0].parent / "info"
    for package in packages:
        if not _PACKAGE.fullmatch(package):
            raise OSError("无法核对待卸载的软件包，已停止卸载")
        base = package.partition(":")[0]
        lists = [info / f"{package}.list"]
        if not lists[0].exists():
            lists = [info / f"{base}.list"] if ":" in package else info.glob(f"{base}:*.list")
        for listing in lists:
            try:
                with listing.open(errors="surrogateescape") as stream:
                    for line in stream:
                        path = line.rstrip("\n")
                        if path in running:
                            label = entry.name if base == entry.package.partition(":")[0] else package
                            raise AppRunning(label, running[path])
            except FileNotFoundError:
                continue


def require_packages_stopped(entry: AppEntry, packages):
    if entry.source == "apt":
        _require_apt_stopped(entry, packages)
    elif entry.source == "snap":
        roots = (f"/snap/{entry.package}/", f"/var/lib/snapd/snap/{entry.package}/")
        label = f"snap.{entry.package}.".encode()
        for proc, exe in _processes():
            if exe.startswith(roots):
                raise AppRunning(entry.name, proc.name)
            try:
                if (proc / "attr/current").read_bytes().startswith(label):
                    raise AppRunning(entry.name, proc.name)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    elif entry.source == "flatpak" and store_updates.flatpak_running(entry.package):
        raise AppRunning(f"{entry.name}（同一 Flatpak 应用 ID，未区分用户版与系统版）")
