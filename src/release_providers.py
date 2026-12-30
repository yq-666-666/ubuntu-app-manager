"""独立更新渠道只描述公开的下载候选，不执行厂商的更新程序。"""
from __future__ import annotations

import base64
import json
import platform
import re
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urljoin, urlsplit

from dataclasses import dataclass

from release_http import HttpError, allowed, host
from release_sources import _track


@dataclass(frozen=True)
class Asset:
    url: str
    domains: tuple[str, ...]
    checksum: str = ""
    size: int | None = None
    referer: str = ""
    version_hint: str = ""


_GITHUB = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
_ARCH = {
    "amd64": ("x86_64", "x86-64", "amd64", "x64"),
    "arm64": ("aarch64", "arm64", "armv8"),
    "armhf": ("armhf", "armv7l", "armv7"),
    "i386": ("x86", "i386", "i686", "ia32"),
    "loong64": ("loong64", "loongarch64", "loongarch"),
    "mips64el": ("mips64el",), "riscv64": ("riscv64",), "ppc64el": ("ppc64el",),
}


def _hint(text):
    tag = str(text).strip()
    return tag if re.fullmatch(r"[a-zA-Z0-9.~_+-]{1,100}", tag) else ""


def _digest(value):
    """解析发布者提供的校验值。不能静默忽略损坏的校验值。"""
    if not value:
        return ""
    algorithm, _, digest = str(value).partition(":")
    if algorithm == "sha512" and not re.fullmatch(r"[0-9a-fA-F]{128}", digest):
        try:
            digest = base64.b64decode(digest, validate=True).hex()
        except ValueError:
            raise OSError("发布者提供的校验值格式异常") from None
    if (not re.fullmatch(r"[0-9a-fA-F]+", digest)
            or len(digest) != {"sha256": 64, "sha512": 128, "md5": 32}.get(algorithm)):
        raise OSError("发布者提供的校验值格式异常")
    return algorithm + ":" + digest.lower()


def _asset(url, domains, checksum="", size=None, referer="", version=""):
    if not allowed(host(url), domains):
        raise OSError("安装包地址不属于确认的发布渠道")
    if size is not None and (type(size) is not int or not 192 <= size <= 2 * 1024**3):
        raise OSError("清单中的安装包大小异常")
    return Asset(url, domains, _digest(checksum), size, referer, _hint(version))


def _deb(url):
    return isinstance(url, str) and urlsplit(url).path.lower().endswith(".deb")


def _priority(name, app, source, os_release):
    name = unquote(name).lower()
    if re.search(r"(?:^|[-_.])(dbgsym|dbg|debug|symbols|source|server|devel)(?:[-_.]|$)", name):
        return None
    track = _track(name)
    if track != "stable" and track != source.track:
        return None
    if ("legacy" in name) != (source.flavor == "legacy"):
        return None
    arch = next((key for key, tags in _ARCH.items()
                 if any(re.search(r"(?<![a-z0-9])" + tag + r"(?![a-z0-9])", name) for tag in tags)), "")
    if arch and arch != app.arch and app.arch != "all":
        return None
    if re.search(r"(?<![a-z0-9])(debian|deepin|kylin|uos|mint|kali|de[0-9]{2})(?![a-z])", name):
        return None
    distro = re.search(r"(?:ubuntu|ubu)[-_.]?(\d{2})(?:[._]?(\d{2}))?", name)
    if distro:
        version = os_release.get("VERSION_ID", "")
        if version != ".".join(g for g in distro.groups() if g) and not (
                not distro[2] and version.startswith(distro[1] + ".")):
            return None
    codename = re.search(r"\b(focal|jammy|noble|oracular|plucky|questing|resolute)\b", name.replace("_", "-"))
    if codename and codename[1] != os_release.get("VERSION_CODENAME"):
        return None
    package = re.sub("[^a-z0-9]", "", app.target.package.split(":")[0])
    match = package in re.sub("[^a-z0-9]", "", name)
    return (bool(distro or codename), bool(arch), match, "ubuntu" in name)


def _github_html(source, client):
    """公共 API 达到匿名限额时，读取同一仓库的公开发布页。"""
    project = urlsplit(source.url).path
    if source.track == "stable":
        _, location = client.document(source.url + "/releases/latest", ("github.com",))
        paths = [urlsplit(location).path]
    else:
        text, _ = client.document(source.page, ("github.com",))
        paths = re.findall(r'href="(/[^"?]+/releases/tag/[^"?]+)"', text)
    tag = ""
    prefix = project + "/releases/tag/"
    for path in paths:
        if path.startswith(prefix) and _track(path[len(prefix):]) == source.track:
            tag = path[len(prefix):]
            break
    if not tag or not re.fullmatch(r"[\w.%+-]+", tag):
        return []
    text, _ = client.document(source.url + "/releases/expanded_assets/" + tag, ("github.com",))
    result = []
    for part in text.split("</li>"):
        href = re.search(r'href="([^"]+\.deb)"', part)
        if not href or not href[1].startswith(project + "/releases/download/" + tag + "/"):
            continue
        checksum = re.search(r"sha256:[a-fA-F0-9]{64}", part)
        result.append(_asset("https://github.com" + href[1], _GITHUB,
                             checksum[0] if checksum else "", version=tag))
    return result


def _github(source, client):
    path = urlsplit(source.url).path
    url = "https://api.github.com/repos" + path + "/releases"
    url += "/latest" if source.track == "stable" else "?per_page=12"
    try:
        data = client.json(url, ("api.github.com",))
    except HttpError as exc:
        if exc.status not in (403, 404, 429, 500, 502, 503):
            raise
        return _github_html(source, client)
    for info in data if isinstance(data, list) else [data]:
        tag = info["tag_name"]
        if (info.get("draft") or _track(tag) != source.track
                or (source.track == "stable" and info.get("prerelease"))):
            continue
        assets = []
        for entry in info["assets"]:
            url = entry["browser_download_url"]
            if (_deb(url) and host(url) == "github.com" and urlsplit(url).path.lower().startswith(
                    path.lower() + "/releases/download/")):
                assets.append(_asset(url, _GITHUB, entry.get("digest"), entry.get("size"), version=tag))
        if assets:
            return assets
    return []


def _gitlab(source, client):
    project = quote(urlsplit(source.url).path.strip("/"), safe="")
    url = "https://gitlab.com/api/v4/projects/" + project + "/releases"
    url += "/permalink/latest" if source.track == "stable" else "?per_page=12"
    data = client.json(url, ("gitlab.com",))
    for info in data if isinstance(data, list) else [data]:
        tag = info["tag_name"]
        if info.get("upcoming_release") or _track(tag) != source.track:
            continue
        assets = []
        for row in info["assets"]["links"]:
            link = row.get("direct_asset_url") or row.get("url")
            if _deb(link) and host(link) == "gitlab.com" and link.startswith(source.url + "/"):
                assets.append(_asset(link, ("gitlab.com", "storage.googleapis.com"), version=tag))
        if assets:
            return assets
    return []


def _yaml_fields(text):
    # 仅接受 Electron 发布清单里的普通标量和 files 列表。不加载 YAML 对象、引用或标签。
    root, rows, current = {}, [], None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if not line[0].isspace() and not line.startswith("-"):
            current = None
        if line.lstrip().startswith("- "):
            current = {}
            rows.append(current)
            line = line.lstrip()[2:]
        if current is None and line[0].isspace():
            continue
        key, sep, value = line.strip().partition(":")
        if sep and key in ("version", "url", "path", "sha256", "sha512", "size"):
            value = value.strip().strip("'\"")
            (current if current is not None else root)[key] = value
    if rows:
        root["files"] = rows
    return root


def _feed(source, client):
    domains = (host(source.url),)
    text, final = client.document(source.url, domains, limit=512 * 1024)
    data = json.loads(text) if text.lstrip().startswith("{") else _yaml_fields(text)
    result = []
    for row in data.get("files") or [data]:
        path = row.get("url") or row.get("path")
        if not _deb(path):
            continue
        url = urljoin(final, path)
        if not allowed(host(url), domains):
            continue
        digest = next((alg + ":" + row[alg] for alg in ("sha512", "sha256") if row.get(alg)), "")
        result.append(_asset(url, domains, digest, int(row["size"]) if "size" in row else None,
                             version=data.get("version", "")))
    return result


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (link := dict(attrs).get("href")):
            self.links.append(link)


def _page(source, client, domains=None):
    domains = domains or (host(source.url).removeprefix("www."),)
    pages, assets = [source.url], []
    for url in pages:
        text, final = client.document(url, domains)
        parser = _Links()
        parser.feed(text)
        for href in parser.links:
            link = urljoin(final, href)
            try:
                if not allowed(host(link), domains):
                    continue
            except ValueError:
                continue
            if _deb(link):
                assets.append(_asset(link, domains, referer=source.url))
            elif (len(pages) < 3 and link not in pages and not urlsplit(link).query
                  and re.search(r"/(?:downloads?|releases?|linux)(?:/linux)?/?$", urlsplit(link).path, re.I)):
                pages.append(link)
        if assets:
            break
    return list(dict.fromkeys(assets))


def candidates(app, source, client):
    if source.kind == "direct":
        domains = _GITHUB if host(source.url) == "github.com" else (host(source.url),)
        return [_asset(source.url, domains)]
    if source.kind == "github":
        assets = _github(source, client)
    elif source.kind == "gitlab":
        assets = _gitlab(source, client)
    elif source.kind == "feed":
        assets = _feed(source, client)
    elif source.kind == "page":
        assets = _page(source, client)
    else:
        from release_vendors import vendor_assets
        assets = vendor_assets(app, source, client)
    try:
        distro = platform.freedesktop_os_release()
    except OSError:
        distro = {}
    eligible = {}
    for asset in assets:
        name = urlsplit(asset.url).path.rsplit("/", 1)[-1]
        key = _priority(name, app, source, distro)
        if key is not None:
            eligible[asset] = key
    return sorted(eligible, key=eligible.get, reverse=True)
