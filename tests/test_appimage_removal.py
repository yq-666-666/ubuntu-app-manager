"""仅在临时用户目录测试 AppImage 的归属校验和失败处理。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from gi.repository import Gio

import catalog
import operations
from operations import plan_appimage_removal, trash_appimage


class AppImageRemovalTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        home = self.home = Path(sandbox.name)
        self.desktop, self.apps, self.menu = home / "桌面", home / "下载", home / "applications"
        self.trash = home / "回收站"
        for directory in (self.desktop, self.apps, self.menu, self.trash, home / "Applications"):
            directory.mkdir()
        self.image = self.apps / "示例 100%F.AppImage"
        self.image.write_bytes(b"fixture")
        self.moved = []

        def move(file):
            path = Path(file.get_path())
            self.assertIn(path.parent, (self.apps, self.desktop, self.menu))
            path.rename(self.trash / f"{len(self.moved)}-{path.name}")
            self.moved.append(path)
            return True

        for change in (
            patch.multiple(catalog, HOME=home, USER_APPLICATIONS=self.menu, APPLICATION_DIRS=[self.menu]),
            patch("cli_tools._APT_ROOT", home),
            patch.object(catalog.GLib, "get_user_special_dir", return_value=str(self.apps)),
            patch.object(operations, "USER_APPLICATIONS", self.menu),
            patch.object(Gio.File, "trash", move),
            patch.object(operations.subprocess, "Popen", side_effect=AssertionError("禁止执行命令")),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.entry, = catalog.discover_apps()
        self.shortcut = self.desktop / self.entry.desktop_id
        self.launcher = self.menu / self.entry.desktop_id

    def integrate(self):
        self.launcher.write_text(operations.desktop_content(self.entry, integrate=True))
        self.shortcut.write_bytes(self.launcher.read_bytes())
        self.entry, = catalog.discover_apps()
        self.assertEqual(self.entry.appimage_path, self.image)

    def test_download_only_leaves_another_copy_and_personal_data_untouched(self):
        others = [self.home / "Applications" / self.image.name, self.apps / "示例 100%F.AppImage.home",
                  self.apps / "示例 100%F.AppImage.config", self.apps / "示例 100%F.deb"]
        for item in others:
            item.write_text("保留")
        self.assertFalse(self.image.stat().st_mode & 0o111)
        plan = plan_appimage_removal(self.entry, self.desktop)
        self.assertEqual(plan.image.size, len(b"fixture"))
        self.assertEqual([v.path for _, v in plan.files], [self.image])
        trash_appimage(self.entry, self.desktop, plan)
        self.assertEqual(self.moved, [self.image])
        self.assertFalse(next(self.trash.iterdir()).stat().st_mode & 0o111)
        self.assertTrue(all(p.read_text() == "保留" for p in others))

    def test_existing_unrelated_desktop_file_is_preserved(self):
        self.shortcut.write_text("[Desktop Entry]\nType=Application\nExec=/bin/false\n")
        plan = plan_appimage_removal(self.entry, self.desktop)
        self.assertTrue(plan.warning)
        self.assertIsNone(plan.shortcut)
        trash_appimage(self.entry, self.desktop, plan)
        self.assertEqual(self.moved, [self.image])
        self.assertTrue(self.shortcut.exists())

    def test_unrelated_or_untrusted_target_is_not_accepted(self):
        outside = self.home / self.image.name
        outside.touch()
        link = self.apps / "link.APPIMAGE"
        link.symlink_to(outside)
        for entry in (catalog._appimage_entry(outside), catalog._appimage_entry(link),
                      replace(self.entry, source="other"), replace(self.entry, appimage_path=None),
                      replace(self.entry, desktop_id="other.desktop"),
                      replace(self.entry, exec_line="/bin/true"),
                      replace(self.entry, desktop_path=self.desktop / self.entry.desktop_id)):
            with self.subTest(entry=entry), self.assertRaises((ValueError, OSError)):
                plan_appimage_removal(entry, self.desktop)
        self.assertFalse(self.moved)

    def test_unmarked_launcher_and_forged_appimage_path_are_not_authority(self):
        self.launcher.write_text(operations.desktop_content(self.entry))
        unmarked, = catalog.discover_apps()
        self.assertIsNone(unmarked.appimage_path)
        for entry in (unmarked, replace(unmarked, appimage_path=self.image)):
            with self.assertRaises((ValueError, OSError)):
                plan_appimage_removal(entry, self.desktop)
        self.assertFalse(self.moved)

    def test_external_launcher_needs_explicit_matching_file(self):
        self.launcher = self.menu / "third-party.desktop"
        self.launcher.write_text(operations.desktop_content(self.entry).replace(
            "Exec=" + self.entry.exec_line, "Exec=" + self.entry.exec_line + " %U"))
        entry, = catalog.discover_apps()
        self.assertIsNone(entry.appimage_path)
        self.assertEqual(operations.appimage_selection_target(entry), self.image)
        other = self.apps / "other.AppImage"
        other.touch()
        with self.assertRaises(ValueError):
            plan_appimage_removal(entry, self.desktop, selected=other)
        plan = plan_appimage_removal(entry, self.desktop, selected=self.image)
        trash_appimage(entry, self.desktop, plan)
        self.assertEqual(self.moved, [self.launcher, self.image])
        self.assertTrue(other.exists())

    def test_copied_launcher_does_not_authorize_removing_the_original(self):
        self.integrate()
        copied = self.menu / "unrelated.desktop"
        copied.write_bytes(self.launcher.read_bytes())
        extra = catalog._load_desktop(copied, {})
        self.assertIsNone(extra.appimage_path)
        with self.assertRaises(ValueError):
            plan_appimage_removal(extra, self.desktop)
        original = plan_appimage_removal(self.entry, self.desktop)
        self.assertIn("另有 1 个", original.warning)
        self.assertNotIn(copied, [v.path for _, v in original.files])

    def test_new_reference_after_confirmation_stops_uninstall(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        (self.menu / "copy.desktop").write_bytes(self.launcher.read_bytes())
        with self.assertRaises(OSError):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertFalse(self.moved)

    def test_new_desktop_or_menu_entry_requires_new_confirmation(self):
        plan = plan_appimage_removal(self.entry, self.desktop)
        for path in (self.launcher, self.shortcut):
            path.write_text(operations.desktop_content(self.entry, integrate=True))
            with self.subTest(path=path), self.assertRaises(OSError):
                trash_appimage(self.entry, self.desktop, plan)
            self.assertTrue(path.exists())
            path.unlink()
        self.assertFalse(self.moved)

    def test_replaced_file_stops_before_any_move_even_with_equal_contents(self):
        self.integrate()
        for path in (self.image, self.launcher, self.shortcut):
            with self.subTest(path=path):
                plan = plan_appimage_removal(self.entry, self.desktop)
                swap = self.home / "tmp"
                swap.write_bytes(path.read_bytes())
                swap.replace(path)
                with self.assertRaises(OSError):
                    trash_appimage(self.entry, self.desktop, plan)
                self.assertFalse(self.moved)
                self.assertTrue(all(v.path.exists() for _, v in plan.files))

    def test_file_replaced_by_symlink_is_not_followed(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        other = self.home / "keep"
        self.image.rename(other)
        self.image.symlink_to(other)
        with self.assertRaises((ValueError, OSError)):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertFalse(self.moved)
        self.assertEqual(other.read_bytes(), b"fixture")
        self.assertTrue(self.image.is_symlink())

    def test_cannot_trash_preflight_stops_before_any_changes(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        info = Gio.FileInfo()
        info.set_attribute_boolean("access::can-trash", False)
        with patch.object(Gio.File, "query_info", return_value=info), self.assertRaises(OSError):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertFalse(self.moved)

    def test_change_during_preflight_preserves_all_shortcuts(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)

        def query(*_):
            self.image.write_bytes(b"new file with different length")
            return Gio.FileInfo()

        with patch.object(Gio.File, "query_info", query), self.assertRaises(OSError):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertFalse(self.moved)

    def test_no_permanent_delete_fallback_when_trash_refused(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        with patch.object(Gio.File, "trash", return_value=False), self.assertRaises(OSError):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertTrue(all(v.path.exists() for _, v in plan.files))

    def test_partial_failure_reports_recoverable_shortcut_and_keeps_program(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        move = Gio.File.trash

        def fail_on_launcher(file):
            return False if Path(file.get_path()) == self.launcher else move(file)

        with patch.object(Gio.File, "trash", fail_on_launcher), self.assertRaisesRegex(OSError, "桌面快捷方式已移到回收站"):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertEqual(self.moved, [self.shortcut])
        self.assertTrue(self.image.exists() and self.launcher.exists())

    def test_file_changed_during_moves_is_checked_again(self):
        self.integrate()
        plan = plan_appimage_removal(self.entry, self.desktop)
        move = Gio.File.trash

        def replace_next(file):
            result = move(file)
            if Path(file.get_path()) == self.shortcut:
                self.launcher.write_text("保留替换后的文件")
            return result

        with patch.object(Gio.File, "trash", replace_next), self.assertRaisesRegex(OSError, "菜单入口已改变"):
            trash_appimage(self.entry, self.desktop, plan)
        self.assertEqual(self.moved, [self.shortcut])
        self.assertEqual(self.launcher.read_text(), "保留替换后的文件")
        self.assertTrue(self.image.exists())


if __name__ == "__main__":
    unittest.main()
