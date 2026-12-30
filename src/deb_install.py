"""本地 DEB 的预演与安装。只有用户明确选中的包才会被解析。"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import tempfile
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from apt_updates import INSTALL_OPTIONS, _APT, _AUTH, _INSTALL, _PACKAGE, _VERSION, _cache, _changes, verify_apt
from update_model import Update
from updates import _execute

_METADATA = "\n".join("${" + field + "}" for field in (
    "Package", "Version", "Architecture", "Installed-Size", "Maintainer", "binary:Summary"
)) + "\n"


class AlreadyInstalled(OSError):
    """该文件对应的版本已经安装，无需再次申请授权。"""

    def __init__(self, package, version):
        super().__init__(f"已安装 {package} {version}，无需重复安装")
        self.package = package
        self.version = version


@dataclass(frozen=True)
class DebPlan:
    path: Path
    package: str
    version: str
    architecture: str
    installed: str
    size: int
    installed_size: int | None
    maintainer: str
    summary: str
    dependencies: tuple[Update, ...]
    fingerprint: tuple[int, int, int, int]
    digest: str


def display_text(text):
    """去除换行和双向控制符，避免文件名或包描述混淆确认内容。"""
    return "".join(" " if unicodedata.category(c).startswith("C") else c for c in text).strip()


def _identity(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


@dataclass(frozen=True)
class DebFile:
    path: Path
    size: int
    modified: float
    fingerprint: tuple[int, int, int, int]


def list_debs(directories, added=()):
    """只列出下载目录第一层和手工选择的文件，不扫描或运行包内的内容。"""
    files = []
    paths = dict.fromkeys(added)
    for directory in directories:
        try:
            paths.update(dict.fromkeys(p for p in directory.iterdir()
                                       if not p.name.startswith(".") and p.suffix.casefold() == ".deb"))
        except OSError:
            continue
    for path in paths:
        if not path.is_absolute() or path.suffix.casefold() != ".deb":
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append(DebFile(path, info.st_size, info.st_mtime, _identity(info)))
    return sorted(files, key=lambda item: (-item.modified, item.path.name.casefold()))


@contextmanager
def _snapshot(path, expected=None):
    """用同一份私有副本做检查和安装，授权期间原下载文件再被改写也不影响副本。"""
    if not path.is_absolute() or path.suffix.casefold() != ".deb":
        raise OSError("请选择本机的 .deb 安装包")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError("请选择普通 DEB 文件，不能使用文件夹或符号链接")
    changed = "安装包已变化，请等待下载完成后重新选择"
    with tempfile.TemporaryDirectory(prefix="app-manager-deb-", dir="/tmp") as directory:
        staged = Path(directory) / "package.deb"
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            identity = _identity(info)
            if not stat.S_ISREG(info.st_mode) or (expected and identity != expected.fingerprint):
                raise OSError(changed)
            if src.read(8) != b"!<arch>\n":
                raise OSError("这不是有效的 DEB 安装包，请检查文件是否下载完整")
            src.seek(0)
            digest = hashlib.sha256()
            left = info.st_size
            with staged.open("xb") as dest:
                while left:
                    chunk = src.read(min(left, 1024 * 1024))
                    if not chunk:
                        raise OSError(changed)
                    dest.write(chunk)
                    digest.update(chunk)
                    left -= len(chunk)
            if (_identity(os.fstat(src.fileno())) != identity or _identity(path.lstat()) != identity
                    or (expected and digest.hexdigest() != expected.digest)):
                raise OSError(changed)
        staged.chmod(0o400)
        yield staged, identity, digest.hexdigest()


def _read(command):
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=45,
                              env=dict(os.environ, LC_ALL="C", LANGUAGE="C"))
    except subprocess.TimeoutExpired as exc:
        raise OSError("检查安装包超时，请稍后再试") from exc


def _metadata(staged):
    proc = _read(["/usr/bin/dpkg-deb", "--showformat=" + _METADATA, "--show", str(staged)])
    fields = proc.stdout.removesuffix("\n").split("\n")
    if proc.returncode or len(fields) != 6:
        raise OSError("无法读取 DEB 信息，文件可能已损坏或尚未下载完成")
    name, version, arch, size, maintainer, summary = fields
    if (not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name) or not _VERSION.fullmatch(version)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", arch)):
        raise OSError("安装包中的包名、版本或架构无效")
    installed_size = int(size) * 1024 if re.fullmatch(r"[0-9]{1,14}", size) else None
    return name, version, arch, installed_size, display_text(maintainer)[:200], display_text(summary)[:300]


def _check_payload(staged):
    # 控制信息正常时数据区仍可能未下载完整。仅用普通用户读取目录，不解包到系统。
    try:
        result = subprocess.run(["/usr/bin/dpkg-deb", "--contents", str(staged)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise OSError("读取安装包内容超时，请检查文件是否完整") from exc
    if result.returncode:
        raise OSError("安装包内容损坏或没有下载完整，请重新下载")


def _command(staged, *, simulate, dependencies=(), additional=()):
    if simulate:
        first = [_APT, "--simulate"]
    else:
        # 等待授权时其他进程仍可能改变系统。仅允许已确认的包和版本，拒绝隐式增加依赖。
        first = [*_AUTH, _APT, "--trivial-only", "-o", "APT::Status-Fd=1"]
    pins = []
    for item in dependencies:
        if (item.target.source != "apt" or item.blocked or not _PACKAGE.fullmatch(item.target.package)
                or not _VERSION.fullmatch(item.available)):
            raise OSError("依赖信息无法核实，请重新检查安装包")
        pins.append(f"{item.target.package}={item.available}")
    return [*first, *INSTALL_OPTIONS, "install", "--", *pins, str(staged), *map(str, additional)]


def _package_key(api, package, arch):
    architectures = api.get_architectures()
    if arch != "all" and arch not in architectures:
        raise OSError(f"此安装包适用于 {arch}，当前系统支持 {'、'.join(architectures)}")
    return package if arch in ("all", architectures[0]) else f"{package}:{arch}"


def _previous(cache, api, key, version):
    if key not in cache:
        return ""
    pkg = cache[key]
    if pkg._pkg.selected_state == api.SELSTATE_HOLD:
        raise OSError(f"{key} 已锁定版本，管家会保留当前设置")
    if not pkg.installed:
        return ""
    if pkg._pkg.current_state != api.CURSTATE_INSTALLED:
        raise OSError("已有的软件包尚未配置完成，请先处理系统中的安装任务")
    current = pkg.installed.version
    comparison = api.version_compare(version, current)
    if comparison == 0:
        raise AlreadyInstalled(key, version)
    if comparison < 0:
        raise OSError(f"已安装的版本 {current} 更新，已阻止降级到 {version}")
    return current


def _without_local(output, api, package, version, arch, previous):
    """核对用户选择的本地包，其余变更必须是软件源里的可信依赖。"""
    other = []
    installed = configured = False
    key = _package_key(api, package, arch)
    names = {key, f"{package}:{arch}"}
    if arch == "all":
        names.add(f"{package}:{api.get_architectures()[0]}")
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] not in names or fields[0] not in ("Inst", "Conf"):
            other.append(line)
            continue
        if fields[0] == "Inst":
            match = _INSTALL.match(line)
            if (installed or not match or match[3] != version or (match[2] or "") != previous
                    or not re.search(r"\blocal-deb\b", line) or f"[{arch}])" not in line):
                raise OSError("APT 选择的版本或来源与本地安装包不符，已停止")
            installed = True
        else:
            if configured or not line.startswith(f"Conf {fields[1]} ({version} "):
                raise OSError("无法核对本地软件包的配置变更")
            configured = True
    if not installed or not configured:
        raise OSError("APT 未能确认将安装选中的 DEB，已停止")
    return "\n".join(other)


def _dependencies(output, cache, api, package, version, arch, previous):
    return _changes(_without_local(output, api, package, version, arch, previous), (), cache, api)


def _simulate(staged, **kwargs):
    proc = _read(_command(staged, simulate=True, **kwargs))
    if proc.returncode:
        output = proc.stdout + "\n" + proc.stderr
        if "without removing" in output or "will be REMOVED" in output or "Remv " in output:
            raise OSError("安装会移除现有软件包，管家已阻止这次操作")
        reason = (proc.stderr.strip() or proc.stdout.strip())[-1400:]
        if "unmet dependencies" in output:
            reason = output[output.index("unmet dependencies") + len("unmet dependencies:"):].strip()[:1400]
        raise OSError("APT 无法完成安装预演，请检查依赖和软件源。\n" + reason)
    return proc.stdout


def _inspect(path, staged, identity, digest):
    name, version, arch, installed_size, maintainer, summary = _metadata(staged)
    with _cache() as (cache, api):
        key = _package_key(api, name, arch)
        previous = _previous(cache, api, key, version)
        output = _simulate(staged)
        deps = _dependencies(output, cache, api, name, version, arch, previous)
    return DebPlan(path, name, version, arch, previous, identity[-1], installed_size,
                   maintainer, summary, deps, identity, digest)


def preview_deb(path: Path) -> DebPlan:
    with _snapshot(path) as snapshot:
        plan = _inspect(path, *snapshot)
        _check_payload(snapshot[0])
        return plan


def install_deb(plan: DebPlan, progress) -> None:
    """确认后重新核对文件、版本和完整依赖，不把未经检查的路径传给提权进程。"""
    progress("正在复核安装包和依赖", None)
    with _snapshot(plan.path, plan) as snapshot:
        if _inspect(plan.path, *snapshot) != plan:
            raise OSError("安装内容或依赖已经改变，请重新检查安装包")
        progress("正在安装，请留意系统授权窗口", None)
        _execute(_command(snapshot[0], simulate=False, dependencies=plan.dependencies), progress)
    progress("正在核对安装结果", None)
    with _cache() as (cache, api):
        key = _package_key(api, plan.package, plan.architecture)
        pkg = cache[key] if key in cache else None
        if (not pkg or not pkg.installed or pkg._pkg.current_state != api.CURSTATE_INSTALLED
                or pkg.installed.version != plan.version or pkg.installed.architecture != plan.architecture):
            raise OSError(f"未能确认 {key} 已安装到 {plan.version}，请检查系统安装状态")
    if plan.dependencies:
        verify_apt(plan.dependencies)


@contextmanager
def _batch(items, files, *, verify_payload):
    """共享一次 APT 解算，严格区分受信任的软件源和已核对的本地文件。"""
    from release_updates import validate_sources

    external = tuple(u for u in items if u.external)
    regular = tuple(u for u in items if not u.external)
    if not external or tuple(f.item for f in files) != external:
        raise OSError("缺少所选的独立安装包，请重新下载")
    validate_sources(external)
    with ExitStack() as snapshots:
        paths = []
        local = []
        for record in files:
            item = record.item
            staged, identity, digest = snapshots.enter_context(_snapshot(record.path, record))
            name, version, arch, *_ = _metadata(staged)
            if (name != item.target.package.split(":")[0] or version != item.available
                    or arch != item.external.architecture or (item.size and item.size != identity[-1])
                    or (item.version_id.startswith("sha256:") and item.version_id != "sha256:" + digest)):
                raise OSError("下载的安装包与已确认的版本、架构或校验值不符")
            if verify_payload:
                _check_payload(staged)
            paths.append(staged)
            local.append((name, version, arch, item.current))

        with _cache() as (cache, api):
            for name, version, arch, previous in local:
                if _previous(cache, api, _package_key(api, name, arch), version) != previous:
                    raise OSError(f"{name} 的本机版本已变化，请重新检查")
            output = _simulate(paths[0], additional=paths[1:], dependencies=regular)
            for entry in local:
                output = _without_local(output, api, *entry)
            changes = _changes(output, regular, cache, api)
        yield paths, changes + external


def preview_batch(items, files):
    with _batch(items, files, verify_payload=True) as (_, changes):
        return changes


def install_batch(items, files, expected, progress):
    progress("正在复核下载文件、渠道和安装范围", None)
    with _batch(items, files, verify_payload=False) as (paths, changes):
        if changes != expected:
            raise OSError("更新涉及的软件包已变化，请重新检查并确认")
        pins = tuple(u for u in changes if not u.external)
        progress("正在更新，请留意系统授权窗口", None)
        _execute(_command(paths[0], additional=paths[1:], dependencies=pins, simulate=False), progress)
