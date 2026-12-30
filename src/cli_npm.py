"""将用户级 npm 命令与安装它的全局目录、软件包和 Node 运行时绑定。"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from cli_files import COMMAND, metadata, revision
from update_model import Update, UpdateTarget


_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
                      r"(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?(?:\+[A-Za-z0-9.-]+)?")
# 这些入口通常随 Node 分发。尤其不能用 npm 卸载正在管理其他包的 npm 本身。
_RUNTIME = {"node", "npm", "corepack"}


def _version(text):
    if not isinstance(text, str) or len(text) > 128 or not (match := _VERSION.fullmatch(text)):
        return None
    major, minor, patch, pre = match.groups()
    parts = tuple((0, int(x)) if x.isdigit() else (1, x) for x in pre.split(".")) if pre else ()
    return int(major), int(minor), int(patch), pre is None, parts


def prefixes(home: Path, path_value: str | None = None) -> list[Path]:
    # GNOME 启动的程序通常不读取 .bashrc。保留多个 Node 环境，各自单独检查。
    search = os.environ.get("PATH", "") if path_value is None else path_value
    paths = [Path(p).parent for p in search.split(os.pathsep)
             if p and Path(p).name == "bin" and Path(p).is_relative_to(home)]
    paths.extend((home / ".local", home / ".npm-global"))
    for pattern in (".local/opt/node-*", ".nvm/versions/node/*", ".local/share/fnm/node-versions/*/installation"):
        paths.extend(sorted(home.glob(pattern)))
    found = []
    for prefix in dict.fromkeys(paths):
        try:
            root = prefix / "lib/node_modules"
            if (prefix != home and prefix.is_relative_to(home) and root.is_dir()
                    and root.resolve(strict=True) == root and (prefix / "bin").resolve(strict=True) == prefix / "bin"
                    and str(prefix).isprintable() and prefix.stat().st_uid == os.getuid()):
                found.append(prefix)
        except (OSError, RuntimeError):
            continue
    return found


def _runner(prefix: Path, home: Path) -> tuple[str, ...]:
    # 使用绝对的 Node 和 npm-cli.js。单独配置的用户前缀可以借用系统运行时。
    base = prefix
    if prefix in (home / ".local", home / ".npm-global") and not (prefix / "bin/node").exists():
        base = Path("/usr")
    node, npm = base / "bin/node", base / "bin/npm"
    try:
        script = npm.resolve(strict=True)
        roots = [base / "lib/node_modules/npm"]
        if base == Path("/usr"):
            roots.append(base / "share/nodejs/npm")
        if not any(script == root / "bin/npm-cli.js" for root in roots):
            return ()
        manifest = metadata(script.parents[1] / "package.json")
        bins = manifest.get("bin")
        if (manifest.get("name") != "npm" or not isinstance(bins, dict)
                or bins.get("npm") not in ("bin/npm-cli.js", "./bin/npm-cli.js")):
            return ()
        for path in (node, script):
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK)
                    or info.st_uid not in (0, os.getuid()) or info.st_mode & stat.S_IWOTH):
                return ()
        with node.open("rb") as handle:
            if handle.read(4) != b"\x7fELF":
                return ()
        return str(node), str(script)
    except (OSError, RuntimeError):
        return ()


@dataclass(frozen=True)
class NpmPackage:
    prefix: Path
    name: str
    version: str
    commands: tuple[str, ...]
    runner: tuple[str, ...]
    revision: str

    @property
    def target(self):
        return UpdateTarget("cli", self.name, str(self.prefix))

    @property
    def directory(self):
        return self.prefix / "lib/node_modules" / self.name

    def command(self, operation: str, *args) -> tuple[str, ...]:
        if not self.runner:
            raise OSError("无法核实该包使用的 npm 运行环境")
        return (*self.runner, operation, "--global", "--prefix", str(self.prefix), "--no-update-notifier", *args)

    def environment(self):
        # npm 生命周期脚本经常依赖 /usr/bin/env node。优先使用同一运行时。
        return {**os.environ, "PATH": str(Path(self.runner[0]).parent) + os.pathsep + os.environ.get("PATH", "")}

    def uninstall(self):
        return self.command("uninstall", "--", self.name) if self.runner else ()


def _read_package(prefix, manifest, runner):
    root = prefix / "lib/node_modules"
    folder = manifest.parent
    if folder.resolve(strict=True) != folder or folder.stat().st_uid != os.getuid():
        return None
    data = metadata(manifest)
    name, version, bins = data.get("name"), data.get("version"), data.get("bin")
    if (not isinstance(name, str) or not _PACKAGE.fullmatch(name) or len(name) > 214
            or root / name != folder or not _version(version)):
        return None
    if isinstance(bins, str):
        bins = {name.split("/")[-1]: bins}
    if not isinstance(bins, dict) or not bins:
        return None
    paths = [manifest]
    commands = []
    for command, relative in sorted(bins.items()):
        if not COMMAND.fullmatch(command) or not isinstance(relative, str) or not relative:
            continue
        relative = Path(relative)
        if relative.is_absolute() or ".." in relative.parts or not str(relative).isprintable():
            continue
        program = folder / relative
        link = prefix / "bin" / command
        if not link.is_symlink():
            continue
        try:
            target = program.resolve(strict=True)
            if (not target.is_relative_to(folder) or link.resolve(strict=True) != target
                    or not target.is_file() or not os.access(target, os.X_OK)):
                continue
        except (OSError, RuntimeError):
            continue
        commands.append(command)
        paths.extend((link, target))
    if not commands:
        return None
    if name in _RUNTIME or len(commands) != len(bins):
        runner = ()
    paths.extend(map(Path, runner))
    return NpmPackage(prefix, name, version, tuple(commands), runner, revision(paths))


def packages(home: Path | None = None, path_value: str | None = None):
    home = home or Path.home()
    result = {}
    for prefix in prefixes(home, path_value):
        runner = _runner(prefix, home)
        root = prefix / "lib/node_modules"
        for pattern in ("*/package.json", "@*/*/package.json"):
            for manifest in root.glob(pattern):
                try:
                    package = _read_package(prefix, manifest, runner)
                except (OSError, ValueError, RuntimeError):
                    continue
                if package:
                    result[package.target] = package
    return result


def check_updates(targets: tuple[UpdateTarget, ...]) -> tuple[Update, ...]:
    """每个前缀只查询一次。npm 用退出码 1 同时表示发现更新或出错。"""
    installed = packages()
    groups = {}
    for target in sorted(set(targets)):
        if target.source != "cli":
            continue
        package = installed.get(target)
        if not package or not package.runner:
            raise OSError(f"{target.package} 的 npm 安装目录已变化，请刷新应用列表")
        groups.setdefault(package.prefix, []).append(package)
    items = []
    for group in groups.values():
        first = group[0]
        command = first.command("outdated", "--json", "--no-all", "--ignore-scripts",
                                "--fetch-retries=0", "--fetch-timeout=12000", "--",
                                *(pkg.name for pkg in group))
        try:
            result = subprocess.run(command, cwd=first.prefix, env=first.environment(), stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, errors="replace", timeout=25, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OSError("npm 检查超时，请稍后重试") from exc
        try:
            data = json.loads(result.stdout)
        except (ValueError, RecursionError) as exc:
            raise OSError("npm 返回了无法识别的更新信息，请检查网络和软件源") from exc
        if (not isinstance(data, dict) or result.returncode not in (0, 1)
                or (result.returncode and not data)
                or ("error" in data and (not isinstance(data["error"], dict) or "current" not in data["error"]))):
            raise OSError("npm 未能检查更新，请检查网络和软件源")
        for package in group:
            if package.name not in data:
                continue
            records = data[package.name]
            if not isinstance(records, list):
                records = [records]
            # 同名的内部依赖可能也出现在结果里，只接受顶层包。
            rows = [row for row in records if isinstance(row, dict)
                    and row.get("location", str(package.directory)) == str(package.directory)]
            if not rows and records and all(isinstance(row, dict) and row.get("location") for row in records):
                continue
            if len(rows) != 1 or rows[0].get("current") != package.version:
                raise OSError(f"{package.name} 的安装版本已变化，请刷新应用列表")
            latest = rows[0].get("latest") or rows[0].get("wanted")
            if not _version(latest):
                raise OSError(f"npm 未返回有效的 {package.name} 版本")
            if _version(latest) > _version(package.version):
                items.append(Update(package.target, package.version, latest, reference=str(package.prefix),
                                    version_id=package.revision, origin="npm 全局包"))
    return tuple(items)


def prepare(item: Update) -> tuple[NpmPackage, tuple[str, ...]]:
    package = packages().get(item.target)
    if (not package or not package.runner or item.version_id != package.revision
            or item.current != package.version or not _version(item.available)
            or _version(item.available) <= _version(package.version)):
        raise OSError("命令入口、版本或 npm 安装目录已变化，请重新检查")
    command = package.command("install", "--engine-strict", "--no-fund", "--no-audit", "--",
                              f"{package.name}@{item.available}")
    return package, command


def verify_update(item: Update):
    installed = packages().get(item.target)
    if not installed or not installed.runner or installed.version != item.available:
        raise OSError(f"未能核实 {item.target.package} 的目标版本 {item.available}，请刷新后检查")
