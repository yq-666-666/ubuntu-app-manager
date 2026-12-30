"""应用更新事务。按安装范围检查，APT 合并预演，商店仅更新所选应用。"""
from __future__ import annotations

import os
import re
import signal
import selectors
import subprocess
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from collections import defaultdict, deque
from dataclasses import dataclass, replace

from apt_updates import apt_command, check_apt, pending_configurations, preview_apt, refresh_command, verify_apt
from catalog import discover_apps
import release_updates
import cli_npm
from store_updates import check_flatpak, check_snap, store_command, verify_store
from update_model import Update, UpdateTarget

CHANNELS = {
    ("apt", ""): "APT",
    ("snap", ""): "Snap",
    ("flatpak", "user"): "Flatpak · 个人",
    ("flatpak", "system"): "Flatpak · 系统",
    ("cli", ""): "命令行工具",
}


@dataclass(frozen=True)
class Report:
    items: tuple[Update, ...] = ()
    local: tuple[UpdateTarget, ...] = ()
    checked: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    sources: tuple[release_updates.Status, ...] = ()
    pending: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    items: tuple[Update, ...]
    apt_changes: tuple[Update, ...]
    files: tuple[release_updates.Download, ...] = ()

    @property
    def dependencies(self):
        selected = {u.target for u in self.items}
        return tuple(u for u in self.apt_changes if u.target not in selected)


@dataclass(frozen=True)
class Result:
    completed: int
    error: str = ""
    cancelled: bool = False


class Cancelled(OSError):
    pass


class CommandTimeout(OSError):
    pass


def target_for(entry):
    if entry.source == "cli":
        return entry.cli.target if entry.cli else None
    scope = entry.flatpak_scope or ""
    if entry.package and (entry.source, scope) in CHANNELS:
        return UpdateTarget(entry.source, entry.package, scope)
    if entry.source == "other" and entry.update_package:
        return UpdateTarget("apt", entry.update_package)
    return None


def group_apps(apps):
    """保留同一包的所有菜单入口，搜索任意入口都能找到该包。"""
    groups = defaultdict(list)
    for entry in apps:
        if target := target_for(entry):
            groups[target].append(entry)
    for target, entries in groups.items():
        if target.source == "cli":
            # 包名通常与主命令一致，避免用预热脚本等辅助命令代表整个包。
            primary = target.package.split("/")[-1]
            entries.sort(key=lambda e: (primary not in e.cli.aliases, e.name.casefold()))
    return dict(groups)


def _channel_key(target):
    # npm 的 scope 是当前 Node 安装目录，不同安装在界面中共用一个来源名称。
    return target.source, "" if target.source == "cli" else target.scope


def channel(target):
    return CHANNELS[_channel_key(target)]


def _check_channel(source, scope, name, group):
    try:
        if source == "apt":
            candidates, local = check_apt(group)
        elif source == "snap":
            candidates, local = check_snap(group), []
        elif source == "cli":
            candidates, local = cli_npm.check_updates(tuple(group)), []
        else:
            candidates, local = check_flatpak(group, scope), []
        seen = {u.target for u in candidates}
        if not seen.issubset(group) or len(seen) != len(candidates):
            raise OSError("返回的应用与本机目录不一致")
    except OSError as exc:
        return name, (), (), f"{name}　{exc}"
    return name, candidates, local, ""


def check_updates(targets) -> Report:
    active = []
    for (source, scope), name in CHANNELS.items():
        group = sorted({t for t in targets if _channel_key(t) == (source, scope)})
        if group:
            active.append((source, scope, name, group))
    if len(active) > 1:
        with ThreadPoolExecutor(max_workers=len(active)) as pool:
            outcomes = list(pool.map(lambda args: _check_channel(*args), active))
    else:
        outcomes = [_check_channel(*args) for args in active]
    items, local, checked, errors = [], [], [], []
    for name, candidates, local_group, error in outcomes:
        if error:
            errors.append(error)
        else:
            items.extend(candidates)
            local.extend(local_group)
            checked.append(name)
    return Report(tuple(items), tuple(local), tuple(checked), tuple(errors),
                  pending=pending_configurations() if "APT" in checked else ())


def check_releases(report, progress, stop, *, on_status=None) -> Report:
    """仅在进入更新页时联网查询。某一渠道失败时保留其他渠道的结果。"""
    if not report.local:
        return report
    try:
        sources = release_updates.scan(report.local, progress, stop, on_status=on_status)
    except OSError as exc:
        return replace(report, errors=report.errors + (f"独立更新　{exc}",))
    resolved = {s.target for s in sources if s.state in ("update", "current", "ahead", "disabled")}
    return replace(report, items=report.items + tuple(s.update for s in sources if s.update),
                   local=tuple(t for t in report.local if t not in resolved), sources=sources)


def _validate(items, files):
    if not items or len({item.target for item in items}) != len(items):
        raise OSError("请重新选择要更新的应用")
    if tuple(f.item for f in files) != tuple(u for u in items if u.external):
        raise OSError("下载的安装包与所选应用不符，请重新检查")
    for item in items:
        t = item.target
        if item.blocked or _channel_key(t) not in CHANNELS or (item.external and t.source != "apt"):
            raise OSError("所选应用暂时无法更新")
        if t.source == "cli":
            cli_npm.prepare(item)
        elif t.source != "apt":
            store_command(item)  # 先验证范围、版本和标识的格式
    return tuple(u for u in items if u.target.source == "apt")


def prepare_updates(items, files=()) -> Plan:
    items, files = tuple(items), tuple(files)
    apt = _validate(items, files)
    if files:
        from deb_install import preview_batch
        return Plan(items, preview_batch(apt, files), files)
    return Plan(items, preview_apt(apt) if apt else ())


def _command_lines(proc, *, timeout=None, stop=None):
    """安装脚本启动的服务可能继承输出管道。主命令退出后只读取已写入的内容。"""
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    pending = b""
    deadline = monotonic() + timeout if timeout is not None else None
    with selectors.PollSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            if stop is not None and stop.is_set():
                raise Cancelled("已取消刷新软件源")
            if deadline is not None and monotonic() >= deadline:
                raise CommandTimeout("刷新软件源超过 90 秒，已停止等待。请检查慢速或失效的软件源")
            ended = proc.poll() is not None
            wait = 0 if ended else .2
            if deadline is not None:
                wait = min(wait, max(0, deadline - monotonic()))
            if not selector.select(wait):
                if ended:
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                break
            lines = (pending + chunk).replace(b"\r", b"\n").split(b"\n")
            pending = lines.pop()[-8192:]
            for line in lines:
                yield line.decode("utf-8", "replace")
            if ended:
                break
    if pending:
        yield pending.decode("utf-8", "replace")


def _stop_process_group(proc):
    """只终止本次命令创建的进程组，不影响其他软件管理工具。"""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (AttributeError, OSError):
        try:
            proc.terminate()
        except (AttributeError, OSError):
            return
    try:
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, AttributeError, OSError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (AttributeError, OSError):
            try:
                proc.kill()
            except (AttributeError, OSError):
                pass


def _execute(argv, progress, *, timeout=None, stop=None, cwd=None, env=None):
    """持续消费输出，仅保留错误末尾。授权和安装阶段不强制超时或杀进程。"""
    tail = deque(maxlen=20)
    last = None
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True, cwd=cwd, env=env) as proc:
        try:
            for line in _command_lines(proc, timeout=timeout, stop=stop):
                match = re.match(r"(dlstatus|pmstatus):[^:]*:(\d{1,3})(?:[.,]\d+)?:", line)
                if match and int(match[2]) <= 100:
                    phase = "正在下载" if match[1] == "dlstatus" else "正在安装"
                    status = (phase, int(match[2]))
                    if status != last:
                        progress(*status)
                        last = status
                elif line.strip():
                    tail.append(line.strip()[-600:])
            code = proc.wait()
        except CommandTimeout:
            _stop_process_group(proc)
            raise
    if code == 126 and argv[0] == "/usr/bin/pkexec":
        raise Cancelled("已取消系统授权")
    if code == 127 and argv[0] == "/usr/bin/pkexec":
        raise OSError("未能获得管理员授权，请重试")
    if code:
        reason = "\n".join(tail)[-1800:]
        if "Could not get lock" in reason or "Unable to acquire" in reason:
            reason = "另一个软件管理工具正在运行，请等它完成后再试。"
        if "Trivial Only" in reason:
            reason = "安装范围已变化，请重新检查依赖并确认安装。"
        raise OSError(reason or f"软件包管理工具退出，状态码 {code}")


def refresh_sources(stop=None):
    _execute(refresh_command(), lambda *_: None, timeout=90, stop=stop)


def perform_updates(plan: Plan, progress) -> Result:
    """用户已确认。再次核对目录、版本和依赖。取消或失败时不再请求下一次授权。"""
    completed = 0
    stage = "检查更新范围"
    try:
        if not {u.target for u in plan.items}.issubset(group_apps(discover_apps())):
            raise OSError("应用入口已变化，请重新检查更新")
        apt = _validate(plan.items, plan.files)
        if not plan.files and prepare_updates(plan.items) != plan:
            raise OSError("更新涉及的软件包已变化，请重新检查并确认")
        if apt:
            stage = f"APT / DEB · {len(apt)} 个应用"
            if plan.files:
                from deb_install import install_batch
                install_batch(apt, plan.files, plan.apt_changes, progress)
            else:
                progress(f"正在更新 {stage}，请留意系统授权", None)
                _execute(apt_command(apt), progress)
            progress("正在核对安装结果", None)
            verify_apt(plan.apt_changes)
            completed += len(apt)
        for item in plan.items:
            target = item.target
            if target.source == "apt":
                continue
            if target.source == "cli":
                stage = f"命令行工具 · {target.package}"
                package, command = cli_npm.prepare(item)
                progress(f"正在更新 {stage}（{completed + 1}/{len(plan.items)}）", None)
                _execute(command, progress, cwd=package.prefix, env=package.environment())
                cli_npm.verify_update(item)
                completed += 1
                continue
            stage = f"{channel(target)} · {target.package}"
            progress(f"正在核对 {stage}", None)
            fresh = check_updates((target,))
            if fresh.errors or fresh.items != (item,):
                raise OSError("\n".join(fresh.errors) or "版本或来源已变化，请重新检查更新")
            progress(f"正在更新 {stage}（{completed + 1}/{len(plan.items)}）", None)
            _execute(store_command(item), progress)
            if not verify_store(item):
                raise OSError("未能确认目标版本，请重新检查更新")
            completed += 1
    except Cancelled as exc:
        return Result(completed, str(exc), True)
    except OSError as exc:
        return Result(completed, f"{stage}\n{exc}")
    return Result(completed)
