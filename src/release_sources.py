"""从本机已安装的 DEB 及用户指定地址发现独立更新渠道，不执行包内脚本。"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from gi.repository import GLib

from apt_updates import _PACKAGE, _cache
from release_http import host
from update_model import UpdateTarget


@dataclass(frozen=True)
class Installed:
    target: UpdateTarget
    version: str
    arch: str
    homepage: str = ""
    held: bool = False
    vcs: str = ""


@dataclass(frozen=True)
class Source:
    kind: str
    url: str
    track: str = "stable"
    flavor: str = ""
    manual: bool = False

    @property
    def label(self):
        label = {"github": "GitHub", "gitlab": "GitLab", "feed": "发布清单",
                 "direct": "DEB 直链", "page": "下载页", "disabled": "已关闭",
                 "unknown": "待设置"}.get(self.kind, "官网")
        return label if self.track == "stable" else f"{label} · {self.track}"

    @property
    def page(self):
        if self.kind in ("github", "gitlab"):
            return self.url + ("/releases" if self.kind == "github" else "/-/releases")
        if self.kind in ("direct", "feed"):
            return "https://" + host(self.url) + "/"
        return self.url


# 缺少上游地址的软件补充公开的发布入口。通用识别、版本校验和安装不依赖此表。
_HINTS = {
    "cc-switch": ("github", "https://github.com/farion1231/cc-switch"),
    "clash-verge": ("github", "https://github.com/clash-verge-rev/clash-verge-rev"),
    "cockpit-tools": ("github", "https://github.com/jlcodes99/cockpit-tools"),
    "flclash": ("github", "https://github.com/concord-net/FlClash"),
    "bytedance-feishu-stable": ("feishu", "https://www.feishu.cn/download"),
    "linuxqq": ("qq", "https://im.qq.com/index/#/linux"),
    "trae-cn": ("trae", "https://www.trae.cn/download"),
    "wechat": ("wechat", "https://linux.weixin.qq.com/"),
    "wemeet": ("meeting", "https://meeting.tencent.com/download/"),
    "workbuddy": ("workbuddy", "https://www.workbuddy.cn/download"),
    # 该包自带的 GitHub 仓库不公开，官网另有 Linux 下载入口。
    "roxybrowser": ("roxy", "https://roxybrowser.com/download/"),
}
_TRACKS = ("stable", "nightly", "beta", "alpha", "preview", "rc", "dev")


def preferences_path():
    return Path(GLib.get_user_config_dir()) / "ubuntu-app-manager/release-sources.json"


def read_choices(path=None):
    path = path or preferences_path()
    try:
        if path.lstat().st_size > 1024 * 1024 or path.is_symlink():
            raise OSError("更新渠道配置文件无效")
        choices = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as exc:
        raise OSError("更新渠道配置无法读取，已暂停独立更新") from exc
    if not isinstance(choices, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                 for k, v in choices.items()):
        raise OSError("更新渠道格式不正确")
    return choices


def save_choice(package, value, path=None):
    """空值恢复自动识别，off 表示仅使用系统源。保存地址时不保留授权参数。"""
    if not _PACKAGE.fullmatch(package):
        raise ValueError("软件包名无效")
    value = value.strip()
    if value not in ("", "off"):
        custom_source(value)
    path = path or preferences_path()
    choices = read_choices(path)
    if value:
        choices[package] = value
    else:
        choices.pop(package, None)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        try:
            json.dump(choices, f, ensure_ascii=False, indent=2)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def _project(url):
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in ("github.com", "gitlab.com"):
        return ""
    path = parts.path.strip("/")
    if parts.netloc == "gitlab.com":
        path = path.split("/-/")[0]
    else:
        path = path.split("/releases")[0] if "/releases/" in path or path.endswith("/releases") else path
    path = path.removesuffix(".git")
    tokens = path.split("/")
    if (len(tokens) < 2 or (parts.netloc == "github.com" and len(tokens) != 2)
            or any(not re.fullmatch(r"[\w-][\w.-]{0,119}", token, re.ASCII) for token in tokens)):
        return ""
    return "https://" + parts.netloc + "/" + path


def custom_source(value, track="stable"):
    name = host(value)
    parsed = urlsplit(value)
    if parsed.query or parsed.fragment:
        raise ValueError("请填写不带临时令牌、查询参数和片段的长期地址")
    path = parsed.path.lower()
    if path.endswith(".deb"):
        return Source("direct", value, track, manual=True)
    if path.endswith((".yml", ".yaml", ".json")):
        return Source("feed", value, track, manual=True)
    if name in ("github.com", "gitlab.com"):
        project = _project(value)
        if not project:
            raise ValueError("请填写完整的项目地址，例如 https://github.com/owner/project")
        return Source(name.split(".")[0], project, track, manual=True)
    return Source("page", value, track, manual=True)


def installed_packages(targets):
    packages = {}
    with _cache() as (cache, api):
        for t in targets:
            if (t.source != "apt" or t.scope or not _PACKAGE.fullmatch(t.package)
                    or t.package not in cache):
                continue
            pkg = cache[t.package]
            if not pkg.installed or pkg._pkg.current_state != api.CURSTATE_INSTALLED:
                continue
            # 系统源恢复时自动让回 APT，不与本地包更新竞争。
            if any(v.downloadable and any(o.trusted for o in v.origins) for v in pkg.versions):
                continue
            v = pkg.installed
            packages[t] = Installed(t, v.version, v.architecture, v.homepage or "",
                                    pkg._pkg.selected_state == api.SELSTATE_HOLD,
                                    v.record.get("Vcs-Browser", "") or v.record.get("Vcs-Git", "").split(" ")[0])
    return packages


def metadata_files(app):
    package = app.target.package.split(":")[0]
    for ident in (package + ":" + app.arch, package):
        listing = Path("/var/lib/dpkg/info") / (ident + ".list")
        if not listing.is_file():
            continue
        with listing.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.rstrip().endswith(("/app-update.yml", "/app-update.yaml", ".metainfo.xml",
                                                ".appdata.xml", "/copyright")):
                    continue
                path = Path(line.rstrip("\n"))
                if ".." in path.parts or not path.is_relative_to("/opt") and not path.is_relative_to("/usr"):
                    continue
                try:
                    st = path.lstat()
                    if (stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022
                            and path.resolve() == path):
                        yield path
                except OSError:
                    continue
        return


def _track(version):
    match = re.search(r"(?:^|[-~+.])(nightly|beta|alpha|preview|rc|dev)(?:[.\d~-]|$)", version, re.I)
    return match[1].lower() if match else "stable"


def _electron(text, track, arch):
    # app-update.yml 的顶层标量。忽略嵌套配置、标记、别名和脚本。
    cfg = dict(re.findall(r"""(?m)^(provider|owner|repo|channel|url):[ \t]*['"]?([\w./:+~-]+)['"]?[ \t]*$""", text))
    channel = cfg.get("channel", "")
    if channel in _TRACKS[1:]:
        track = channel
    if cfg.get("provider") == "github" and cfg.get("repo") and cfg.get("owner"):
        url = _project(f"https://github.com/{cfg['owner']}/{cfg['repo']}")
        if url:
            return Source("github", url, track, "legacy" if "legacy" in channel.lower() else "")
    if cfg.get("provider") == "generic" and cfg.get("url"):
        url = cfg["url"].rstrip("/")
        host(url)
        if not url.endswith((".yml", ".yaml", ".json")):
            if channel and not re.fullmatch(r"[\w.-]+", channel):
                return None
            flavor = "" if arch == "amd64" else "-" + arch
            url += f"/{channel or ('latest' if track == 'stable' else track)}-linux{flavor}.yml"
        return Source("feed", url, track)
    return None


def discover_source(app, files=None, choice=""):
    track = _track(app.version)
    if choice == "off":
        return Source("disabled", "")
    if choice:
        return custom_source(choice, track)
    name = app.target.package.split(":")[0]
    if name in _HINTS and _HINTS[name][0] != "github":
        return Source(*_HINTS[name], track)
    websites = [app.homepage, app.vcs]
    for path in metadata_files(app) if files is None else files:
        try:
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 512 * 1024:
                continue
            text = path.read_text(encoding="utf-8")
            if path.name in ("app-update.yml", "app-update.yaml"):
                if source := _electron(text, track, app.arch):
                    return source
            elif path.name.endswith((".metainfo.xml", ".appdata.xml")) and "<!DOCTYPE" not in text:
                websites.extend(u.text for u in ET.fromstring(text).iter("url")
                                if u.get("type") in ("vcs-browser", "homepage", "download") and u.text)
            elif path.name == "copyright" and (m := re.search(r"(?im)^Source:\s*(https://\S+)", text)):
                websites.append(m[1])
        except (ValueError, OSError, ET.ParseError):
            continue
    for url in websites:
        if project := _project(url):
            return Source(host(project).split(".")[0], project, track)
    if name in _HINTS:
        return Source(*_HINTS[name], track)
    for url in websites:
        try:
            host(url)
            parts = urlsplit(url)
            site = urlunsplit(("https", parts.netloc, parts.path, "", ""))
            if parts.path.lower().endswith(".deb"):
                return Source("direct", site, track)
            return Source("page", site, track)
        except ValueError:
            continue
    return Source("unknown", "", track)
