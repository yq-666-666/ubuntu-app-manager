"""核对远端 DEB 的控制信息。检查不写入系统，不运行下载的程序。"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from apt_updates import _VERSION
from release_http import Client, HttpError, MAX_DEB, MAX_INDEX, Stopped, host
from release_providers import Asset, candidates
from release_sources import Installed, Source, _track, discover_source, installed_packages, read_choices
from update_model import Update, UpdateTarget


@dataclass(frozen=True)
class Release:
    source: Source
    asset: Asset
    architecture: str
    download_host: str
    header_hash: str
    header_size: int


@dataclass(frozen=True)
class Status:
    target: UpdateTarget
    current: str
    source: Source
    state: str
    note: str
    update: Update | None = None


def _compare(first, second):
    if first == second:
        return 0
    for op, result in (("gt", 1), ("lt", -1)):
        proc = subprocess.run(["/usr/bin/dpkg", "--compare-versions", first, op, second],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        if proc.returncode == 0:
            return result
        if proc.returncode != 1:
            raise OSError("无法比较 DEB 版本号")
    return 0


def _file_size(res):
    if res.status == 206:
        result = re.fullmatch(r"bytes 0-\d+/(\d+)", res.getheader("Content-Range", ""))
        if not result:
            raise OSError("下载服务器返回了错误的文件范围")
        value = result[1]
    else:
        value = res.getheader("Content-Length")
    if value is None:
        return None
    if not re.fullmatch(r"\d{1,12}", value) or not 192 <= int(value) <= MAX_DEB:
        raise OSError("安装包大小异常或超过 2 GiB")
    return int(value)


def _header(client, res):
    # ar 头、debian-binary 及 control.tar.* 的 60 字节成员头。只读取控制区。
    head = client.read(res, 132)
    if (len(head) != 132 or head[:8] != b"!<arch>\n" or head[8:24].rstrip(b" /") != b"debian-binary"
            or head[56:66].strip() != b"4" or head[66:72] != b"\x60\n2.0\n"
            or not re.fullmatch(rb"control\.tar(?:\.(?:gz|xz|zst|bz2|lzma))?", head[72:88].rstrip(b" /"))
            or not head[120:130].strip().isdigit() or head[130:] != b"\x60\n"):
        raise OSError("下载内容不是可识别的 DEB 安装包")
    size = int(head[120:130])
    if not 0 < size < MAX_INDEX - 192:
        raise OSError("安装包控制区大小异常")
    control = client.read(res, size + size % 2 + 60)
    if len(control) != size + size % 2 + 60 or not control[-60:].startswith(b"data.tar"):
        raise OSError("安装包控制区不完整")
    return head + control


def _control(data):
    # dpkg-deb 1.23 会核对标准输入长度，管道的 st_size 为 0。
    # 仅暂存有上限的控制区和数据区头，继续限制解析时间及内存。
    show_format = "\n".join("${%s}" % key for key in ("Package", "Version", "Architecture"))
    with tempfile.TemporaryFile() as header:
        header.write(data)
        header.seek(0)
        proc = subprocess.run(["/usr/bin/prlimit", "--as=268435456", "--cpu=4", "--",
                               "/usr/bin/dpkg-deb", "--showformat=" + show_format, "--show", "-"],
                              stdin=header, capture_output=True, timeout=6,
                              env=dict(os.environ, LC_ALL="C", LANGUAGE="C"))
    fields = proc.stdout.decode("ascii", errors="replace").split("\n")
    if (proc.returncode or len(fields) != 3 or not _VERSION.fullmatch(fields[1])
            or len(fields[1]) > 200):
        raise OSError("无法读取安装包中的版本信息")
    return fields


def _probe(app, source, asset, client):
    with client.open(asset.url, asset.domains, partial=True, referer=asset.referer) as (res, final):
        size = _file_size(res)
        if asset.size and size and size != asset.size:
            raise OSError("安装包大小与发布清单不符")
        data = _header(client, res)
        filename_host = host(final)
    name, version, arch = _control(data)
    if name != app.target.package.split(":")[0] or arch != app.arch:
        raise OSError("安装包的包名或处理器架构与已安装版本不符")
    track = _track(version)
    if track != source.track and not (track == "stable" and _track(asset.version_hint) == source.track):
        raise OSError("安装包与当前发布通道不符")
    release = Release(source, asset, arch, filename_host, hashlib.sha256(data).hexdigest(), len(data))
    return Update(app.target, app.version, version, size or asset.size, host(asset.url),
                  asset.checksum, blocked="已锁定版本" if app.held else "",
                  origin=source.label, external=release)


def check_one(app, source, client):
    def result(state, note, update=None):
        return Status(app.target, app.version, source, state, note, update)

    if source.kind == "disabled":
        return result("disabled", "已关闭独立检查，系统软件源仍然有效")
    if source.kind == "unknown":
        return result("unknown", "未发现公开发布地址，可手动指定")
    error = "没有适用于本机的 DEB，请查看发布页或指定地址"
    try:
        assets = candidates(app, source, client)
        for asset in assets[:5]:
            try:
                item = _probe(app, source, asset, client)
            except Stopped:
                raise
            except OSError as exc:
                error = str(exc)
                hint = asset.version_hint
                if not hint and isinstance(exc, HttpError):
                    match = re.search(r"(?<![0-9])([0-9]{1,6}(?:\.[0-9]{1,10}){2,5})(?![0-9])", exc.download_name)
                    hint = match[1] if match else ""
                if hint:
                    error = f"官网标注 {hint}，尚未核实安装包。{error}"
                continue
            comparison = _compare(item.available, app.version)
            if comparison == 0:
                return result("current", "与发布的 DEB 版本一致")
            if comparison < 0:
                return result("ahead", f"本机版本高于发布的 {item.available}，保留当前版本")
            return result("update", "可更新到 " + item.available + (" · 已锁定" if item.blocked else ""), item)
    except Stopped:
        raise
    except OSError as exc:
        error = str(exc)
    except (KeyError, IndexError, ValueError, StopIteration, TypeError, AttributeError,
            RecursionError, subprocess.TimeoutExpired):
        error = "发布信息格式已变化或暂时无法读取，请查看发布页"
    return result("failed", error)


def scan(targets, progress, stop, *, on_status=None):
    """分别检查同一批无 APT 源的应用。失败、关闭和取消均与已是最新版区分。"""
    choices = read_choices()
    installed = installed_packages(targets)
    results = {}
    total = len(installed)
    if not total:
        return ()

    def check(app):
        source = discover_source(app, choice=choices.get(app.target.package, ""))
        if stop.is_set():
            raise Stopped()
        return check_one(app, source, Client(stop))

    with ThreadPoolExecutor(max_workers=min(12, total), thread_name_prefix="release") as pool:
        futures = {pool.submit(check, app): app for app in installed.values()}
        for future in as_completed(futures):
            app = futures[future]
            try:
                status = future.result()
            except Stopped:
                status = Status(app.target, app.version, Source("unknown", ""), "cancelled", "已取消检查")
            except (ValueError, OSError) as exc:
                status = Status(app.target, app.version, Source("unknown", ""), "failed", str(exc))
            results[app.target] = status
            if on_status is not None:
                on_status(status)
            progress(len(results), total)
    return tuple(results[t] for t in targets if t in results)


@dataclass(frozen=True)
class Download:
    item: Update
    path: Path
    fingerprint: tuple[int, int, int, int]
    digest: str


def validate_sources(items):
    """复核用户选择、本机版本、锁定状态和 APT 来源，避免旧列表继续安装。"""
    choices = read_choices()
    installed = installed_packages([u.target for u in items], fresh=True)
    for item in items:
        app = installed.get(item.target)
        release = item.external
        if (not app or not release or app.held or item.blocked or app.arch != release.architecture
                or app.version != item.current or item.version_id != release.asset.checksum
                or discover_source(app, choice=choices.get(item.target.package, "")) != release.source):
            raise OSError(f"{item.target.package} 的安装状态或更新渠道已变化，请重新检查")


def _fetch(item, path, client, progress):
    release = item.external
    asset = release.asset
    digest = hashlib.sha256()
    algorithm, _, expected = asset.checksum.partition(":")
    if algorithm not in ("", "sha256", "sha512", "md5"):
        raise OSError("不支持的发布校验值")
    # MD5 仅用于发现传输错误。确认窗口仅把 SHA-256/512 标为发布校验。
    verifier = (hashlib.new(algorithm, usedforsecurity=False)
                if algorithm and algorithm != "sha256" else None)
    with client.open(asset.url, asset.domains, referer=asset.referer) as (res, final):
        if host(final) != release.download_host:
            raise OSError("实际下载域名已变化，请重新检查")
        size = _file_size(res)
        if item.size and size and item.size != size:
            raise OSError("文件大小已变化，请重新检查")
        limit = item.size or size
        header = client.read(res, release.header_size)
        if hashlib.sha256(header).hexdigest() != release.header_hash:
            raise OSError("安装包的控制信息已变化，请重新检查")
        count, previous, chunk = 0, None, header
        with path.open("xb") as out:
            while chunk:
                count += len(chunk)
                if count > (limit or MAX_DEB):
                    raise OSError("下载量超过预期，已停止")
                digest.update(chunk)
                if verifier:
                    verifier.update(chunk)
                out.write(chunk)
                percent = count * 100 // limit if limit else None
                if percent != previous:
                    progress(percent)
                    previous = percent
                chunk = client.read(res, 512 * 1024)
            if limit and count != limit:
                raise OSError("安装包未下载完整")
            if expected and (verifier or digest).hexdigest() != expected:
                raise OSError("文件与发布方提供的校验值不符，已阻止安装")
            client.check()
    path.chmod(0o400)
    info = path.lstat()
    return Download(item, path, (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size), digest.hexdigest())


def download(items, directory, progress, stop, *, client=None):
    """仅在用户确认后下载，调用方持有 0700 临时目录直至确认或取消安装。"""
    import shutil
    external = tuple(u for u in items if u.external)
    if not external or any(u.blocked for u in external):
        raise OSError("没有可下载的更新")
    if sum(u.size or 0 for u in external) * 2 > shutil.disk_usage(directory).free:
        raise OSError("临时空间不足，请减少一次更新的应用数量")
    records = []
    for i, item in enumerate(external, 1):
        if stop.is_set():
            raise Stopped("已取消")
        message = f"正在下载 {item.target.package}（{i}/{len(external)}）"
        progress(message, None)
        path = directory / f"update-{i}.deb"
        try:
            records.append(_fetch(item, path, client or Client(stop, timeout=1800),
                                  lambda percent: progress(message, percent)))
        except BaseException:
            path.unlink(missing_ok=True)
            for record in records:
                record.path.unlink(missing_ok=True)
            raise
    return tuple(records)
