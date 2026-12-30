"""GTK 下载列表和确认流程。仅测试临时文件，所有安装和授权均替换为模拟操作。"""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app_manager as manager
import deb_view
from app_manager import Gdk, Gio, Gtk
from deb_install import AlreadyInstalled, DebPlan
from tests.test_manager import wait_for
from updates import Cancelled, Report, Update, UpdateTarget


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class DebViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Gtk.Application(application_id="org.local.AppManager.DebTests",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.downloads = self.root / "下载"
        self.downloads.mkdir()
        self.path = self.downloads / "示例 软件 2.0.deb"
        self.path.write_text("test")
        self.external = self.root / "another.deb"
        self.external.write_text("other")
        self.entries = [manager.AppEntry("One", "one.desktop", None, "/bin/true", "", "other")]
        self.plan = DebPlan(self.path, "test-sample", "2.0", "amd64", "", 4, 12000,
                            "QA", "Demo", (), (0, 1, 2, 4), "a" * 64)
        self.preview = Mock(return_value=self.plan)
        self.install = Mock()
        for change in (
            patch.object(manager, "desktop_directory", return_value=self.root),
            patch.object(manager, "discover_apps", return_value=self.entries),
            patch.object(manager, "load_view", return_value=(False, 0)),
            patch.object(manager, "load_favorites", return_value=set()),
            patch.object(deb_view, "download_dirs", return_value=(self.downloads,)),
            patch.object(deb_view, "preview_deb", self.preview),
            patch.object(deb_view, "install_deb", self.install),
            patch.object(deb_view.DebDialog, "present", lambda _: None),
            patch.object(manager.subprocess, "Popen", side_effect=AssertionError("禁止真实安装")),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.w = manager.AppManagerWindow(self.app)
        self.addCleanup(self.w.close)
        self.panel = self.w.debs

    def idle(self):
        wait_for(lambda: not self.w.scanning and not self.panel._scan_running and not self.panel.busy)

    def respond(self, yes):
        wait_for(lambda: self.panel._dialog is not None)
        self.panel._dialog.response(Gtk.ResponseType.OK if yes else Gtk.ResponseType.CANCEL)

    def test_browse_search_monitor_and_cancel_preview(self):
        w, panel = self.w, self.panel
        panel.watch()
        w.rows["one.desktop"].check.set_active(True)
        w.search.set_text("unrelated app")
        w.activate_action("win.deb", None)
        self.idle()
        self.assertEqual(w.pages.get_visible_child_name(), "deb")
        self.assertEqual(w.nav_counts["deb"].get_text(), "1")
        self.assertFalse(w.batch.get_reveal_child())
        self.assertFalse(w.search.get_text())
        self.preview.assert_not_called()
        w.search.set_text("missing")
        self.assertTrue(panel.empty.get_visible())
        w.search.set_text("软件")
        w.search.emit("activate")
        self.respond(False)
        self.idle()
        self.preview.assert_called_once_with(self.path)
        self.install.assert_not_called()
        self.assertFalse(w._busy)
        self.assertTrue(self.path.exists())
        w.search.set_text("")
        if w.catalog_monitors:
            self.path.rename(self.downloads / "renamed.deb")
            wait_for(lambda: self.path not in panel.rows)
        w.select_view("all")
        self.assertEqual(w.selected_ids, {"one.desktop"})
        self.assertTrue(w.batch.get_reveal_child())
        self.assertTrue(w.order.get_visible())

    def test_open_and_drop_local_files_only(self):
        w, panel = self.w, self.panel
        file = Gio.File.new_for_path(str(self.path))
        other = Gio.File.new_for_path(str(self.external))
        self.assertFalse(panel.receive([Gio.File.new_for_uri("https://example.invalid/x.deb")]))
        self.assertFalse(panel.receive([file, Gio.File.new_for_path("/tmp/test.txt")]))
        self.assertFalse(panel.receive([]))
        self.assertTrue(panel.receive([file, other]))
        self.idle()
        self.assertEqual(set(panel.rows), {self.path, self.external})
        self.preview.assert_not_called()
        self.assertTrue(panel._drop(None, file, 0, 0))
        wait_for(lambda: panel._dialog is not None)
        self.assertFalse(panel.receive([other]))
        self.assertEqual(panel.stage, "confirm")
        self.respond(False)
        self.install.assert_not_called()
        self.assertEqual(w.view, "deb")

    def test_open_dialog_and_cancel_do_not_install(self):
        w, panel = self.w, self.panel
        fake = Mock()
        with patch.object(Gtk.FileChooserNative, "new", return_value=fake):
            w.activate_action("win.open-deb", None)
        fake.show.assert_called_once()
        fake.connect.call_args.args[1](fake, Gtk.ResponseType.CANCEL)
        self.assertIsNone(panel._chooser)
        self.preview.assert_not_called()
        with patch.object(Gtk.FileChooserNative, "new", return_value=fake):
            panel.choose()
        fake.get_files.return_value = [Gio.File.new_for_path(str(self.path))]
        fake.connect.call_args.args[1](fake, Gtk.ResponseType.ACCEPT)
        self.respond(False)
        self.install.assert_not_called()

    def test_install_needs_confirmation_blocks_close_and_refreshes_new_launcher(self):
        w, panel = self.w, self.panel
        release = threading.Event()
        self.addCleanup(release.set)
        def install(plan, progress):
            self.assertEqual(plan, self.plan)
            progress("正在安装", 70)
            if not release.wait(4):
                raise TimeoutError()
            self.entries.append(manager.AppEntry("New", "new.desktop", None, "/bin/true", "", "apt", plan.package))
        self.install.side_effect = install
        panel.receive([Gio.File.new_for_path(str(self.path))])
        wait_for(lambda: panel._dialog is not None)
        self.install.assert_not_called()
        self.respond(True)
        wait_for(lambda: panel.progress.get_visible())
        self.assertAlmostEqual(panel.progress.get_fraction(), .7)
        self.assertTrue(panel.installing)
        self.assertTrue(w._on_close())
        self.assertFalse(w.disposed)
        self.assertFalse(w.updates._can_start())
        w.uninstall(self.entries[0])
        self.assertIn("安装", w.status.get_text())
        release.set()
        self.idle()
        self.assertFalse(w._busy)
        self.assertIn("已安装", panel.title.get_text())
        self.assertEqual(panel.action.get_label(), "查看应用")
        panel.action.emit("clicked")
        self.assertEqual(w.view, "all")
        self.assertEqual(w.shown, self.entries[1:])
        self.assertTrue(self.path.is_file())

    def test_existing_package_and_invalid_file_never_request_authorization(self):
        panel = self.panel
        self.preview.side_effect = [AlreadyInstalled("sample", "2"), OSError("文件损坏")]
        self.w.select_view("deb")
        self.idle()
        panel.rows[self.path].action.emit("clicked")
        self.idle()
        self.assertIn("无需重复", panel.title.get_text())
        self.assertFalse(panel.status.has_css_class("deb-error"))
        panel.rows[self.path].action.emit("clicked")
        self.idle()
        self.assertIn("文件损坏", panel.title.get_text())
        self.assertTrue(panel.status.has_css_class("deb-error"))
        self.assertIsNone(panel._dialog)
        self.install.assert_not_called()

    def test_fails_closed_on_cancellation_replacement_or_concurrent_operation(self):
        w, panel = self.w, self.panel
        w.select_view("deb")
        self.idle()
        w._busy.add("another task")
        panel.preview(self.path)
        self.preview.assert_not_called()
        w._busy.clear()
        self.install.side_effect = [Cancelled("已取消"), OSError("文件已变化"), AssertionError()]
        panel.preview(self.path)
        self.respond(True)
        self.idle()
        self.assertIn("取消安装", w.status.get_text())
        for text in ("文件已变化", "AssertionError"):
            panel.preview(self.path)
            self.respond(True)
            self.idle()
            self.assertIn(text, panel.title.get_text())
            self.assertFalse(w._busy)
            self.assertFalse(panel.progress.get_visible())

    def test_switching_away_during_preview_does_not_summon_dialog(self):
        w, panel = self.w, self.panel
        w.select_view("deb")
        self.idle()
        with patch.object(w, "_background") as job:
            panel.preview(self.path)
            w.select_view("all")
        job.call_args.args[1](self.plan, None)
        self.assertIsNone(panel._dialog)
        self.assertFalse(w._busy)
        self.install.assert_not_called()

    def test_upgrade_invalidates_update_cache_even_if_launcher_is_unchanged(self):
        w, panel = self.w, self.panel
        self.entries.append(manager.AppEntry("Test", "test.desktop", None, "/bin/true", "",
                                             "apt", self.plan.package))
        w.refresh(background=False)
        old = Update(UpdateTarget("apt", self.plan.package), "1", "2")
        with patch("updates.check_updates", side_effect=[Report((old,)), Report()]) as check:
            w.select_view("updates")
            wait_for(lambda: w.updates.report and not w.updates.stage)
            self.assertEqual(w.nav_counts["updates"].get_text(), "1")
            panel.receive([Gio.File.new_for_path(str(self.path))])
            self.respond(True)
            self.idle()
            w.select_view("updates")
            wait_for(lambda: w.updates.report and not w.updates.stage)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(w.nav_counts["updates"].get_text(), "0")

    def test_rescan_after_success_can_be_retried_without_installing_twice(self):
        w, panel = self.w, self.panel
        panel.receive([Gio.File.new_for_path(str(self.path))])
        with patch.object(manager, "discover_apps", side_effect=OSError("目录暂时不可读")):
            self.respond(True)
            self.idle()
        self.assertIn("未能刷新", panel.note.get_text())
        self.assertEqual(panel.action.get_label(), "重新扫描")
        panel.action.emit("clicked")
        self.idle()
        self.assertIn("未发现图形启动器", panel.note.get_text())
        self.install.assert_called_once()
