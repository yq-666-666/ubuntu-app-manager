"""应用管家自身 GitHub 版本检查与通知横幅测试（完全离线、不访问网络）。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app_manager as manager
import self_update
from app_manager import Gdk, Gio, GLib, Gtk
from release_http import HttpError
from tests.test_manager import wait_for


class SelfUpdateLogicTests(unittest.TestCase):
    def test_parse_and_compare_versions(self):
        self.assertEqual(self_update.parse_version("v2.10.0"), (2, 10, 0))
        self.assertEqual(self_update.parse_version("2.10.1-1"), (2, 10, 1))
        self.assertIsNone(self_update.parse_version("v3.0.0-beta.1"))
        self.assertIsNone(self_update.parse_version("nightly"))
        self.assertTrue(self_update.is_newer("2.10.0", "2.9.1"))
        self.assertTrue(self_update.is_newer("v3.0.0", "2.9.1"))
        self.assertFalse(self_update.is_newer("2.9.1", "2.9.1"))
        self.assertFalse(self_update.is_newer("2.8.9", "2.9.1"))

    def test_api_fetch_cache_24h_and_dismiss(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "self-update.json"
            client = Mock()
            client.json.return_value = {
                "tag_name": "v3.0.0",
                "html_url": "https://github.com/yq-666-666/ubuntu-app-manager/releases/tag/v3.0.0",
                "body": "新增存储空间管理模块",
                "published_at": "2026-12-31T05:00:00Z",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "ubuntu-app-manager_3.0.0-1_all.deb",
                        "browser_download_url": "https://github.com/yq-666-666/ubuntu-app-manager/releases/download/v3.0.0/ubuntu-app-manager_3.0.0-1_all.deb",
                        "size": 123456,
                    }
                ],
            }
            now = 1_800_000_000.0
            first = self_update.check_for_update(current_version="2.9.1", path=cache, client=client, now=now)
            self.assertTrue(first.has_update)
            self.assertFalse(first.dismissed)
            self.assertFalse(first.from_cache)
            self.assertEqual(first.latest.version, "3.0.0")
            self.assertEqual(first.latest.deb_name, "ubuntu-app-manager_3.0.0-1_all.deb")
            client.json.assert_called_once()

            # 24 小时内复用缓存，不再联网
            second = self_update.check_for_update(current_version="2.9.1", path=cache, client=client, now=now + 3600)
            self.assertTrue(second.from_cache)
            self.assertTrue(second.has_update)
            client.json.assert_called_once()

            # 忽略该版本后标记 dismissed=True，但有更新版本 v3.1.0 时会自动恢复提示
            self_update.dismiss_version("3.0.0", path=cache)
            third = self_update.check_for_update(current_version="2.9.1", path=cache, client=client, now=now + 3700)
            self.assertTrue(third.has_update)
            self.assertTrue(third.dismissed)

            client.json.return_value = {
                "tag_name": "v3.1.0",
                "html_url": "https://github.com/yq-666-666/ubuntu-app-manager/releases/tag/v3.1.0",
                "body": "再升级",
                "assets": [],
            }
            fourth = self_update.check_for_update(force=True, current_version="2.9.1", path=cache, client=client, now=now + 3800)
            self.assertTrue(fourth.has_update)
            self.assertFalse(fourth.dismissed)
            self.assertEqual(fourth.latest.version, "3.1.0")

    def test_rate_limit_falls_back_to_html_release_page(self):
        client = Mock()
        client.json.side_effect = HttpError(403, "api.github.com", "/repos/yq-666-666/ubuntu-app-manager/releases/latest")
        client.document.side_effect = [
            ("", "https://github.com/yq-666-666/ubuntu-app-manager/releases/tag/v2.10.0"),
            ('<a href="/yq-666-666/ubuntu-app-manager/releases/download/v2.10.0/ubuntu-app-manager_2.10.0-1_all.deb">deb</a>', ""),
        ]
        rel = self_update.fetch_latest_release(client=client)
        self.assertIsNotNone(rel)
        self.assertEqual(rel.version, "2.10.0")
        self.assertEqual(rel.deb_name, "ubuntu-app-manager_2.10.0-1_all.deb")

    def test_corrupt_or_symlink_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "self-update.json"
            p.write_text("{broken json", encoding="utf-8")
            self.assertEqual(self_update._read_cache(p), {})
            target = Path(tmp) / "target.json"
            target.write_text(json.dumps({"checked_at": time.time()}), encoding="utf-8")
            link = Path(tmp) / "link.json"
            link.symlink_to(target)
            self.assertEqual(self_update._read_cache(link), {})


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class SelfUpdateBannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not GLib.get_prgname():
            GLib.set_prgname("app-manager-self-update-tests")
        cls.app = Gtk.Application(
            application_id="org.local.AppManager.SelfUpdateTests",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        cls.app.register(None)

    def test_banner_shows_for_new_version_and_can_be_dismissed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rel = self_update.SelfRelease(
                version="9.9.9",
                tag="v9.9.9",
                release_url="https://github.com/yq-666-666/ubuntu-app-manager/releases/tag/v9.9.9",
                deb_url="https://github.com/yq-666-666/ubuntu-app-manager/releases/download/v9.9.9/ubuntu-app-manager_9.9.9-1_all.deb",
                deb_name="ubuntu-app-manager_9.9.9-1_all.deb",
                notes="更新日志",
            )
            fake_result = self_update.SelfUpdateResult(current="2.9.1", latest=rel, has_update=True, dismissed=False)
            with patch.object(manager, "desktop_directory", return_value=home), \
                 patch.object(manager, "discover_apps", return_value=[]), \
                 patch.object(manager, "load_view", return_value=(False, 0)), \
                 patch.object(manager, "load_favorites", return_value=set()), \
                 patch.object(self_update, "check_for_update", return_value=fake_result), \
                 patch.object(self_update, "dismiss_version") as dismiss_mock:
                w = manager.AppManagerWindow(self.app)
                self.addCleanup(w.close)
                self.assertFalse(w.self_update_bar.get_reveal_child())
                w.check_self_update(manual=False)
                wait_for(lambda: w.self_update_bar.get_reveal_child())
                self.assertIn("v9.9.9", w.self_update_label.get_text())
                w._dismiss_self_update()
                self.assertFalse(w.self_update_bar.get_reveal_child())
                dismiss_mock.assert_called_once_with("9.9.9")


if __name__ == "__main__":
    unittest.main()
