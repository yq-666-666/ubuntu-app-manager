"""在临时菜单、桌面和浏览器配置下检查网页应用，测试不会启动本机浏览器。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import app_manager as manager
import catalog
import operations
from app_manager import Gdk, Gio, Gtk
from tests.test_manager import wait_for

APP_ID = "abcdefghijklmnop" * 2


class WebFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.menu = self.root / "applications"
        self.desktop = self.root / "桌面"
        self.trash = self.root / "回收站"
        for directory in (self.menu, self.desktop, self.trash):
            directory.mkdir()

        def trash(file):
            path = Path(file.get_path())
            self.assertIn(path.parent, (self.desktop, self.menu))
            path.rename(self.trash / (path.parent.name + "-" + path.name))
            return True

        for change in (
            patch.multiple(catalog, HOME=self.root, USER_APPLICATIONS=self.menu, APPLICATION_DIRS=[self.menu]),
            patch("cli_tools._APT_ROOT", self.root),
            patch.object(catalog, "appimage_dirs", return_value=()),
            patch.dict("os.environ", CHROME_CONFIG_HOME=str(self.root), CHROME_USER_DATA_DIR=""),
            patch.object(operations, "USER_APPLICATIONS", self.menu),
            patch.object(operations, "settings_path", side_effect=lambda name: self.root / name),
            patch.object(manager, "desktop_directory", return_value=self.desktop),
            patch.object(Gio.File, "trash", trash),
            patch.object(manager, "open_application", side_effect=AssertionError("禁止启动应用")),
            patch.object(manager.subprocess, "Popen", side_effect=AssertionError("禁止启动浏览器或卸载包")),
        ):
            change.start()
            self.addCleanup(change.stop)

    def make(self, browser="msedge", profile="Default", *, broken=False):
        path = self.menu / f"{browser}-{APP_ID}-{profile.replace(' ', '_')}.desktop"
        cmd = "/opt/microsoft/msedge/microsoft-edge" if browser == "msedge" else "/opt/google/chrome/google-chrome"
        line = f'{cmd} "--profile-directory={profile}" --app-id={APP_ID}'
        if broken:
            line = str(self.root / "dsh-web-app")
        wm_class = ("crx__" if browser == "msedge" else "crx_") + APP_ID
        path.write_text(f"[Desktop Entry]\nType=Application\nName=Test Box\nExec={line}\nStartupWMClass={wm_class}\n")
        return catalog._load_desktop(path, {})

    def copy_to_desktop(self, entry):
        path = self.desktop / entry.desktop_id
        path.write_bytes(entry.desktop_path.read_bytes())
        return path


class WebAppTests(WebFixture):
    def test_broken_edge_wrapper_and_same_app_in_chrome_are_distinct(self):
        edge = self.make(broken=True)
        chrome = self.make("chrome", "Profile 3")
        self.assertEqual(catalog.discover_apps(), [chrome, edge])
        self.assertEqual(edge.web_app, catalog.WebApp("msedge", APP_ID, "Default"))
        self.assertEqual(chrome.web_app.profile, "Profile 3")
        self.assertEqual(edge.source_label, "网页应用")
        self.assertTrue(edge.matches("网页应用 edge 默认配置 test"))
        self.assertTrue(chrome.matches("Chrome PWA Profile 3"))
        self.assertFalse(edge.matches("Chrome"))
        self.assertIsNone(operations.uninstall_command(edge))
        self.assertIsNone(operations.uninstall_command(chrome))
        self.assertEqual(operations.web_management_url(edge.web_app), "edge://apps/details/app/" + APP_ID)
        self.assertEqual(operations.web_management_url(chrome.web_app), "chrome://app-settings/" + APP_ID)

    def test_conflicting_ids_profiles_browser_links_and_unowned_locations_are_excluded(self):
        entry = self.make()
        path = entry.desktop_path
        contents = path.read_text()
        other = self.root / entry.desktop_id
        other.write_text(contents)
        self.assertIsNone(catalog._load_desktop(other, {}).web_app)
        for malformed in (
            contents.replace("--app-id=" + APP_ID, "--app-id=" + "b" * 32),
            contents.replace("crx__" + APP_ID, "crx__" + "b" * 32),
            contents.replace("=Default", "=Profile 2"),
            contents.replace("microsoft-edge", "google-chrome"),
            contents.replace("--app-id=", "--user-data-dir=/tmp --app-id="),
            contents.replace("--app-id=", f"--app-id={APP_ID} --app-id="),
            "[Desktop Entry]\nType=Application\nName=Generic\nExec=/bin/true\n",
        ):
            with self.subTest(malformed=malformed):
                path.write_text(malformed)
                self.assertIsNone(catalog._load_desktop(path, {}).web_app)
        path.unlink()
        path.symlink_to(other)
        self.assertIsNone(catalog._load_desktop(path, {}).web_app)
        with self.assertRaises(OSError):
            operations.plan_web_removal(entry, self.desktop)
        with self.assertRaises(ValueError):
            operations.plan_web_removal(replace(entry, desktop_path=other), self.desktop)
        self.assertTrue(path.is_symlink())
        self.assertEqual(other.read_text(), contents)

    def test_browser_command_only_uses_predefined_browser_and_existing_profile(self):
        app = self.make(profile="Profile 1", broken=True).web_app
        with patch.dict("os.environ", CHROME_CONFIG_HOME=str(self.root)), \
                patch.object(Path, "is_file", return_value=True), patch.object(operations.os, "access", return_value=True):
            self.assertIsNone(operations.web_browser_command(app))
            (self.root / "microsoft-edge" / app.profile).mkdir(parents=True)
            self.assertEqual(operations.web_browser_command(app), [
                "/usr/bin/microsoft-edge-stable", "--profile-directory=Profile 1", "--new-window", "about:blank"
            ])
            self.assertIsNone(operations.web_browser_command(replace(app, profile="../Default")))
            with patch.object(operations.os, "access", return_value=False):
                self.assertIsNone(operations.web_browser_command(app))
        with self.assertRaises(ValueError):
            operations.web_management_url(replace(app, app_id="injected/path"))

    def test_only_confirmed_launcher_and_matching_shortcut_are_trashed(self):
        entry = self.make(broken=True)
        other = self.make("chrome")
        profile = self.make(profile="Profile 2")
        match = self.copy_to_desktop(entry)
        keep = self.copy_to_desktop(other)
        untouched = [other.desktop_path, profile.desktop_path, keep, self.root / "site-data"]
        untouched[-1].write_text("保留登录数据")
        originals = [p.read_bytes() for p in untouched]
        expected = operations.plan_web_removal(entry, self.desktop)
        operations.trash_web_launchers(entry, self.desktop, expected)
        self.assertFalse(entry.desktop_path.exists() or match.exists())
        self.assertEqual(len(list(self.trash.iterdir())), 2)
        self.assertEqual([p.read_bytes() for p in untouched], originals)

    def test_foreign_desktop_file_is_preserved_with_warning(self):
        entry = self.make()
        unrelated = self.desktop / entry.desktop_id
        unrelated.write_text("不是快捷方式")
        plan = operations.plan_web_removal(entry, self.desktop)
        self.assertTrue(plan.warning)
        self.assertIsNone(plan.shortcut)
        operations.trash_web_launchers(entry, self.desktop, plan)
        self.assertFalse(entry.desktop_path.exists())
        self.assertEqual(unrelated.read_text(), "不是快捷方式")

    def test_replacement_while_confirming_aborts_before_either_move(self):
        entry = self.make()
        desktop_file = self.copy_to_desktop(entry)
        for target in (entry.desktop_path, desktop_file):
            with self.subTest(target=target):
                plan = operations.plan_web_removal(entry, self.desktop)
                new = self.root / "replacement"
                new.write_bytes(target.read_bytes())
                new.replace(target)
                with self.assertRaises(OSError):
                    operations.trash_web_launchers(entry, self.desktop, plan)
                self.assertTrue(entry.desktop_path.exists() and desktop_file.exists())
                self.assertFalse(list(self.trash.iterdir()))

    def test_trash_unavailable_never_falls_back_to_deleting_files(self):
        entry = self.make()
        shortcut = self.copy_to_desktop(entry)
        plan = operations.plan_web_removal(entry, self.desktop)
        with patch.object(Gio.File, "trash", return_value=False), self.assertRaises(OSError):
            operations.trash_web_launchers(entry, self.desktop, plan)
        self.assertTrue(entry.desktop_path.exists() and shortcut.exists())

    def test_menu_failure_reports_that_shortcut_is_recoverable(self):
        entry = self.make()
        shortcut = self.copy_to_desktop(entry)
        plan = operations.plan_web_removal(entry, self.desktop)
        move = Gio.File.trash

        def only_desktop(file):
            return Path(file.get_path()) == shortcut and move(file)

        with patch.object(Gio.File, "trash", only_desktop), self.assertRaisesRegex(OSError, "桌面快捷方式已移到回收站"):
            operations.trash_web_launchers(entry, self.desktop, plan)
        self.assertTrue(entry.desktop_path.exists())
        self.assertFalse(shortcut.exists())
        self.assertEqual(len(list(self.trash.iterdir())), 1)


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class WebInteractionTests(WebFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = Gtk.Application(application_id="org.local.AppManager.WebTests", flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        super().setUp()
        self.edge = self.make(broken=True)
        self.chrome = self.make("chrome")
        self.clipboard = Mock()
        self.dialogs = []

        def capture(dialog):
            self.dialogs.append(dialog)

        for change in (
            patch.object(Gtk.Dialog, "present", capture),
            patch.object(manager.AppManagerWindow, "get_clipboard", return_value=self.clipboard),
            patch.object(manager, "web_browser_command", return_value=None),
            patch.object(manager, "supports_window_control", return_value=True),
            patch.object(manager, "browser_in_use", return_value=False),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.window = manager.AppManagerWindow(self.app)
        self.addCleanup(self.window.close)
        self.window.select_view("web")

    def respond(self, response):
        self.dialogs.pop().response(response)

    def test_broken_entry_has_cancelable_actions_and_is_skipped_in_batch(self):
        w = self.window
        self.assertEqual(w.nav_counts["web"].get_text(), "2")
        row = w.rows[self.edge.desktop_id]
        self.assertEqual(row.uninstall_button.get_label(), "卸载")
        self.assertIn("清理失效入口", row.shortcut_button.get_label())
        row.check.set_active(True)
        self.assertFalse(w.bulk_add.get_sensitive())
        row.uninstall_button.emit("clicked")
        self.respond(Gtk.ResponseType.CANCEL)
        w.set_grid(True)
        w.tiles[self.edge.desktop_id].shortcut_button.emit("clicked")
        self.respond(Gtk.ResponseType.CANCEL)
        self.assertTrue(self.edge.desktop_path.exists())
        self.assertFalse(list(self.trash.iterdir()))
        self.clipboard.set.assert_not_called()

    def test_local_cleanup_after_confirmation_updates_counts(self):
        w = self.window
        w.toggle_favorite(self.edge)
        w.toggle_selection(self.edge, True)
        w.uninstall(self.edge)
        self.assertTrue(self.edge.desktop_path.exists())
        self.respond(Gtk.ResponseType.APPLY)
        wait_for(lambda: not w.scanning)
        self.assertEqual(w.shown, [self.chrome])
        self.assertEqual(w.nav_counts["web"].get_text(), "1")
        self.assertFalse(w.selected_ids)
        self.assertFalse(operations.load_favorites())
        self.assertIn("本机入口", w.status.get_text())
        self.assertNotIn("已卸载", w.status.get_text())
        self.clipboard.set.assert_not_called()

    def test_menu_and_visible_button_uninstall_only_the_selected_app_after_confirmation(self):
        w = self.window
        row = w.rows[self.chrome.desktop_id]
        row.more.emit("clicked")
        uninstall = w.menus.current.get_last_child()
        self.assertEqual(uninstall.get_child().get_last_child().get_text(), "卸载网页应用…")
        self.assertTrue(row.uninstall_button.get_visible())
        expected = operations.plan_web_removal(self.chrome, self.desktop)
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "uninstall_web_app", side_effect=lambda e, _: e.desktop_path.unlink()) as run:
            uninstall.emit("clicked")
            self.assertIsNone(w.menus.current)
            self.assertEqual(self.dialogs[-1].get_widget_for_response(Gtk.ResponseType.OK).get_label(), "后台卸载")
            self.respond(Gtk.ResponseType.CANCEL)
            run.assert_not_called()
            row.uninstall_button.emit("clicked")
            self.respond(Gtk.ResponseType.OK)
            wait_for(lambda: not w._busy and not w.scanning)
            run.assert_called_once_with(self.chrome, expected)
        self.clipboard.set.assert_not_called()
        self.assertEqual(w.shown, [self.edge])
        self.assertIn("从 Chrome 卸载", w.status.get_text())
        self.assertTrue(self.edge.desktop_path.exists())
        self.assertTrue(w.overlay.get_sensitive())

    def test_no_browser_only_offers_explicit_local_cleanup(self):
        w = self.window
        w.uninstall(self.edge)
        dialog = self.dialogs[-1]
        self.assertIsNone(dialog.get_widget_for_response(Gtk.ResponseType.OK))
        self.assertEqual(dialog.get_widget_for_response(Gtk.ResponseType.APPLY).get_label(), "仅清理本机入口")
        self.respond(Gtk.ResponseType.CANCEL)
        self.clipboard.set.assert_not_called()
        self.assertTrue(self.edge.desktop_path.exists())

    def test_custom_command_cannot_uninstall_from_an_assumed_profile(self):
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "uninstall_web_app") as run:
            self.window.uninstall(self.edge)
            self.assertIsNone(self.dialogs[-1].get_widget_for_response(Gtk.ResponseType.OK))
            self.respond(Gtk.ResponseType.OK)
            run.assert_not_called()
        self.assertTrue(self.edge.desktop_path.exists())

    def test_close_during_uninstall_and_remaining_desktop_warning(self):
        w = self.window
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(w, "_background") as background:
            w.uninstall(self.chrome)
            self.respond(Gtk.ResponseType.OK)
            self.assertTrue(w._on_close())
            self.assertFalse(w.disposed)
            self.assertTrue(w.overlay.get_sensitive())
            self.assertTrue(w.web_status.get_reveal_child())
            self.assertFalse(w.rows[self.chrome.desktop_id].get_sensitive())
            self.assertTrue(w.rows[self.edge.desktop_id].get_sensitive())
            self.assertFalse(w.job_action.get_visible())
            finish = background.call_args.args[1]
        self.chrome.desktop_path.unlink()
        finish("同名桌面文件仍在，管家已保留", None)
        wait_for(lambda: not w.scanning)
        self.assertIn("同名桌面文件仍在", w.status.get_text())
        self.assertFalse(w._web_uninstalling)
        self.assertTrue(w.overlay.get_sensitive())

    def test_browser_failure_never_claims_success_or_trashes_an_entry(self):
        w = self.window
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "uninstall_web_app", side_effect=OSError("窗口已更改")) as run:
            w.uninstall(self.chrome)
            self.respond(Gtk.ResponseType.OK)
            wait_for(lambda: not w._busy and not w.scanning)
            self.assertFalse(self.dialogs)
            self.assertEqual(w.job_text.get_text(), "窗口已更改")
            w.job_action.emit("clicked")
            self.assertEqual(self.dialogs[-1].get_widget_for_response(Gtk.ResponseType.OK).get_label(), "重试卸载")
            self.respond(Gtk.ResponseType.CANCEL)
            run.assert_called_once()
        self.assertNotIn("已卸载", w.status.get_text())
        self.assertTrue(w.overlay.get_sensitive())
        self.assertTrue(self.chrome.desktop_path.exists())
        self.assertFalse(list(self.trash.iterdir()))
        self.clipboard.set.assert_not_called()

    def test_waiting_blocks_only_target_and_can_be_cancelled_after_refresh(self):
        w = self.window
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "browser_in_use", return_value=True), \
                patch.object(manager, "uninstall_web_app") as run:
            w.uninstall(self.chrome)
            self.assertEqual(self.dialogs[-1].get_widget_for_response(Gtk.ResponseType.OK).get_label(), "退出后卸载")
            self.respond(Gtk.ResponseType.OK)
            self.assertTrue(w._web_watch)
            self.assertTrue(w._web_tick())
            self.assertFalse(w._web_uninstalling)
            self.assertTrue(w.overlay.get_sensitive())
            self.assertIn("等待 Chrome 退出", w.job_title.get_text())
            self.assertEqual(w.job_action.get_label(), "取消等待")
            w.set_grid(True)
            w.refresh(background=False)
            self.assertFalse(w.tiles[self.chrome.desktop_id].get_sensitive())
            w._select_visible()
            self.assertEqual(w.selected_ids, {self.edge.desktop_id})
            w.search.set_text("Chrome")
            w.search.emit("activate")
            w.toggle_shortcut(self.chrome)
            self.assertFalse(self.dialogs)
            self.assertFalse(list(self.desktop.iterdir()))
            w.job_action.emit("clicked")
            self.assertFalse(w._busy or w._web_watch or w.web_status.get_reveal_child())
            self.assertTrue(w.tiles[self.chrome.desktop_id].get_sensitive())
            self.assertEqual(w.search.get_text(), "Chrome")
            run.assert_not_called()

    def test_app_close_cancels_pending_uninstall(self):
        w = self.window
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "browser_in_use", return_value=True), \
                patch.object(manager, "uninstall_web_app") as run:
            w.uninstall(self.chrome)
            self.respond(Gtk.ResponseType.OK)
            self.assertFalse(w._on_close())
            self.assertFalse(w._web_job or w._web_watch)
            run.assert_not_called()
        self.assertTrue(self.chrome.desktop_path.exists())

    def test_last_app_keeps_web_page_and_result_visible_until_return(self):
        w = self.window
        self.edge.desktop_path.unlink()
        w.refresh(background=False)
        w.select_view("all")
        w.lookup_action("web").activate(None)
        self.assertEqual(w.view, "web")
        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "uninstall_web_app", side_effect=lambda e, _: e.desktop_path.unlink()):
            w.uninstall(self.chrome)
            self.respond(Gtk.ResponseType.OK)
            wait_for(lambda: not w._busy and not w.scanning)
        self.assertEqual(w.view, "web")
        self.assertEqual(w.pages.get_visible_child_name(), "empty")
        self.assertEqual(w.empty_title.get_text(), "暂无网页应用")
        self.assertTrue(w.nav_buttons["web"].get_visible())
        self.assertTrue(w._toast_pending)
        w._dismiss()
        self.assertFalse(w._toast_pending)

    def test_profile_reopened_during_launch_waits_then_completes_once(self):
        w = self.window
        def work(entry, plan):
            if run.call_count == 1:
                raise manager.BrowserInUse()
            entry.desktop_path.unlink()

        with patch.object(manager, "web_browser_command", return_value=["browser"]), \
                patch.object(manager, "uninstall_web_app", side_effect=work) as run:
            w.uninstall(self.chrome)
            self.respond(Gtk.ResponseType.OK)
            wait_for(lambda: w._web_watch)
            wait_for(lambda: not w._busy and not w.scanning)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0], run.call_args_list[1])
            self.assertFalse(w.web_status.get_reveal_child())
            self.assertFalse(self.dialogs)
            self.assertEqual(w.shown, [self.edge])

    def test_missing_browser_resources_suggest_cleanup_without_removing_anything(self):
        resources = self.root / "google-chrome/Default/Web Applications/Manifest Resources"
        resources.mkdir(parents=True)
        w = self.window
        w.refresh(background=False)
        row = w.rows[self.chrome.desktop_id]
        self.assertTrue(row.stale)
        self.assertEqual(row.uninstall_button.get_label(), "清理")
        self.assertFalse(row.shortcut_button.get_sensitive())
        row.uninstall_button.emit("clicked")
        self.respond(Gtk.ResponseType.CANCEL)
        self.assertTrue(self.chrome.desktop_path.exists())
        (resources / APP_ID).mkdir()
        w.refresh(background=False)
        self.assertFalse(w.rows[self.chrome.desktop_id].stale)

    def test_ambiguous_desktop_disables_native_uninstall(self):
        foreign = self.desktop / self.chrome.desktop_id
        foreign.write_text("重要的同名文件")
        with patch.object(manager, "web_browser_command", return_value=["browser"]):
            self.window.uninstall(self.chrome)
            self.assertIsNone(self.dialogs[-1].get_widget_for_response(Gtk.ResponseType.OK))
            self.respond(Gtk.ResponseType.APPLY)
            wait_for(lambda: not self.window.scanning)
        self.assertEqual(foreign.read_text(), "重要的同名文件")


if __name__ == "__main__":
    unittest.main()
