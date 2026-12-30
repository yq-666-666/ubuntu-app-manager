"""只更新已识别的桌面应用。读取索引和模拟均不需要管理员权限。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic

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
    bad = {"half-configured", "unpacked", "half-installed"}
    found = []
    try:
        with open("/var/lib/dpkg/status", "rb") as status:
            package = ""
            broken = False
            for raw in status:
                if raw in (b"\n", b"\r\n"):
                    if broken and package:
                        found.append(package)
                    package, broken = "", False
                elif raw.startswith(b"Package:"):
                    package = raw[8:].decode("utf-8", "replace").strip()
                elif raw.startswith(b"Status:"):
                    parts = raw[7:].decode("utf-8", "replace").split()
                    broken = bool(parts and parts[-1] in bad)
            if broken and package:
                found.append(package)
        return tuple(found)
    except OSError:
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


_DEFAULT_CACHE = _cache


def _run_worker(action: str, payload):
    """在一次性子进程中读取 apt.Cache()，退出后由操作系统立刻回收缓存内存。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-Bs", str(Path(__file__).resolve()), "--worker", action],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("读取 APT 软件源超时，请稍后再试") from exc
    except OSError as exc:
        raise OSError(f"无法启动 APT 检查进程，{exc}") from exc
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        raise OSError(detail or "无法读取 APT 软件源") from exc
    if proc.returncode or not isinstance(data, dict) or "error" in data:
        raise OSError((isinstance(data, dict) and data.get("error")) or "无法读取 APT 软件源")
    return data["result"]


def _desktop_defaults_in_process(packages: set[str]) -> set[str]:
    def record(name):
        if name not in cache:
            return {}
        version = cache[name].installed
        if version and any(o.trusted and o.origin == "Ubuntu" for o in version.origins):
            return version.record
        return {}

    def task_names(name):
        return {s.strip() for s in record(name).get("Task", "").split(",") if s.strip()}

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


def desktop_defaults(packages: set[str]) -> set[str]:
    """没有初装记录时，用已装 Ubuntu 桌面元包及其 Task 字段推断默认组件。"""
    if not packages:
        return set()
    try:
        if _cache is _DEFAULT_CACHE:
            return set(_run_worker("desktop_defaults", sorted(packages)))
        return _desktop_defaults_in_process(packages)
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


_LOCAL_RECORDS_LOCK = threading.Lock()
_LOCAL_RECORDS_CACHE: tuple[tuple[int, int, int, int] | None, float, dict[UpdateTarget, tuple]] | None = None


def _dpkg_stamp() -> tuple[int, int, int, int] | None:
    try:
        info = os.stat("/var/lib/dpkg/status")
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size
    except OSError:
        return None


def _local_record_for(pkg, api, target):
    if not pkg.installed or pkg._pkg.current_state != api.CURSTATE_INSTALLED:
        return None
    if any(v.downloadable and any(o.trusted for o in v.origins) for v in pkg.versions):
        return None
    v = pkg.installed
    return (
        target,
        v.version,
        v.architecture,
        v.homepage or "",
        pkg._pkg.selected_state == api.SELSTATE_HOLD,
        v.record.get("Vcs-Browser", "") or v.record.get("Vcs-Git", "").split(" ")[0],
    )


def _check_apt_in_process(targets, *, with_local_records=False):
    results, local, local_records = [], [], []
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
                if with_local_records and (record := _local_record_for(pkg, api, target)):
                    local_records.append(record)
    if with_local_records:
        return results, local, local_records
    return results, local


def check_apt(targets):
    """返回可升级项和没有可用软件源的本地包，避免把后者误报成已是最新版。"""
    global _LOCAL_RECORDS_CACHE
    targets = list(targets)
    for target in targets:
        if target.source != "apt" or target.scope or not _PACKAGE.fullmatch(target.package):
            raise OSError("无法识别 APT 软件包")
    if not targets:
        return [], []
    if _cache is not _DEFAULT_CACHE:
        return _check_apt_in_process(targets)
    stamp = _dpkg_stamp()
    data = _run_worker("check_apt", [[t.source, t.package, t.scope] for t in targets])
    results = [
        Update(
            UpdateTarget(*row["target"]),
            row["current"],
            row["available"],
            row["size"],
            row["reference"],
            row["version_id"],
            row["blocked"],
            row["security"],
            row["origin"],
        )
        for row in data["items"]
    ]
    local = [UpdateTarget(*t) for t in data["local"]]
    records = {
        UpdateTarget(*row[0]): (UpdateTarget(*row[0]), row[1], row[2], row[3], row[4], row[5])
        for row in data.get("local_records", ())
    }
    if stamp is not None:
        with _LOCAL_RECORDS_LOCK:
            _LOCAL_RECORDS_CACHE = (stamp, monotonic(), records)
    return results, local


def _installed_local_in_process(targets):
    records = []
    with _cache() as (cache, api):
        for t in targets:
            if (t.source != "apt" or t.scope or not _PACKAGE.fullmatch(t.package)
                    or t.package not in cache):
                continue
            if record := _local_record_for(cache[t.package], api, t):
                records.append(record)
    return records


def _dpkg_installed_packages() -> set[str] | None:
    """快速扫描 dpkg 状态中的已安装包名，避免为不存在的包启动 APT 缓存。"""
    names = set()
    try:
        with open("/var/lib/dpkg/status", "rb") as status:
            package = ""
            installed = False
            for raw in status:
                if raw in (b"\n", b"\r\n"):
                    if installed and package:
                        names.add(package)
                    package, installed = "", False
                elif raw.startswith(b"Package:"):
                    package = raw[8:].decode("utf-8", "replace").strip()
                elif raw.startswith(b"Status:"):
                    parts = raw[7:].decode("utf-8", "replace").split()
                    installed = bool(parts and parts[-1] == "installed")
            if installed and package:
                names.add(package)
        return names
    except OSError:
        return None


def installed_local_records(targets, *, fresh=False):
    targets = [
        t for t in targets
        if t.source == "apt" and not t.scope and _PACKAGE.fullmatch(t.package)
    ]
    if not targets:
        return []
    if _cache is not _DEFAULT_CACHE:
        return _installed_local_in_process(targets)
    if not fresh:
        stamp = _dpkg_stamp()
        with _LOCAL_RECORDS_LOCK:
            cached = _LOCAL_RECORDS_CACHE
        if (stamp is not None and cached is not None and cached[0] == stamp
                and monotonic() - cached[1] < 90
                and all(t in cached[2] for t in targets)):
            return [cached[2][t] for t in targets]
    installed = _dpkg_installed_packages()
    if installed is not None:
        targets = [t for t in targets if t.package.split(":", 1)[0] in installed]
        if not targets:
            return []
    rows = _run_worker("installed_local", [[t.source, t.package, t.scope] for t in targets])
    return [
        (UpdateTarget(*row[0]), row[1], row[2], row[3], row[4], row[5])
        for row in rows
    ]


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


def _worker_main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "--worker":
        return 2
    action = argv[1]
    try:
        payload = json.loads(sys.stdin.read())
        if action == "desktop_defaults":
            result = sorted(_desktop_defaults_in_process(set(payload)))
        elif action == "check_apt":
            targets = [UpdateTarget(*item) for item in payload]
            items, local, local_records = _check_apt_in_process(targets, with_local_records=True)
            result = {
                "items": [
                    {
                        "target": [u.target.source, u.target.package, u.target.scope],
                        "current": u.current,
                        "available": u.available,
                        "size": u.size,
                        "reference": u.reference,
                        "version_id": u.version_id,
                        "blocked": u.blocked,
                        "security": u.security,
                        "origin": u.origin,
                    }
                    for u in items
                ],
                "local": [[t.source, t.package, t.scope] for t in local],
                "local_records": [
                    [[t.source, t.package, t.scope], ver, arch, homepage, held, vcs]
                    for t, ver, arch, homepage, held, vcs in local_records
                ],
            }
        elif action == "installed_local":
            targets = [UpdateTarget(*item) for item in payload]
            result = [
                [[t.source, t.package, t.scope], ver, arch, homepage, held, vcs]
                for t, ver, arch, homepage, held, vcs in _installed_local_in_process(targets)
            ]
        else:
            raise OSError("不支持的 APT 检查操作")
        sys.stdout.write(json.dumps({"result": result}, ensure_ascii=False))
        return 0
    except OSError as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))
