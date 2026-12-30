"""面向陌生软件包验证独立渠道发现，不访问网络。"""
import tempfile
import unittest
from pathlib import Path

from update_model import UpdateTarget
from release_sources import Installed, discover_source, save_choice, read_choices


class SourceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.app = Installed(UpdateTarget("apt", "example-editor"), "1.0.0", "amd64")

    def test_unlisted_electron_app_inherits_its_own_release_channel(self):
        cfg = self.home / "resources/app-update.yml"
        cfg.parent.mkdir()
        cfg.write_text("provider: github\nowner: example\nrepo: editor\nchannel: nightly\n")
        source = discover_source(self.app, [cfg])
        self.assertEqual((source.kind, source.url, source.track),
                         ("github", "https://github.com/example/editor", "nightly"))

    def test_appstream_gitlab_and_saved_override_without_package_rules(self):
        xml = self.home / "arbitrary.metainfo.xml"
        xml.write_text('<component><url type="vcs-browser">https://gitlab.com/org/tools/editor.git</url></component>')
        self.assertEqual(discover_source(self.app, [xml]).url, "https://gitlab.com/org/tools/editor")
        path = self.home / "choices.json"
        package = self.app.target.package
        save_choice(package, "https://vendor.example/releases/current.deb", path)
        choice = read_choices(path)[package]
        source = discover_source(self.app, [xml], choice)
        self.assertEqual((source.kind, source.manual), ("direct", True))
        save_choice(package, "off", path)
        self.assertEqual(discover_source(self.app, [xml], read_choices(path)[package]).kind, "disabled")
        save_choice(package, "", path)
        self.assertFalse(read_choices(path))

    def test_only_permanent_public_https_locations_are_saved(self):
        for url in ("file:///tmp/example.deb", "http://github.com/example/editor",
                    "https://127.0.0.1/private", "https://guest@vendor.example/x",
                    "https://vendor.example/download?token=secret", "https://router.local/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                save_choice("example-editor", url, self.home / "choices.json")

    def test_unknown_app_with_generic_feed_gets_arch_specific_url(self):
        from dataclasses import replace
        config = self.home / "app-update.yml"
        config.write_text("provider: generic\nurl: https://download.vendor.example/releases/\n")
        arm = replace(self.app, arch="arm64", version="2.0.3~beta.1")
        source = discover_source(arm, [config])
        self.assertEqual((source.kind, source.url, source.track),
                         ("feed", "https://download.vendor.example/releases/beta-linux-arm64.yml", "beta"))

    def test_missing_metadata_produces_actionable_unknown_source(self):
        self.assertEqual(discover_source(self.app, []).kind, "unknown")
