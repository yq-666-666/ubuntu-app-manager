"""应用管家自身的 GitHub Release 版本检查与本地 24 小时缓存。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from gi.repository import GLib

from app_info import PROJECT_URL, VERSION
from release_http import Client, HttpError, allowed, host

_CACHE_TTL_SECONDS = 24 * 3600
_MAX_CACHE_BYTES = 256 * 1024
_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")
_GITHUB_DOMAINS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")


@dataclass(frozen=True)
class SelfRelease:
    version: str
    tag: str
    release_url: str
    deb_url: str = ""
    deb_name: str = ""
    deb_size: int | None = None
    notes: str = ""
    published_at: str = ""


@dataclass(frozen=True)
class SelfUpdateResult:
    current: str
    latest: SelfRelease | None = None
    has_update: bool = False
    dismissed: bool = False
    from_cache: bool = False
    error: str = ""


def parse_version(text: str) -> tuple[int, int, int] | None:
    """将 v2.10.0 / 2.10.0-1 解析为可比较的三元组；预发布版不视作正式版。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    # 排除 alpha/beta/rc/nightly/dev 预发布标记，允许 Debian 修订号如 2.10.0-1
    if re.search(r"(?:^|[-~+.])(alpha|beta|rc|nightly|preview|dev)(?:[.\d~-]|$)", raw, re.I):
        return None
    m = _VERSION_RE.fullmatch(raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer(latest: str, current: str = VERSION) -> bool:
    lv = parse_version(latest)
    cv = parse_version(current)
    return bool(lv and cv and lv > cv)


def _repo_path(project_url: str = PROJECT_URL) -> str:
    parts = urlsplit(project_url.rstrip("/"))
    if parts.scheme != "https" or parts.netloc != "github.com":
        raise ValueError("仅支持 GitHub 仓库地址")
    repo = parts.path.strip("/")
    tokens = repo.split("/")
    if len(tokens) != 2 or any(not re.fullmatch(r"[\w.-]+", t) for t in tokens):
        raise ValueError("GitHub 仓库路径格式不正确")
    return "/" + repo


def cache_path(path: Path | None = None) -> Path:
    return path or Path(GLib.get_user_cache_dir()) / "ubuntu-app-manager" / "self-update.json"


def _read_cache(path: Path) -> dict:
    try:
        st = path.lstat()
        if path.is_symlink() or st.st_size > _MAX_CACHE_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _write_cache(path: Path, data: dict) -> None:
    try:
        if path.is_symlink():
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            temp_path = Path(tmp.name)
            try:
                json.dump(data, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, path)
            finally:
                temp_path.unlink(missing_ok=True)
    except OSError:
        pass


def _release_from_dict(raw: object) -> SelfRelease | None:
    if not isinstance(raw, dict):
        return None
    version = str(raw.get("version") or "").strip()
    tag = str(raw.get("tag") or "").strip()
    release_url = str(raw.get("release_url") or "").strip()
    if not version or not parse_version(version) or not release_url:
        return None
    try:
        if not allowed(host(release_url), ("github.com",)):
            return None
    except ValueError:
        return None
    deb_url = str(raw.get("deb_url") or "").strip()
    if deb_url:
        try:
            if not allowed(host(deb_url), _GITHUB_DOMAINS):
                deb_url = ""
        except ValueError:
            deb_url = ""
    deb_size = raw.get("deb_size")
    if type(deb_size) is not int or deb_size < 0:
        deb_size = None
    return SelfRelease(
        version=version,
        tag=tag or f"v{version}",
        release_url=release_url,
        deb_url=deb_url,
        deb_name=str(raw.get("deb_name") or ""),
        deb_size=deb_size,
        notes=str(raw.get("notes") or "")[:4000],
        published_at=str(raw.get("published_at") or ""),
    )


def _release_to_dict(rel: SelfRelease) -> dict:
    return {
        "version": rel.version,
        "tag": rel.tag,
        "release_url": rel.release_url,
        "deb_url": rel.deb_url,
        "deb_name": rel.deb_name,
        "deb_size": rel.deb_size,
        "notes": rel.notes,
        "published_at": rel.published_at,
    }


def _fetch_via_html(repo_path: str, client: Client) -> SelfRelease | None:
    base = "https://github.com" + repo_path
    _, location = client.document(base + "/releases/latest", ("github.com",))
    loc_path = urlsplit(location).path
    prefix = repo_path + "/releases/tag/"
    if not loc_path.startswith(prefix):
        return None
    tag = loc_path[len(prefix):].strip("/")
    parsed = parse_version(tag)
    if not parsed:
        return None
    version = ".".join(str(x) for x in parsed)
    deb_url = ""
    deb_name = ""
    try:
        expanded, _ = client.document(base + "/releases/expanded_assets/" + tag, ("github.com",))
        m = re.search(r'href="([^"]+/releases/download/[^"]+\.deb)"', expanded)
        if m:
            candidate = "https://github.com" + m.group(1)
            if allowed(host(candidate), _GITHUB_DOMAINS):
                deb_url = candidate
                deb_name = candidate.rsplit("/", 1)[-1]
    except OSError:
        pass
    return SelfRelease(
        version=version,
        tag=tag,
        release_url=f"{base}/releases/tag/{tag}",
        deb_url=deb_url,
        deb_name=deb_name,
    )


def fetch_latest_release(
    *,
    project_url: str = PROJECT_URL,
    client: Client | None = None,
) -> SelfRelease | None:
    """从 GitHub Releases 读取最新正式版信息（API 限流时自动回退公开页面）。"""
    repo_path = _repo_path(project_url)
    http = client or Client(timeout=12)
    api_url = "https://api.github.com/repos" + repo_path + "/releases/latest"
    try:
        data = http.json(api_url, ("api.github.com",))
    except HttpError as exc:
        if exc.status == 404:
            return None
        if exc.status in (403, 429, 500, 502, 503):
            return _fetch_via_html(repo_path, http)
        raise

    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "").strip()
    parsed = parse_version(tag)
    if not parsed:
        return None
    version = ".".join(str(x) for x in parsed)
    html_url = str(data.get("html_url") or f"https://github.com{repo_path}/releases/tag/{tag}")
    if not allowed(host(html_url), ("github.com",)):
        html_url = f"https://github.com{repo_path}/releases/tag/{tag}"

    deb_url = ""
    deb_name = ""
    deb_size = None
    for asset in data.get("assets") or ():
        if not isinstance(asset, dict):
            continue
        url = str(asset.get("browser_download_url") or "")
        name = str(asset.get("name") or "")
        if name.lower().endswith(".deb") and url:
            try:
                if allowed(host(url), _GITHUB_DOMAINS):
                    deb_url = url
                    deb_name = name
                    size = asset.get("size")
                    deb_size = size if type(size) is int and size > 0 else None
                    break
            except ValueError:
                continue

    body = str(data.get("body") or "").strip()[:4000]
    published = str(data.get("published_at") or "").strip()
    return SelfRelease(
        version=version,
        tag=tag,
        release_url=html_url,
        deb_url=deb_url,
        deb_name=deb_name,
        deb_size=deb_size,
        notes=body,
        published_at=published,
    )


def dismiss_version(version: str, *, path: Path | None = None) -> None:
    target = cache_path(path)
    data = _read_cache(target)
    data["dismissed_version"] = version.strip()
    _write_cache(target, data)


def check_for_update(
    *,
    force: bool = False,
    current_version: str = VERSION,
    project_url: str = PROJECT_URL,
    path: Path | None = None,
    client: Client | None = None,
    now: float | None = None,
) -> SelfUpdateResult:
    """检查应用管家是否有 GitHub 新版本；默认 24 小时内复用本地缓存。"""
    target = cache_path(path)
    ts = time.time() if now is None else now
    cached = _read_cache(target)
    dismissed_ver = str(cached.get("dismissed_version") or "").strip()
    checked_at = cached.get("checked_at")

    if not force and isinstance(checked_at, (int, float)) and 0 <= ts - checked_at < _CACHE_TTL_SECONDS:
        rel = _release_from_dict(cached.get("release"))
        newer = bool(rel and is_newer(rel.version, current_version))
        return SelfUpdateResult(
            current=current_version,
            latest=rel,
            has_update=newer,
            dismissed=bool(newer and rel and dismissed_ver == rel.version),
            from_cache=True,
        )

    try:
        rel = fetch_latest_release(project_url=project_url, client=client)
    except OSError as exc:
        return SelfUpdateResult(current=current_version, error=str(exc) or type(exc).__name__)

    new_cache = {
        "checked_at": ts,
        "dismissed_version": dismissed_ver,
        "release": _release_to_dict(rel) if rel else None,
    }
    _write_cache(target, new_cache)
    newer = bool(rel and is_newer(rel.version, current_version))
    return SelfUpdateResult(
        current=current_version,
        latest=rel,
        has_update=newer,
        dismissed=bool(newer and rel and dismissed_ver == rel.version),
        from_cache=False,
    )


def is_deb_installation(module_file: Path | None = None) -> bool:
    """判断当前运行的是系统 DEB 安装版还是用户目录/源码安装版。"""
    loc = (module_file or Path(__file__)).resolve()
    return loc.is_relative_to(Path("/usr/share/ubuntu-app-manager"))
