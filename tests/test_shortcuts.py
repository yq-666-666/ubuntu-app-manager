"""在临时目录中检查桌面快捷方式，不改动用户的桌面或回收站。"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app_manager as manager
from app_manager import Gdk, Gio, GLib, Gtk


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class ShortcutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Gtk.Application(application_id="org.local.AppManager.ShortcutTests", flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.desktop = root / "桌面"
        self.desktop.mkdir()
        self.source = root / "Test App.desktop"
        self.source.write_text("[Desktop Entry]\nType=Application\nName=测试\nExec=/bin/true\n")
        self.entry = manager.AppEntry("测试", self.source.name, self.source, "/bin/true", "", "other")
        self.target = self.desktop / self.source.name
        self.trashed = root / "回收站"

        def trash(file):
            self.assertEqual(Path(file.get_path()), self.target)
            self.target.rename(self.trashed)
            return True

        for change in (
            patch.object(manager, "desktop_directory", return_value=self.desktop),
            patch.object(manager, "discover_apps", return_value=[self.entry]),
            patch.object(manager, "load_view", return_value=(False, 0)),
            patch.object(manager, "load_favorites", return_value=set()),
            patch.object(Gio.File, "set_attribute_string", return_value=True),
            patch.object(Gio.File, "trash", trash),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.window = manager.AppManagerWindow(self.app)
        self.addCleanup(self.window.close)
        if self.window.desktop_monitor:
            self.addCleanup(self.window.desktop_monitor.cancel)
        self.row = self.window.rows[self.source.name]
        self.button = self.row.shortcut_button

    def respond(self, response, before=None):
        def present(dialog):
            if before:
                before()
            dialog.response(response)

        with patch.object(manager.ConfirmDialog, "present", present):
            self.button.emit("clicked")

    def test_add_cancel_remove_and_add_again(self):
        original = self.source.read_bytes()
        self.button.emit("clicked")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertTrue(self.target.stat().st_mode & 0o111)
        self.assertIn("已在桌面", self.button.get_label())
        self.assertTrue(self.button.get_sensitive())
        self.respond(Gtk.ResponseType.CANCEL)
        self.assertTrue(self.target.exists())
        self.row.check.set_active(True)
        self.respond(Gtk.ResponseType.OK)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.window.selected_ids)
        self.assertEqual(self.trashed.read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.button.get_label(), "放到桌面")
        self.button.emit("clicked")
        self.assertEqual(self.target.read_bytes(), original)

    def test_replacement_during_confirmation_is_preserved(self):
        self.button.emit("clicked")
        replacement = self.desktop / "replacement"
        replacement.write_bytes(self.source.read_bytes())
        self.respond(Gtk.ResponseType.OK, lambda: replacement.replace(self.target))
        self.assertTrue(self.target.exists())
        self.assertFalse(self.trashed.exists())
        self.assertIn("未移除", self.window.status.get_text())

    def test_bulk_add_does_not_overwrite_an_unrelated_file(self):
        self.target.write_text("保留此文件")
        self.row.check.set_active(True)
        self.window.bulk_shortcut()
        self.assertEqual(self.target.read_text(), "保留此文件")
        self.assertIn("跳过", self.window.status.get_text())
        self.assertFalse(self.window.rows[self.source.name].shortcut_button.get_sensitive())

    def test_trash_unavailable_keeps_the_shortcut(self):
        self.button.emit("clicked")
        with patch.object(Gio.File, "trash", return_value=False):
            self.respond(Gtk.ResponseType.OK)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertIn("移除失败", self.window.status.get_text())
        self.assertIn("已在桌面", self.button.get_label())

    def test_missing_executable_explains_launch_failure(self):
        missing = self.source.parent / "missing-program"
        self.entry.exec_line = str(missing)
        self.source.write_text(f"[Desktop Entry]\nType=Application\nName=测试\nExec={missing}\n")
        self.window.launch(self.entry)
        self.assertIn("找不到可执行程序", self.window.status.get_text())
        self.assertIn(str(missing), self.window.status.get_text())

    def test_external_changes_update_the_button(self):
        if not self.window.desktop_monitor:
            self.skipTest("文件系统不支持监视")

        def expect_label(text):
            deadline = time.monotonic() + 2
            while text not in self.button.get_label() and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
                time.sleep(0.01)
            self.assertIn(text, self.button.get_label())

        self.target.write_bytes(self.source.read_bytes())
        expect_label("已在桌面")
        self.target.rename(self.trashed)
        expect_label("放到桌面")


if __name__ == "__main__":
    unittest.main()
