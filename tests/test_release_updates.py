"""使用临时生成的陌生 DEB 验证发现、联网检查、下载和失败分支。"""
import hashlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from release_http import Client, HttpError, Stopped, host, allowed
from release_sources import Installed, Source
from update_model import UpdateTarget
import release_updates as releases


def make_deb(path, name="example-editor", version="2.0-1", arch="amd64"):
    root = path / f"{name}-{arch}"
    control = root / "DEBIAN"
    control.mkdir(parents=True, exist_ok=True)
    control.chmod(0o755)
    (control / "control").write_text(f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\n"
                                     "Maintainer: Example <example@example.org>\nDescription: Test\n")
    data = root / "usr/share" / name
    data.mkdir(parents=True, exist_ok=True)
    (data / "random").write_bytes(os.urandom(35000))
    out = path / f"{name}-{arch}.deb"
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", root, out],
                   check=True, capture_output=True)
    return out.read_bytes()


class Response(io.BytesIO):
    status = 200

    def getheader(self, key, default=None):
        if key.lower() == "content-length":
            return str(self.getbuffer().nbytes)
        return default


class Server(Client):
    def __init__(self, files):
        self.files, self.requests, self.reads = files, [], {}
        self.stop = threading.Event()

    def check(self):
        if self.stop.is_set():
            raise Stopped("已取消")

    @contextmanager
    def open(self, url, domains, *, partial=False, referer=""):
        self.check()
        if not allowed(host(url), domains):
            raise OSError("未确认的地址")
        self.requests.append((url, partial))
        data = self.files[url]
        if isinstance(data, Exception):
            raise data
        payload = data if isinstance(data, bytes) else json.dumps(data).encode()
        with Response(payload) as res:
            yield res, url
            self.reads[url] = res.tell()


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.app = Installed(UpdateTarget("apt", "example-editor"), "1.0-5", "amd64")
        self.deb = make_deb(self.folder)
        self.url = "https://dl.example.org/stable/example.deb"
        self.client = Server({self.url: self.deb})
        self.source = Source("direct", self.url, manual=True)

    def check(self):
        return releases.check_one(self.app, self.source, self.client)

    def test_dpkg_receives_only_the_header_with_a_known_input_size(self):
        # dpkg-deb 1.23 checks fstat(0).st_size before reading an archive on stdin.
        data = releases._header(self.client, Response(self.deb))
        real_run = subprocess.run
        streams = []

        def check_size(cmd, **kwargs):
            stream = kwargs.get("stdin")
            self.assertIsNotNone(stream)
            self.assertEqual(os.fstat(stream.fileno()).st_size, len(data))
            self.assertEqual(stream.tell(), 0)
            streams.append(stream)
            return real_run(cmd, **kwargs)

        with patch.object(releases.subprocess, "run", side_effect=check_size):
            self.assertEqual(releases._control(data), ["example-editor", "2.0-1", "amd64"])
        self.assertEqual(len(streams), 1)
        self.assertTrue(streams[0].closed)

    def test_direct_deb_checks_only_control_and_uses_dpkg_version(self):
        status = self.check()
        self.assertEqual((status.state, status.update.available, status.update.size),
                         ("update", "2.0-1", len(self.deb)))
        self.assertLess(self.client.reads[self.url], len(self.deb) // 4)
        self.assertEqual(self.client.requests, [(self.url, True)])
        self.app = replace(self.app, version="2.0-1")
        self.assertEqual(self.check().state, "current")
        self.app = replace(self.app, version="1:1.0")
        self.assertEqual(self.check().state, "ahead")

    def test_github_selects_native_distro_build_rejects_beta_and_checks_hash(self):
        self.source = Source("github", "https://github.com/example/editor")
        url = self.source.url + "/releases/download/v2/editor_ubuntu22.04_amd64.deb"
        sha = "sha256:" + hashlib.sha256(self.deb).hexdigest()
        api = "https://api.github.com/repos/example/editor/releases/latest"
        self.client.files[api] = {"tag_name": "v2.0", "assets": [
            {"browser_download_url": url.replace("amd64", "arm64")},
            {"browser_download_url": url.replace("22.04", "24.04")},
            {"browser_download_url": url, "size": len(self.deb), "digest": sha},
        ]}
        self.client.files[url] = self.deb
        with patch("release_providers.platform.freedesktop_os_release", return_value={"VERSION_ID": "22.04"}):
            status = self.check()
        self.assertEqual((status.state, status.update.version_id), ("update", sha))
        self.assertEqual(self.client.requests, [(api, False), (url, True)])
        self.client.files[api]["prerelease"] = True
        self.assertIsNone(self.check().update)

    def test_gitlab_release_link_is_an_independent_channel(self):
        self.source = Source("gitlab", "https://gitlab.com/example/tools/editor")
        api = "https://gitlab.com/api/v4/projects/example%2Ftools%2Feditor/releases/permalink/latest"
        download = self.source.url + "/-/releases/2/downloads/editor_amd64.deb"
        self.client.files[api] = {"tag_name": "2.0", "assets": {"links": [{"direct_asset_url": download}]}}
        self.client.files[download] = self.deb
        self.assertEqual(self.check().state, "update")

    def test_electron_manifest_uses_relative_url_and_base64_sha512(self):
        import base64
        self.source = Source("feed", "https://dl.example.org/stable/latest-linux.yml")
        digest = hashlib.sha512(self.deb).digest()
        self.client.files[self.source.url] = (
            "version: 2.0\nfiles:\n  - url: example.deb\n    sha512: "
            + base64.b64encode(digest).decode() + "\n    size: " + str(len(self.deb))).encode()
        self.assertEqual(self.check().update.version_id, "sha512:" + digest.hex())

    def test_static_download_page_never_follows_third_party_ads(self):
        self.source = Source("page", "https://dl.example.org/download")
        self.client.files[self.source.url] = (
            '<a href="https://ads.example.org/anything.deb">广告</a>'
            '<a href="/stable/example.deb">Linux</a>').encode()
        self.assertEqual(self.check().state, "update")
        self.assertEqual(self.client.requests[-1], (self.url, True))

    def test_rejects_wrong_arch_name_and_channel_and_invalid_headers(self):
        for data in (make_deb(self.folder, "another-app"), make_deb(self.folder, arch="arm64"),
                     make_deb(self.folder, version="2.0~nightly.1"), b"error" * 512, self.deb[:155]):
            self.client.files[self.url] = data
            self.assertEqual(self.check().state, "failed")
        self.app = replace(self.app, held=True)
        self.client.files[self.url] = self.deb
        self.assertTrue(self.check().update.blocked)

    def test_official_version_alone_does_not_authorize_install(self):
        self.source = Source("qq", "https://im.qq.com/")
        qq_url = "https://qqdl.gtimg.cn/release/QQ_3.2.36_amd64.deb"
        self.client.files["https://qq-web.cdn-go.cn/im.qq.com_new/latest/rainbow/pcConfig.json"] = {
            "Linux": {"version": "3.2.36", "x64DownloadUrl": {"deb": qq_url}}}
        self.client.files[qq_url] = HttpError(403, "qqdl.gtimg.cn")
        result = self.check()
        self.assertIsNone(result.update)
        self.assertIn("3.2.36", result.note)
        self.assertIn("403", result.note)

    def test_download_requires_the_checked_header_and_digest_and_leaves_no_partial_files(self):
        item = self.check().update
        work = self.folder / "staging"
        work.mkdir()
        def download():
            return releases.download((item,), work, lambda *_: None, self.client.stop,
                                     client=self.client)
        record, = download()
        self.assertEqual(record.digest, hashlib.sha256(self.deb).hexdigest())
        self.assertEqual(record.path.read_bytes(), self.deb)
        record.path.unlink()
        self.client.files[self.url] = bytes(len(self.deb))
        with self.assertRaises(OSError):
            download()
        self.assertFalse(list(work.iterdir()))
        self.client.files[self.url] = self.deb
        bad = "sha256:" + "0" * 64
        asset = replace(item.external.asset, checksum=bad)
        item = replace(item, external=replace(item.external, asset=asset), version_id=bad)
        with self.assertRaisesRegex(OSError, "校验"):
            download()
        self.assertFalse(list(work.iterdir()))
        self.client.stop.set()
        with self.assertRaises(Stopped):
            download()

    def test_scan_separates_per_app_errors_unknowns_and_disabled_apps(self):
        apps = [replace(self.app, target=UpdateTarget("apt", "app-" + str(i))) for i in range(3)]
        chosen = {"example-editor": self.url, "app-0": "off", "app-1": "https://dl.example.org/other.deb"}
        self.client.files[chosen["app-1"]] = HttpError(403, "dl.example.org")
        catalog = {a.target: a for a in [self.app, *apps]}
        with patch.object(releases, "Client", return_value=self.client), \
                patch.object(releases, "installed_packages", return_value=catalog), \
                patch.object(releases, "read_choices", return_value=chosen):
            statuses = releases.scan(tuple(catalog), lambda *_: None, self.client.stop)
        self.assertEqual([s.state for s in statuses], ["update", "disabled", "failed", "unknown"])
