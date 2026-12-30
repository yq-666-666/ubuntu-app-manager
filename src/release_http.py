"""独立更新使用无 Cookie 的 HTTPS。限制响应、跳转、时间和目标地址。"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from urllib.parse import quote, urljoin, urlsplit

from app_info import VERSION

MAX_DEB = 2 * 1024 ** 3
MAX_INDEX = 3 * 1024 ** 2
_HOSTNAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_FAKE_DNS = ipaddress.ip_network("198.18.0.0/15")
_SSL_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None


def _default_ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


class Stopped(OSError):
    pass


class HttpError(OSError):
    def __init__(self, status, host, path=''):
        super().__init__(f"{host} 返回 HTTP {status}")
        self.status = status
        self.download_name = path.rsplit("/", 1)[-1]


def host(url):
    """只接受公开的 HTTPS 域名，拒绝凭据、字面 IP、控制符和本机服务。"""
    try:
        parsed = urlsplit(url)
        name = parsed.hostname or ""
        ok = (url.lower().startswith("https://") and parsed.port in (None, 443)
              and parsed.netloc.lower() in (name, name + ":443")
              and _HOSTNAME.fullmatch(name) and not name.endswith((".local", ".localhost", ".internal", ".lan"))
              and len(url) < 8192 and not re.search(r"[\x00-\x20\x7f\\]", url))
    except (TypeError, ValueError, UnicodeError, AttributeError):
        ok = False
    if not ok:
        raise ValueError("请使用公开的 HTTPS 地址，不要包含账号、端口或空格")
    return name


def allowed(name, domains):
    return any(name == d or name.endswith("." + d) for d in domains)


def _connect(address, timeout, source_address=None):
    # 只连接本次检查过的解析结果。桌面代理常将公开域名映射到 198.18/15，
    # 该范围仅允许通过域名访问，仍由 TLS 验证原始服务器身份。
    name, port = address
    remaining = time.monotonic() + timeout
    for family, kind, proto, _, dest in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(dest[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (not ip.is_global and ip not in _FAKE_DNS) or ip.is_multicast:
            raise OSError("已拒绝本地或私有网络地址")
        if remaining < time.monotonic():
            break
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(max(.1, remaining - time.monotonic()))
            sock.connect(dest)
            return sock
        except OSError:
            sock.close()
    raise OSError(f"无法连接 {name}")


class Client:
    def __init__(self, stop=None, *, timeout=24):
        self.stop = stop or threading.Event()
        self.deadline = time.monotonic() + timeout
        self.context = _default_ssl_context()

    def check(self):
        if self.stop.is_set():
            raise Stopped("已取消")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("连接超时，请稍后重试")

    @contextmanager
    def open(self, url, domains, *, partial=False, referer=""):
        for _ in range(6):
            self.check()
            name = host(url)
            if not allowed(name, domains):
                raise OSError(f"下载跳转到了未确认的域名 {name}，请核对官网")
            conn = http.client.HTTPSConnection(name, timeout=min(9, max(1, self.deadline-time.monotonic())),
                                               context=self.context)
            conn._create_connection = _connect
            parts = urlsplit(url)
            path = quote(parts.path or "/", safe="/%:;+,-._~=@!$&'()*")
            if parts.query:
                path += "?" + quote(parts.query, safe="/%:;+,-._~=@!$&'()*?")
            headers = {"User-Agent": f"Ubuntu-App-Manager/{VERSION} (Linux; release-check)",
                       "Accept-Encoding": "identity", "Accept": "*/*", "Connection": "close"}
            if referer:
                headers["Referer"] = "https://" + host(referer) + "/"
            if partial:
                headers["Range"] = "bytes=0-3145727"
            try:
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                with response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.getheader("Location")
                        if not location:
                            raise OSError("服务器未提供跳转地址")
                        url = urljoin(url, location)
                        continue
                    if response.status != 200 and not (partial and response.status == 206):
                        raise HttpError(response.status, name, parts.path)
                    if response.getheader("Content-Encoding", "identity").lower() != "identity":
                        raise OSError("服务器返回了不支持的压缩格式")
                    yield response, url
                    return
            except ssl.SSLError as exc:
                raise OSError(f"无法验证 {name} 的 HTTPS 连接") from exc
            except (TimeoutError, socket.gaierror, http.client.HTTPException, ConnectionError) as exc:
                raise OSError(f"未能完整读取 {name}，请检查网络") from exc
            finally:
                conn.close()
        raise OSError("下载跳转过多")

    def read(self, response, size):
        result = bytearray()
        while len(result) < size:
            self.check()
            chunk = response.read(min(size - len(result), 65536))
            if not chunk:
                break
            result.extend(chunk)
        return bytes(result)

    def document(self, url, domains, *, limit=MAX_INDEX, referer=""):
        with self.open(url, domains, referer=referer) as (res, final):
            payload = self.read(res, limit + 1)
            if len(payload) > limit:
                raise OSError("发布信息超过大小限制")
            return payload.decode("utf-8-sig"), final

    def json(self, url, domains, *, referer=""):
        return json.loads(self.document(url, domains, referer=referer)[0])
