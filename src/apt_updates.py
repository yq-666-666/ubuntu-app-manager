"""只更新已识别的桌面应用。读取索引和模拟均不需要管理员权限。"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from update_model import Update, UpdateTarget

_APT = "/usr/bin/apt-get"
_AUTH = ("/usr/bin/pkexec", "--disable-internal-agent")
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?")
_VERSION = re.compile(r"[0-9][a-zA-Z0-9+.~:-]*")
_INSTALL = re.compile(r"Inst (\S+)(?: \[([^\]]+)\])? \(([^ )]+)(?: |\))")
_LOCK = threading.Lock()
INSTALL_OPTIONS = ("-y", "--no-remove", "--no-install-recommends",
                   "-o", "Dpkg::Use-Pty=0", "-o", "DPkg::Lock::Timeout=15",
                   "-o", "Dpkg::Options::=--force-confold")


def index_date() -> str:
    stamp = Path("/var/lib/apt/periodic/update-success-stamp")
    try:
        return datetime.fromtimestamp(stamp.stat().st_mtime).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return ""


def pending_configurations():
    """仅查看 dpkg 状态。遇到中断的安装，避免更新时隐式处理无关应用。"""
    with _LOCK:
        try:
            import apt_pkg
            with open("/var/lib/dpkg/status", "rb") as status:
                return tuple(row["Package"] for row in apt_pkg.TagFile(status)
                             if row.get("Status", "").split()[-1:] in (["half-configured"], ["unpacked"],
                                                                      ["half-installed"]))
        except (ImportError, OSError, SystemError, KeyError):
            return ()  # 最终仍须由 APT 预演核对全部配置变更。


def pending_message(names):
    return ("以下软件包尚未完成安装配置，APT 会同时处理它们。为了保留当前状态，已暂停本次更新。"
            "请先在系统中处理未完成的安装，再检查更新。\n\n" + "、".join(names))


@contextmanager
def _cache():
    # apt_pkg 持有全局配置。只在后台使用，同一时刻只打开一个缓存。
    with _LOCK:
        try:
            import apt
            import apt_pkg
        except ImportError as exc:
            raise OSError("缺少 python3-apt，无法读取 APT 软件源") from exc
        try:
            with apt.Cache() as cache:
                yield cache, apt_pkg
        except (SystemError, apt_pkg.Error) as exc:
            raise OSError(f"无法读取 APT 软件源，{exc}") from exc


def desktop_defaults(packages: set[str]) -> set[str]:
    """没有初装记录时，用已装 Ubuntu 桌面元包及其 Task 字段推断默认组件。"""
    if not packages:
        return set()

    def record(name):
        if name not in cache:
            return {}
        version = cache[name].installed
        if version and any(o.trusted and o.origin == "Ubuntu" for o in version.origins):
            return version.record
        return {}

    def task_names(name):
        return {s.strip() for s in record(name).get("Task", "").split(",") if s.strip()}

    try:
        with _cache() as (cache, _):
            tasks = {name: task_names(name) for name in packages}
            profiles = {task for names in tasks.values() for task in names
                        if re.fullmatch(r"[a-z0-9][a-z0-9+.-]*-desktop(?:-minimal)?", task)}
            installed = {name for name in profiles
                         if record(name).get("Section", "").split("/")[-1] == "metapackages"}
            # 桌面元包可能已被移除。当前会话包只能证明该桌面共有的基础组件。
            session = os.environ.get("XDG_SESSION_DESKTOP") or os.environ.get("DESKTOP_SESSION", "")
            session = re.sub("-(?:wayland|xorg)$", "", session)
            base = session + "-desktop-minimal"
            if base in profiles and base in task_names(session + "-session"):
                installed.add(base)
            return {name for name, groups in tasks.items() if groups & installed}
    except (OSError, KeyError, ValueError):
        return set()


def _candidate(pkg, api, target, *, dependency=False):
    old, new = pkg.installed, pkg.candidate
    if (not new or (not old and not dependency)
            or (old and api.version_compare(new.version, old.version) <= 0)):
        return None
    trusted = [origin for origin in new.origins if origin.trusted]
    blocked = ""
    if pkg._pkg.selected_state == api.SELSTATE_HOLD:
        blocked = "已锁定版本"
    elif old and pkg._pkg.current_state != api.CURSTATE_INSTALLED:
        blocked = "安装尚未完成"
    elif not new.downloadable or not trusted:
        blocked = "没有受信任的下载源"
    elif new.record.get("Phased-Update-Percentage", "100") != "100":
        blocked = "分阶段发布，稍后再试"
    elif not _VERSION.fullmatch(new.version):
        blocked = "版本号无法核实"
    return Update(
        target, old.version if old else "", new.version, size=new.size,
        reference=", ".join(dict.fromkeys(o.site or o.origin for o in trusted)),
        version_id=new.record.get("SHA256", ""), blocked=blocked,
        security=any(o.origin == "Ubuntu" and o.archive.endswith("-security") for o in trusted),
    )


def check_apt(targets):
    """返回可升级项和没有可用软件源的本地包，避免把后者误报成已是最新版。"""
    results, local = [], []
    with _cache() as (cache, api):
        for target in targets:
            name = target.package
            if target.source != "apt" or target.scope or not _PACKAGE.fullmatch(name):
                raise OSError("无法识别 APT 软件包")
            if name not in cache or not cache[name].installed:
                local.append(target)
                continue
            pkg = cache[name]
            item = _candidate(pkg, api, target)
            if item:
                results.append(item)
            elif not any(v.downloadable and any(o.trusted for o in v.origins) for v in pkg.versions):
                local.append(target)
    return results, local


def refresh_command():
    return [*_AUTH, _APT, "--error-on=any", "-o", "Acquire::Retries=1",
            "-o", "Acquire::http::Timeout=20", "-o", "Acquire::https::Timeout=20", "update"]


def apt_command(items, *, simulate=False):
    if not items:
        raise OSError("没有选择 APT 应用")
    args = []
    for item in items:
        t = item.target
        if (t.source != "apt" or t.scope or item.blocked or not item.current
                or not _PACKAGE.fullmatch(t.package) or not _VERSION.fullmatch(item.available)):
            raise OSError("无法安全更新此 APT 软件包")
        args.append(f"{t.package}={item.available}")
    prefix = [_APT, "--simulate"] if simulate else [*_AUTH, _APT, "-o", "APT::Status-Fd=1"]
    return [*prefix, "--only-upgrade", *INSTALL_OPTIONS, "install", "--", *args]


def _changes(output, items, cache, api):
    if cache.broken_count:
        raise OSError("系统里有尚未解决的软件包依赖，请先用系统更新器处理")
    requested = {}
    for item in items:
        name = item.target.package
        if name not in cache or cache[name].fullname in requested:
            raise OSError("软件包已变化，请重新检查更新")
        requested[cache[name].fullname] = item
    changes, configured = {}, set()
    for line in output.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise OSError("更新需要移除其他软件包，已停止")
        if line.startswith("Conf "):
            fields = line.split()
            if len(fields) < 2 or fields[1] not in cache:
                raise OSError("无法核对配置变更")
            configured.add(cache[fields[1]].fullname)
        if not line.startswith("Inst "):
            continue
        match = _INSTALL.match(line)
        if not match or match[1] not in cache:
            raise OSError("无法核对更新涉及的软件包")
        name, previous, version = match.groups()
        pkg = cache[name]
        key = pkg.fullname
        selected = requested.get(key)
        target = selected.target if selected else UpdateTarget("apt", name)
        change = _candidate(pkg, api, target, dependency=not selected)
        if (not change or change.current != (previous or "") or change.available != version
                or (selected and selected != change) or key in changes):
            raise OSError(f"{name} 的版本或来源已变化，请重新检查更新")
        if change.blocked:
            raise OSError(f"无法更新 {name}，{change.blocked}")
        changes[key] = change
    if extra := configured - changes.keys():
        raise OSError(pending_message(sorted(extra)))
    if not requested.keys() <= changes.keys() or configured != changes.keys():
        raise OSError("更新范围与所选应用不一致，请重新检查更新")
    return tuple(changes[key] for key in sorted(changes))


def preview_apt(items) -> tuple[Update, ...]:
    try:
        proc = subprocess.run(apt_command(items, simulate=True), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=45,
                              env=dict(os.environ, LC_ALL="C"))
    except subprocess.TimeoutExpired as exc:
        raise OSError("APT 检查超时，请稍后再试") from exc
    if proc.returncode:
        reason = (proc.stderr.strip() or proc.stdout.strip())[-1400:]
        raise OSError("APT 无法准备这次更新，请先联网检查。\n" + reason)
    with _cache() as (cache, api):
        return _changes(proc.stdout, items, cache, api)


def verify_apt(items):
    with _cache() as (cache, api):
        for item in items:
            name = item.target.package
            pkg = cache[name] if name in cache else None
            if (not pkg or not pkg.installed or pkg.installed.version != item.available
                    or pkg._pkg.current_state != api.CURSTATE_INSTALLED):
                raise OSError(f"{name} 未能确认已安装目标版本，请重新检查更新")
