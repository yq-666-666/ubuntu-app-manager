"""Snap 与 Flatpak 的只读检查、单项更新命令和安装结果核对。"""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from fnmatch import fnmatchcase

from update_model import Update, UpdateTarget


_SNAP = "/usr/bin/snap"
_FLATPAK = "/usr/bin/flatpak"
_SNAP_NAME = re.compile(r"[a-z0-9][a-z0-9-]*(?:_[a-z0-9]+)?")
_REVISION = re.compile(r"[1-9][0-9]{0,17}")
_FLATPAK_ID = re.compile(r"(?:[A-Za-z_]\w*\.){2,}[A-Za-z_][\w-]*", re.ASCII)
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_COMMIT = re.compile(r"[0-9a-f]{64}")


def _read(program: str, *args: str) -> str:
    name = "Snap" if program == _SNAP else "Flatpak"
    # snap 的翻译还会读取 LANGUAGE，单独设置 LC_ALL 不够。
    env = dict(os.environ, LC_ALL="C", LANG="C", LANGUAGE="C", FLATPAK_FANCY_OUTPUT="0")
    try:
        result = subprocess.run(
            [program, *args], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", env=env, timeout=20, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{name} 查询超时，请检查网络后重试") from exc
    except OSError as exc:
        raise OSError(f"无法运行 {name}，请检查是否已安装") from exc

    # snap 把“无更新”写到标准错误。Flatpak 查询部分远程仓库失败时也可能返回 0。
    error = result.stderr.strip()
    if result.returncode or (program == _FLATPAK and error):
        detail = " ".join(error.split())[:180]
        raise OSError(f"{name} 查询失败，{detail or '请检查网络和软件源'}")
    return (result.stdout or error).strip("\n")


def _size(text: str) -> int | None:
    """两个商店使用十进制的近似下载量。"""
    if raw := re.fullmatch(r"([0-9]{1,12}) bytes?", text):
        return int(raw[1])
    match = re.fullmatch(r"([0-9]{1,12}(?:\.[0-9]+)?)\s*([kKMGT]?)B", text)
    if not match:
        return None
    multiplier = {"": 1, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
    return round(float(match[1]) * multiplier[match[2].upper()])


def _versions(old: str, new: str, old_id: str, new_id: str) -> tuple[str, str]:
    if old and new and old != new:
        return old, new
    return (f"{old} ({old_id})" if old else old_id,
            f"{new} ({new_id})" if new else new_id)


def _snap_rows(*args: str) -> dict[str, list[str]]:
    output = _read(_SNAP, *args, "--color=never", "--unicode=never")
    if args == ("list",) and output.strip() == "No snaps are installed yet. Try 'snap install hello-world'.":
        return {}
    if args[0] == "refresh" and output.strip() == "All snaps up to date.":
        return {}
    lines = output.splitlines()
    column = "Tracking" if args[0] == "list" else "Size"
    if not lines or lines[0].split() != ["Name", "Version", "Rev", column, "Publisher", "Notes"]:
        raise OSError("无法识别 Snap 返回的版本列表")
    rows = {}
    for line in lines[1:]:
        values = line.split()
        if len(values) != 6 or values[0] in rows:
            raise OSError("无法核对 Snap 的软件包和修订号")
        rows[values[0]] = values
    return rows


def store_app_installed(source: str, package: str, scope: str | None) -> bool:
    """卸载后只查询本机，Flatpak 系统版和用户版分别判断。"""
    if source == "snap" and _SNAP_NAME.fullmatch(package):
        return package in _snap_rows("list")
    if source == "flatpak" and scope in {"user", "system"} and _FLATPAK_ID.fullmatch(package):
        rows = _read(_FLATPAK, "list", "--app", f"--{scope}", "--columns=application").splitlines()
        if all(_FLATPAK_ID.fullmatch(row) for row in rows):
            return package in rows
    raise OSError("无法核对软件包的安装范围")


def flatpak_running(package: str) -> bool:
    """Flatpak 沙盒内的 /app 路径不唯一，按运行实例的应用 ID 核对。"""
    rows = _read(_FLATPAK, "ps", "--columns=application").splitlines()
    if any(not _FLATPAK_ID.fullmatch(row) for row in rows):
        raise OSError("无法核对运行中的 Flatpak 应用，已停止卸载")
    return package in rows


def check_snap(targets: Iterable[UpdateTarget]) -> list[Update]:
    wanted = set(targets)
    if not wanted:
        return []
    if any(t.source != "snap" or t.scope or not _SNAP_NAME.fullmatch(t.package) for t in wanted):
        raise OSError("无法确认 Snap 软件包名称")
    pending = _snap_rows("refresh", "--list")
    wanted = {t for t in wanted if t.package in pending}
    if not wanted:
        return []
    installed = _snap_rows("list")
    # 按名称显式刷新会绕过 snap 的暂停设置，所以还需检查全局暂停。
    timing = _read(_SNAP, "refresh", "--time", "--abs-time")
    if not re.search(r"^last:", timing, re.M):
        raise OSError("无法确认 Snap 是否暂停更新")
    on_hold = re.search(r"^hold:", timing, re.M)
    updates = []
    for target in sorted(wanted):
        if target.package not in installed:
            raise OSError(f"未找到已安装的 Snap 应用 {target.package}")
        _, old, current_rev, _, _, notes = installed[target.package]
        _, new, next_rev, size, _, new_notes = pending[target.package]
        if current_rev == next_rev:
            continue
        flags = set(notes.split(",")) | set(new_notes.split(","))
        blocked = ""
        if on_hold or "held" in flags:
            blocked = "Snap 已暂停更新"
        elif flags & {"disabled", "broken", "devmode", "dangerous", "ignore-validation"}:
            blocked = "此 Snap 已停用或需要手动检查"
        elif not _REVISION.fullmatch(current_rev) or not _REVISION.fullmatch(next_rev):
            blocked = "无法核实 Snap 修订号"
        elif int(next_rev) < int(current_rev):
            blocked = "此更新会回退到较早的 Snap 修订号"
        versions = _versions(old, new, f"r{current_rev}", f"r{next_rev}")
        updates.append(Update(target, *versions, _size(size), version_id=next_rev, blocked=blocked))
    return updates


def _masked(reference: str, patterns: list[str]) -> bool:
    # Flatpak 的 mask 可以省略类型、架构和分支，* 只在单个分段内匹配。
    parts = reference.split("/")[1:]
    for line in patterns:
        pattern = line.strip()
        if not pattern or pattern.startswith("runtime/"):
            continue
        fields = pattern.removeprefix("app/").split("/")
        if len(fields) > 3 or not re.fullmatch(r"[A-Za-z0-9_.*\-/]+", pattern):
            raise OSError("无法识别 Flatpak 的暂停规则")
        if all(fnmatchcase(part, field or "*") for part, field in zip(parts, fields)):
            return True
    return False


def _flatpak_rows(scope: str, wanted: dict[str, UpdateTarget], remote: bool):
    command = ["remote-ls", "--updates", "--all"] if remote else ["list"]
    columns = "application,arch,branch,origin,version," + (
        "download-size,commit" if remote else "options,active"
    )
    output = _read(_FLATPAK, *command, "--app", f"--{scope}", f"--columns={columns}")
    rows = {}
    active = set()
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 7:
            raise OSError("无法识别 Flatpak 返回的版本列表")
        package, arch, branch, origin, version, extra, commit = fields
        if package not in wanted:
            continue
        if not remote:
            # 只有当前分支会导出菜单启动器，不得根据名字猜测其他已安装分支。
            if "current" not in (flag.strip() for flag in extra.split(",")):
                continue
            if package in active:
                raise OSError(f"无法确认 {package} 的当前分支")
            active.add(package)
        ref = f"app/{package}/{arch}/{branch}"
        if not all(_COMPONENT.fullmatch(value) for value in (arch, branch, origin)):
            raise OSError(f"无法核对 {package} 的 Flatpak 分支和来源")
        if (ref, origin) in rows or not re.fullmatch(r"[0-9a-f]{12,64}", commit):
            raise OSError(f"无法核对 {package} 的 Flatpak 版本")
        rows[ref, origin] = (version, commit, extra)
    return rows


def check_flatpak(targets: Iterable[UpdateTarget], scope: str) -> list[Update]:
    wanted = {}
    for target in targets:
        if (scope not in {"user", "system"} or target.scope != scope
                or target.source != "flatpak" or not _FLATPAK_ID.fullmatch(target.package)):
            raise OSError("无法确认 Flatpak 应用和安装范围")
        wanted[target.package] = target
    if not wanted:
        return []

    installed = _flatpak_rows(scope, wanted, remote=False)
    pending = _flatpak_rows(scope, wanted, remote=True)
    matching = installed.keys() & pending.keys()
    if not matching:
        return []
    masks = _read(_FLATPAK, "mask", f"--{scope}").splitlines()
    updates = []
    for ref, origin in sorted(matching):
        target = wanted[ref.split("/")[1]]
        old, current_id, _ = installed[ref, origin]
        new, next_id, size = pending[ref, origin]
        if current_id == next_id:
            continue
        blocked = ""
        commit = ""
        if _masked(ref, masks):
            blocked = "Flatpak 已暂停此应用的更新"
        else:
            # remote-ls 只显示提交号的前 12 位，必须与同一仓库完整提交号相符。
            # 本地仓库等来源在 remote-ls 后不一定保留可供 --cached 使用的索引。
            commit = _read(_FLATPAK, "remote-info", f"--{scope}",
                           "--show-commit", origin, ref).strip()
            if not _COMMIT.fullmatch(commit) or not commit.startswith(next_id):
                blocked = "Flatpak 版本已变化，请重新检查"
                commit = ""
        versions = _versions(old, new, current_id, next_id)
        updates.append(Update(target, *versions, _size(size), reference=ref,
                              version_id=commit, blocked=blocked, origin=origin))
    return updates


def store_command(update: Update) -> list[str]:
    """仅生成一个已确认目标的命令，缺少名称、分支或版本时绝不回退为全量刷新。"""
    if update.blocked:
        raise OSError(update.blocked)
    target, version = update.target, update.version_id
    if (target.source == "snap" and not target.scope and not update.reference
            and _SNAP_NAME.fullmatch(target.package) and _REVISION.fullmatch(version)):
        return ["/usr/bin/pkexec", "--disable-internal-agent", _SNAP, "refresh",
                f"--revision={version}", "--", target.package]
    parts = update.reference.split("/")
    if (target.source == "flatpak" and target.scope in {"user", "system"}
            and _FLATPAK_ID.fullmatch(target.package) and _COMMIT.fullmatch(version)
            and _COMPONENT.fullmatch(update.origin)
            and len(parts) == 4 and parts[:2] == ["app", target.package]
            and all(_COMPONENT.fullmatch(part) for part in parts[2:])):
        return [_FLATPAK, "update", f"--{target.scope}", "--app", "--noninteractive",
                "-y", f"--commit={version}", update.reference]
    raise OSError("无法确认应用的更新范围和目标版本")


def verify_store(update: Update) -> bool:
    """只读取安装状态，核实目标修订号或完整提交号。"""
    store_command(update)
    target = update.target
    if target.source == "snap":
        row = _snap_rows("list").get(target.package)
        return row is not None and row[2] == update.version_id
    active = _read(_FLATPAK, "info", f"--{target.scope}", "--show-commit", update.reference)
    return active.strip() == update.version_id
