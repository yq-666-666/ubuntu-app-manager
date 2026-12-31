"""交互回归测试。所有文件、收藏和桌面均在临时目录中，系统卸载始终被替换。"""

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app_manager as manager
import catalog
import cli_tools
import operations
from app_manager import Gdk, Gio, GLib, Gtk


def wait_for(condition):
    context = GLib.MainContext.default()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if condition():
            return
        context.iteration(False)
        time.sleep(.006)
    raise AssertionError("等候界面状态更新超时")


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class ManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not GLib.get_prgname():
            GLib.set_prgname("app-manager-tests")
        cls.app = Gtk.Application(application_id="org.local.AppManager.InteractionTests", flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.desktop = self.home / "桌面"
        self.desktop.mkdir()
        self.trash = self.home / "Trash"
        self.trash.mkdir()
        self.menu = self.home / "applications"
        self.menu.mkdir()
        self.apps = []
        for app_id, name in (("alpha", "Alpha"), ("beta", "Beta 工具"), ("gamma", "Gamma 工具")):
            path = self.menu / f"{app_id}.desktop"
            path.write_text(f"[Desktop Entry]\nName={name}\nType=Application\nExec=/bin/true\n")
            entry = catalog._load_desktop(path, {})
            self.apps.append(entry)
        self.apps[1].source, self.apps[1].package = "apt", "beta"
        self.pending = None

        def capture(dialog):
            self.pending = dialog

        def trash(file):
            path = Path(file.get_path())
            self.assertEqual(path.parent, self.desktop)
            path.rename(self.trash / path.name)
            return True

        for change in (
            patch.object(manager, "desktop_directory", return_value=self.desktop),
            patch.object(manager, "discover_apps", return_value=self.apps),
            patch.object(manager.ConfirmDialog, "present", capture),
            patch.object(operations, "settings_path", side_effect=lambda name: self.home / name),
            patch.object(catalog, "HOME", self.home),
            patch.object(cli_tools, "_APT_ROOT", self.home),
            patch.object(operations, "USER_APPLICATIONS", self.menu),
            patch.object(Gio.File, "set_attribute_string", return_value=True),
            patch.object(Gio.File, "trash", trash),
            patch.object(manager.subprocess, "run", side_effect=AssertionError("测试必须隔离卸载命令")),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.win = manager.AppManagerWindow(self.app)
        self.addCleanup(self.win.close)

    def respond(self, ok):
        self.assertIsNotNone(self.pending)
        self.pending.response(Gtk.ResponseType.OK if ok else Gtk.ResponseType.CANCEL)
        self.pending = None

    def test_desktop_application_id_is_valid_and_project_specific(self):
        self.assertTrue(Gio.Application.id_is_valid(manager.APPLICATION_ID))
        self.assertEqual(manager.AppManager().get_application_id(), manager.APPLICATION_ID)
        self.assertNotIn("example", manager.APPLICATION_ID)

    def test_about_dialog_links_to_the_source_and_identifies_the_license(self):
        self.win._about()
        dialog, = (w for w in Gtk.Window.list_toplevels()
                   if isinstance(w, Gtk.AboutDialog) and w.get_transient_for() == self.win)
        self.addCleanup(dialog.destroy)
        self.assertEqual(dialog.get_website(), manager.PROJECT_URL)
        self.assertEqual(dialog.get_version(), manager.VERSION)
        self.assertEqual(dialog.get_license_type(), Gtk.License.MIT_X11)

    def add_cli(self, *, native=False):
        path = self.home / (".gemini/bin/agy" if native else "tools/demo")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\x7fELFfixture")
        path.chmod(0o755)
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / path.name).symlink_to(path)
        if native:
            path.with_name("agy.version.json").write_text(json.dumps({
                "schemaVersion": 1, "version": "1.2.3", "size": path.stat().st_size,
                "ino": path.stat().st_ino, "mtimeMs": path.stat().st_mtime_ns / 1e6,
            }))
        else:
            (bin_dir / "tester").symlink_to(path)
        tool, = cli_tools.discover(self.home, "/usr/bin")
        entry = catalog._cli_entry(tool)
        self.apps.append(entry)
        self.win.refresh(background=False)
        return entry

    def test_cli_search_enter_grid_and_bulk_desktop_operations(self):
        w = self.win
        entry = self.add_cli()
        row = w.rows[entry.desktop_id]
        self.assertIsNone(row.missing)
        self.assertFalse(row.check.get_visible())
        self.assertEqual(row.shortcut_button.get_label(), "复制命令")
        self.assertEqual(row.open_button.get_label(), "详情")
        self.assertEqual(w.nav_counts["cli"].get_text(), "1")
        self.assertEqual(w.nav_counts["missing"].get_text(), "3")
        w._select_visible()
        self.assertNotIn(entry.desktop_id, w.selected_ids)
        self.assertEqual(len(w._targets(remove=False)), 3)
        w.clear_selection()
        w.select_view("missing")
        self.assertNotIn(entry, w.shown)
        w.activate_action("win.cli", None)
        self.assertEqual(w.shown, [entry])
        self.assertFalse(w.select_all.get_visible())
        w._select_visible()
        self.assertFalse(w.selected_ids)
        w.search.set_text("tester")
        with patch.object(w, "get_clipboard") as clipboard, patch.object(manager, "open_application") as opened:
            w.search.emit("activate")
            clipboard.return_value.set.assert_called_once_with("tester")
            w.set_grid(True)
            self.assertFalse(w.tiles[entry.desktop_id].check.get_visible())
            w.tiles[entry.desktop_id].shortcut_button.emit("clicked")
            self.assertEqual(clipboard.return_value.set.call_count, 2)
            opened.assert_not_called()
        self.assertIsNone(operations.uninstall_command(entry))
        self.assertEqual(w.row_menu(entry)[-1][0], "如何卸载")
        self.assertFalse(list(self.desktop.iterdir()))

    def test_exact_command_precedes_partial_matches_and_enter_only_copies(self):
        w = self.win
        for name, command in (("brightnessctl", "brightnessctl"), ("GitHub CLI", "gh")):
            path = Path("/usr/bin") / command
            tool = cli_tools.CliTool(name, command, path, path, (command,), "1.0", "APT / DEB", command)
            self.apps.append(catalog._cli_entry(tool))
        gh = self.apps[-1]
        w.refresh(background=False)
        self.assertNotIn(gh, w.shown)
        w.search.set_text("gh")
        self.assertEqual(w.shown, [gh])
        w.search.set_text("g")
        self.assertNotIn(gh, w.shown)
        with patch.object(w, "get_clipboard") as clipboard, patch.object(manager, "open_application") as opened:
            for view in ("cli", "all"):
                w.select_view(view)
                w.search.set_text("GH")
                self.assertEqual(w.shown, [gh, self.apps[-2]])
                w.search.emit("activate")
                clipboard.return_value.set.assert_called_once_with("gh")
                clipboard.reset_mock()
                opened.assert_not_called()

    def test_external_apt_install_and_removal_refresh_the_open_cli_search(self):
        dpkg = self.home / "var/lib/dpkg"
        (dpkg / "info").mkdir(parents=True)
        status = dpkg / "status"
        status.touch()
        states = self.home / "var/lib/apt/extended_states"
        states.parent.mkdir()
        states.touch()

        def scan():
            return [catalog._cli_entry(tool) for tool in cli_tools.discover(self.home)]

        with patch.object(manager, "APPLICATION_DIRS", []), patch.object(manager, "appimage_dirs", return_value=()), \
                patch.object(manager, "discover_apps", side_effect=scan):
            w = manager.AppManagerWindow(self.app, async_load=True)
            self.addCleanup(w.close)
            wait_for(lambda: not w.scanning)
            w.select_view("cli")
            w.search.set_text("gh")
            self.assertFalse(w.shown)
            program = self.home / "usr/bin/gh"
            program.parent.mkdir(parents=True)
            program.touch(mode=0o755)
            (dpkg / "info/gh.list").write_text("/usr/bin/gh\n")
            pending = dpkg / "status-new"
            pending.write_text("Package: gh\nStatus: install ok installed\nVersion: 2.4.0\n\n")
            pending.replace(status)
            wait_for(lambda: bool(w.shown))
            self.assertEqual([entry.cli.path for entry in w.shown], [program])
            status.write_text("")
            wait_for(lambda: not w.shown)
            self.assertEqual(w.search.get_text(), "gh")

    def test_home_shows_added_desktop_apps_and_retains_full_search_and_update_targets(self):
        w = self.win
        self.apps[1].preinstalled = True
        entry = self.add_cli()
        self.assertEqual(w.view, "personal")
        self.assertTrue(w.nav_buttons["personal"].get_active())
        self.assertEqual(w.heading.get_text(), "自己安装")
        self.assertEqual(w.shown, [self.apps[0], self.apps[2]])
        self.assertEqual(w.nav_counts["all"].get_text(), "4")
        self.assertEqual(w.nav_counts["personal"].get_text(), "2")
        self.assertEqual(w.nav_counts["system"].get_text(), "1")
        self.assertEqual(w.nav_counts["cli"].get_text(), "1")
        self.assertEqual({target.package for target in w.updates.groups}, {"beta"})
        w.search.set_text("Beta")
        self.assertFalse(w.shown)
        w.reset.emit("clicked")
        self.assertEqual(w.shown, [self.apps[1]])
        w.search.set_text("")
        w.nav_buttons["system"].emit("clicked")
        self.assertEqual(w.shown, [self.apps[1]])
        w.set_grid(True)
        w.refresh(background=False)
        self.assertEqual(w.view, "system")
        self.assertTrue(w.tiles["beta.desktop"].get_visible())
        w.activate_action("win.all", None)
        self.assertEqual(len(w.shown), 4)
        self.assertIn(entry, w.shown)
        w.select_view("apt")
        self.assertEqual(w.shown, [self.apps[1]])

    def test_native_cli_update_and_uninstall_cancel_and_revalidate(self):
        w = self.win
        entry = self.add_cli(native=True)
        with patch.dict("os.environ", HOME=str(self.home), PATH="/usr/bin:/bin"):
            w.select_view("cli")
            w.rows[entry.desktop_id].open_button.emit("clicked")
            self.assertIn("更新", self.pending.get_title())
            self.respond(False)
            w.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            detail = self.pending.get_content_area().get_last_child().get_child().get_child().get_text()
            self.assertIn(str(entry.cli.entrypoint), detail)
            self.assertIn(str(entry.cli.path), detail)
            self.respond(False)
            w.update_cli(entry)
            entry.cli.path.write_bytes(b"\x7fELFother")
            self.respond(True)
            wait_for(lambda: not w._busy and not w.scanning)
            self.assertIn("已变化", w.status.get_text())
            self.assertTrue(entry.cli.path.exists())
            manager.subprocess.run.assert_not_called()

    def test_cli_running_before_or_after_confirmation_keeps_program_and_records(self):
        entry = self.add_cli(native=True)
        tool = entry.cli
        proc = self.home / "proc/8500000"
        proc.mkdir(parents=True)
        exe = proc / "exe"
        with patch.dict("os.environ", HOME=str(self.home), PATH="/usr/bin:/bin"), \
                patch.object(manager.running_apps, "_PROC", proc.parent):
            exe.symlink_to(tool.path)
            self.win.uninstall(entry)
            wait_for(lambda: not self.win._busy)
            self.assertIsNone(self.pending)
            self.assertIn("仍在运行", self.win.status.get_text())
            exe.unlink()
            self.win.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            exe.symlink_to(tool.path)
            self.respond(True)
            wait_for(lambda: not self.win._busy and not self.win.scanning)
            self.assertIn("仍在运行", self.win.status.get_text())
            self.assertTrue(all(p.exists() for p in tool.removal_files))
            manager.subprocess.run.assert_not_called()

    def test_category_choice_is_personal_persistent_and_reversible(self):
        w = self.win
        entry = self.apps[1]
        command = operations.uninstall_command(entry)
        target = manager.target_for(entry)
        self.assertEqual(entry.category, "personal")

        def choose(text):
            item, = [item for item in w.row_menu(entry) if item and item[0].startswith(text)]
            item[2]()

        choose("归到“系统自带”")
        self.assertNotIn(entry, w.shown)
        self.assertEqual(w.nav_counts["system"].get_text(), "1")
        self.assertEqual(operations.load_categories(), {entry.desktop_id: "system"})
        self.assertEqual(operations.uninstall_command(entry), command)
        self.assertEqual(manager.target_for(entry), target)
        self.assertIsNone(entry.preinstalled)
        self.assertTrue(entry.matches("系统自带 beta"))
        w.select_view("system")
        self.assertEqual(w.shown, [entry])
        entry.category_override = None
        w.refresh(background=False)
        self.assertEqual(w.shown, [entry])
        choose("恢复自动分类")
        self.assertEqual(operations.load_categories(), {})
        self.assertEqual(w.shown, [])
        w.select_view("personal")
        with patch.object(manager, "save_categories", side_effect=OSError("只读")):
            choose("归到“系统自带”")
            self.assertIn(entry, w.shown)
            self.assertIn("只读", w.status.get_text())
        cli = self.add_cli()
        self.assertFalse(any(item and "归到" in item[0] for item in w.row_menu(cli)))

    def test_menu_keeps_keyboard_and_pointer_available_to_other_apps(self):
        w = self.win
        w.present()
        more = w.rows["alpha.desktop"].more
        wait_for(more.get_mapped)
        display = w.get_display()
        seat = display.get_default_seat()

        def check_menu(button):
            button.emit("clicked")
            menu = w.menus.current
            wait_for(menu.get_mapped)
            self.assertEqual(menu.get_native(), w)
            self.assertFalse(display.device_is_grabbed(seat.get_keyboard()))
            self.assertFalse(display.device_is_grabbed(seat.get_pointer()))
            self.assertTrue(w.get_focus().is_ancestor(menu))
            button.emit("clicked")
            wait_for(lambda: not menu.get_mapped())

        for button in (more, w.order, w.main_button):
            check_menu(button)
        w.set_grid(True)
        check_menu(w.tiles["alpha.desktop"].more)

    def test_only_current_menu_can_activate_an_action(self):
        w = self.win
        w.present()
        first, second = w.rows["alpha.desktop"].more, w.rows["beta.desktop"].more
        wait_for(first.get_mapped)
        first.emit("clicked")
        old = w.menus.current
        second.emit("clicked")
        current = w.menus.current
        self.assertFalse(first.get_active())
        self.assertFalse(old.get_mapped())
        with patch.object(w, "_details") as details:
            old.get_first_child().emit("clicked")
            details.assert_not_called()
            self.assertEqual(w.menus.current, current)
            current.get_first_child().emit("clicked")
            details.assert_called_once_with(self.apps[1])
        self.assertFalse(second.get_active())
        self.assertIsNone(w.menus.current)

    def test_global_shortcut_and_switching_to_another_window(self):
        w = self.win
        w.present()
        wait_for(w.order.get_mapped)
        w.order.emit("clicked")
        original = w.menus.current
        with patch.object(w, "is_active", return_value=False) as active:
            w.menus._active_changed(w)
            active.return_value = True
            w.menus._active_changed(w)
            self.assertEqual(w.menus.current, original)
            self.assertFalse(w.menus._blur_timeout)
            active.return_value = False
            w.menus._active_changed(w)
            w.main_button.emit("clicked")
            self.assertFalse(w.menus._blur_timeout)
            self.assertTrue(w.main_button.get_active())
            w.menus._active_changed(w)
            wait_for(lambda: w.menus.current is None)
            self.assertFalse(w.main_button.get_active())

    def test_menu_closes_before_search_or_selection_and_on_view_changes(self):
        w = self.win
        w.present()
        w.search.set_text("工具")
        row = w.rows["beta.desktop"]
        row.check.set_active(True)
        wait_for(row.more.get_mapped)
        row.more.set_active(True)
        menu = w.menus.current
        wait_for(menu.get_mapped)
        w._escape()
        self.assertFalse(menu.get_mapped())
        self.assertEqual(w.search.get_text(), "工具")
        self.assertEqual(w.selected_ids, {"beta.desktop"})
        row.more.set_active(True)
        w._focus_search()
        self.assertIsNone(w.menus.current)
        row.more.set_active(True)
        w.set_grid(True)
        self.assertIsNone(w.menus.current)
        w.set_grid(False)
        row.more.set_active(True)
        w.refresh(background=False)
        self.assertIsNone(w.menus.current)

    def test_selection_survives_search_and_grid_without_hidden_writes(self):
        w = self.win
        w.rows["alpha.desktop"].check.set_active(True)
        self.assertTrue(w.select_all.get_inconsistent())
        w.search.set_text("工具")
        w.set_grid(True)
        w.tiles["beta.desktop"].check.set_active(True)
        self.assertTrue(w.rows["beta.desktop"].check.get_active())
        self.assertIn("1 项未显示", w.selection_text.get_text())
        w.bulk_shortcut()
        self.assertIn("不在当前筛选", self.pending.get_content_area().get_first_child().get_text())
        self.respond(False)
        self.assertFalse(list(self.desktop.iterdir()))
        self.assertEqual(len(w.selected_ids), 2)
        w.bulk_shortcut()
        self.respond(True)
        wait_for(lambda: w.overlay.get_sensitive())
        self.assertEqual({p.stem for p in self.desktop.iterdir()}, {"alpha", "beta"})
        self.assertFalse(w.selected_ids)
        self.assertEqual(w.nav_counts["desktop"].get_text(), "2")
        w.search.set_text("")
        w.select_view("desktop")
        w.select_all.set_active(True)
        w.bulk_remove_shortcuts()
        self.respond(True)
        wait_for(lambda: w.overlay.get_sensitive())
        self.assertEqual(len(list(self.trash.iterdir())), 2)
        self.assertFalse(list(self.desktop.iterdir()))
        self.assertEqual(len(list(self.menu.iterdir())), 3)
        self.assertEqual(w.pages.get_visible_child_name(), "empty")

    def test_select_all_operates_only_on_matching_apps(self):
        w = self.win
        w.search.set_text("工具")
        w._select_visible()
        self.assertEqual(w.selected_ids, {"beta.desktop", "gamma.desktop"})
        w.search.set_text("Beta")
        w._select_visible()
        self.assertEqual(w.selected_ids, {"gamma.desktop"})
        w._escape()
        self.assertEqual(w.search.get_text(), "")
        w._escape()
        self.assertFalse(w.selected_ids)

    def test_search_enter_uses_latest_text_and_never_guesses_ambiguous_result(self):
        w = self.win
        with patch.object(w, "launch") as launch:
            w.search.set_text("工具")
            w.search.emit("activate")
            launch.assert_not_called()
            w.search.set_text("Gamma")
            w.search.emit("activate")
            launch.assert_called_once_with(self.apps[2])
        w.select_view("apt")
        self.assertEqual(w.pages.get_visible_child_name(), "empty")
        self.assertIn("在全部应用中搜索", w.reset.get_label())
        w.reset.emit("clicked")
        self.assertEqual(w.shown, [self.apps[2]])
        self.assertEqual(w.search.get_text(), "Gamma")
        w.search.set_text("no-such-match")
        self.assertEqual(w.reset.get_label(), "查看全部应用")
        w.reset.emit("clicked")
        self.assertEqual(len(w.shown), 3)

    def test_favorites_and_layout_are_local_and_persistent(self):
        w = self.win
        w.rows["alpha.desktop"].star.emit("clicked")
        w.grid_button.emit("clicked")
        w._set_sort(1)
        self.assertEqual(w.shown[0].name, "Gamma 工具")
        self.assertEqual(operations.load_view(), (True, 1))
        self.assertEqual(operations.load_favorites(), {"alpha.desktop"})
        w.select_view("starred")
        self.assertEqual(w.shown, [self.apps[0]])
        w.tiles["alpha.desktop"].star.emit("clicked")
        self.assertFalse(w.shown)
        self.assertEqual(operations.load_favorites(), set())

    def test_case_difference_and_external_change_update_filtered_views(self):
        w = self.win
        if not w.desktop_monitor:
            self.skipTest("文件系统不支持目录监视")
        w.select_view("desktop")
        path = self.desktop / "Alpha.desktop"
        path.write_bytes(self.apps[0].desktop_path.read_bytes())
        wait_for(lambda: len(w.shown) == 1)
        self.assertEqual(w.rows["alpha.desktop"].version.path, path)
        self.assertEqual(w.nav_counts["missing"].get_text(), "2")
        w.rows["alpha.desktop"].shortcut_button.emit("clicked")
        self.respond(True)
        self.assertFalse(path.exists())
        self.assertTrue(self.apps[0].desktop_path.exists())
        self.assertFalse(w.shown)

    def test_unintegrated_appimage_requires_approval_and_detects_replacement(self):
        downloads = self.home / "下载"
        downloads.mkdir()
        image = downloads / "Test 100%.AppImage"
        image.write_bytes(b"not an executable")
        entry = catalog._appimage_entry(image)
        self.apps.append(entry)
        w = self.win
        w.refresh(background=False)
        with patch.object(operations.subprocess, "Popen") as run:
            w.launch(entry)
            self.respond(False)
            self.assertFalse(image.stat().st_mode & 0o111)
            w.launch(entry)
            other = downloads / "replace"
            other.write_bytes(b"replacement")
            other.replace(image)
            self.respond(True)
            run.assert_not_called()
            self.assertFalse(image.stat().st_mode & 0o111)
        w.toggle_shortcut(entry)
        self.respond(False)
        self.assertFalse(list(self.desktop.iterdir()))
        w.integrate(entry)
        self.respond(True)
        self.assertTrue((self.menu / entry.desktop_id).exists())
        self.assertTrue(image.stat().st_mode & 0o100)
        wait_for(lambda: not w.scanning)

    def make_removable_appimage(self, *, external=False):
        folder = self.home / "下载"
        folder.mkdir()
        image = folder / "示例 100%.AppImage"
        image.write_bytes(b"test application")
        raw = catalog._appimage_entry(image)
        if external:
            (self.menu / "external.desktop").write_text(operations.desktop_content(raw))

        def move(file):
            src = Path(file.get_path())
            self.assertIn(src.parent, (folder, self.menu, self.desktop))
            src.rename(self.trash / (src.parent.name + "-" + src.name))
            return True

        for change in (
            patch.multiple(catalog, USER_APPLICATIONS=self.menu, APPLICATION_DIRS=[self.menu]),
            patch.object(catalog, "appimage_dirs", return_value=(folder,)),
            patch.object(Gio.File, "trash", move),
            patch.object(manager, "discover_apps", side_effect=catalog.discover_apps),
        ):
            change.start()
            self.addCleanup(change.stop)
        entry = next(e for e in catalog.discover_apps() if e.source == "appimage")
        shortcut = self.desktop / entry.desktop_id
        shortcut.write_text(operations.desktop_content(entry))
        self.win.refresh(background=False)
        return entry, image, shortcut

    def start_temporary_program(self, program):
        child = subprocess.Popen([str(program), "30"])
        self.addCleanup(child.wait, timeout=3)
        self.addCleanup(child.terminate)
        return child

    def test_appimage_running_before_confirmation_keeps_file_and_shortcut(self):
        entry, image, shortcut = self.make_removable_appimage()
        shutil.copy2("/usr/bin/sleep", image)
        child = self.start_temporary_program(image)
        self.win.uninstall(entry)
        wait_for(lambda: not self.win._busy)
        self.assertIsNone(self.pending)
        self.assertIn("仍在运行", self.win.status.get_text())
        self.assertTrue(image.exists() and shortcut.exists())
        self.assertIsNone(child.poll())

    def test_newly_started_appimage_stops_before_moving_any_files(self):
        entry, image, shortcut = self.make_removable_appimage()
        shutil.copy2("/usr/bin/sleep", image)
        self.win.uninstall(entry)
        wait_for(lambda: self.pending is not None)
        child = self.start_temporary_program(image)
        self.respond(True)
        wait_for(lambda: not self.win._busy and not self.win.scanning)
        self.assertTrue(image.exists() and shortcut.exists())
        self.assertFalse(list(self.trash.iterdir()))
        self.assertIn("仍在运行", self.win.status.get_text())
        self.assertIsNone(child.poll())

    def test_appimage_row_grid_and_confirmation_keep_favorites_until_success(self):
        w = self.win
        entry, image, shortcut = self.make_removable_appimage()
        row = w.rows[entry.desktop_id]
        w.toggle_favorite(entry)
        row.check.set_active(True)
        row.more.emit("clicked")
        w.menus.current.get_last_child().emit("clicked")
        wait_for(lambda: self.pending is not None)
        self.assertIn("卸载", self.pending.get_title())
        detail = self.pending.get_content_area().get_last_child().get_child().get_child().get_text()
        self.assertIn(str(image), detail)
        self.assertIn(str(shortcut), detail)
        self.respond(False)
        self.assertTrue(image.exists() and shortcut.exists())
        self.assertIn(entry.desktop_id, w.selected_ids)
        self.assertIn(entry.desktop_id, operations.load_favorites())
        w.select_view("appimage")
        self.assertTrue(row.uninstall_button.get_visible())
        row.uninstall_button.emit("clicked")
        wait_for(lambda: self.pending is not None)
        self.respond(False)
        w.set_grid(True)
        w.tiles[entry.desktop_id].more.emit("clicked")
        w.menus.current.get_last_child().emit("clicked")
        wait_for(lambda: self.pending is not None)
        self.respond(True)
        wait_for(lambda: not w._busy and not w.scanning)
        self.assertFalse(image.exists() or shortcut.exists())
        self.assertNotIn(entry.desktop_id, w.rows)
        self.assertNotIn(entry.desktop_id, w.selected_ids)
        self.assertNotIn(entry.desktop_id, operations.load_favorites())
        self.assertIn("回收站", w.status.get_text())
        self.assertEqual(len(list(self.trash.iterdir())), 2)
        manager.subprocess.run.assert_not_called()

    def test_appimage_cannot_be_removed_if_changed_during_confirmation(self):
        w = self.win
        entry, image, shortcut = self.make_removable_appimage()
        w.uninstall(entry)
        wait_for(lambda: self.pending is not None)
        changed = self.home / "new"
        changed.write_bytes(b"replacement")
        changed.replace(image)
        self.respond(True)
        wait_for(lambda: not w._busy and not w.scanning)
        self.assertIn("卸载未完成", w.status.get_text())
        self.assertTrue(shortcut.exists())
        self.assertEqual(image.read_bytes(), b"replacement")
        self.assertTrue(w.rows[entry.desktop_id].get_sensitive())
        self.assertFalse(list(self.trash.iterdir()))

    def test_appimage_uninstall_locks_only_the_target_until_completion(self):
        w = self.win
        entry, image, shortcut = self.make_removable_appimage()
        w.toggle_selection(entry, True)
        w.set_grid(True)
        w.uninstall(entry)
        wait_for(lambda: self.pending is not None)
        with patch.object(w, "_background") as job:
            self.respond(True)
            job.assert_called_once()
            self.assertTrue(job.call_args.kwargs["keep_alive"])
            self.assertTrue(w._on_close())
            self.assertFalse(w.disposed)
            self.assertFalse(w.rows[entry.desktop_id].get_sensitive())
            self.assertFalse(w.tiles[entry.desktop_id].get_sensitive())
            self.assertTrue(w.rows["alpha.desktop"].get_sensitive())
            self.assertFalse(w._targets(remove=True))
            w.uninstall(entry)
            self.assertIsNone(self.pending)
            w._select_visible()
            self.assertTrue(w.select_all.get_active())
            w._select_visible()
            self.assertEqual(w.selected_ids, {entry.desktop_id})
            self.assertTrue(image.exists() and shortcut.exists())
        work, complete = job.call_args.args
        complete(work(), None)
        wait_for(lambda: not w._busy and not w.scanning)
        self.assertFalse(image.exists() or shortcut.exists())
        self.assertFalse(w.selected_ids)

    def test_external_appimage_must_be_chosen_and_confirmed_separately(self):
        w = self.win
        entry, image, shortcut = self.make_removable_appimage(external=True)
        chooser = Mock()
        with patch.object(Gtk.FileChooserNative, "new", return_value=chooser):
            for chosen in (None, self.home / "different.AppImage", image):
                w.uninstall(entry)
                respond = chooser.connect.call_args.args[1]
                self.assertIsNone(self.pending)
                chooser.get_file.return_value = Gio.File.new_for_path(str(chosen)) if chosen else None
                respond(chooser, Gtk.ResponseType.ACCEPT if chosen else Gtk.ResponseType.CANCEL)
                self.assertIsNone(w._appimage_chooser)
        self.assertTrue(image.exists() and shortcut.exists() and entry.desktop_path.exists())
        wait_for(lambda: self.pending is not None)
        self.respond(True)
        wait_for(lambda: not w._busy and not w.scanning)
        self.assertFalse(image.exists() or shortcut.exists() or entry.desktop_path.exists())

    def test_apt_preview_changed_stops_before_invoking_uninstaller(self):
        entry = self.apps[1]
        with patch.object(manager, "preview_apt_removal", side_effect=[["beta"], ["beta", "extra"]]), \
                patch.object(manager.shutil, "which", return_value="/usr/bin/pkexec"):
            self.win.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            self.respond(True)
            wait_for(lambda: not self.win._busy and not self.win.scanning)
            self.assertIn("已停止卸载", self.win.status.get_text())
            manager.subprocess.run.assert_not_called()

    def test_running_apt_main_program_behind_a_launcher_prevents_confirmation(self):
        entry = self.apps[1]
        binary = self.home / "actual-app"
        shutil.copy2("/usr/bin/sleep", binary)
        info = self.home / "var/lib/dpkg/info"
        info.mkdir(parents=True)
        (info / "beta.list").write_text(f"/usr/bin/beta-launcher\n{binary}\n")
        entry.exec_line = "/usr/bin/beta-launcher %U"
        child = self.start_temporary_program(binary)
        with patch.object(manager, "preview_apt_removal", return_value=["beta"]), \
                patch.object(manager.shutil, "which", return_value="/usr/bin/pkexec"):
            self.win.uninstall(entry)
            wait_for(lambda: not self.win._busy)
            self.assertIsNone(self.pending)
            self.assertIn(str(child.pid), self.win.status.get_text())
            manager.subprocess.run.assert_not_called()
            child.terminate()
            child.wait(timeout=3)
            self.win.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            self.respond(False)
            manager.subprocess.run.assert_not_called()

    def test_newly_started_related_apt_app_blocks_uninstall_before_pkexec(self):
        entry, related = self.apps[1:]
        related.source, related.package = "apt", "beta-extra"
        program = self.home / "related"
        shutil.copy2("/usr/bin/sleep", program)
        info = self.home / "var/lib/dpkg/info"
        info.mkdir(parents=True)
        (info / "beta-extra:amd64.list").write_text(f"{program}\n")
        with patch.object(manager, "preview_apt_removal", return_value=["beta", "beta-extra"]), \
                patch.object(manager.shutil, "which", return_value="/usr/bin/pkexec"):
            self.win.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            child = self.start_temporary_program(program)
            self.respond(True)
            self.assertFalse(self.win.rows[entry.desktop_id].get_sensitive())
            self.assertFalse(self.win.rows[related.desktop_id].get_sensitive())
            self.assertTrue(self.win.rows[self.apps[0].desktop_id].get_sensitive())
            wait_for(lambda: not self.win._busy and not self.win.scanning)
            self.assertIn("beta-extra", self.win.status.get_text())
            self.assertIn("仍在运行", self.win.status.get_text())
            self.assertTrue(self.win.rows[entry.desktop_id].get_sensitive())
            self.assertIsNone(child.poll())
            manager.subprocess.run.assert_not_called()

    def test_package_command_success_is_not_proof_of_removal(self):
        entry = self.apps[1]
        success = manager.subprocess.CompletedProcess([], 0, "", "")
        installed = manager.subprocess.CompletedProcess([], 0, "installed ok\n", "")
        with patch.object(manager, "preview_apt_removal", return_value=["beta"]), \
                patch.object(manager.subprocess, "run", side_effect=[success, installed]):
            self.win._execute_uninstall(entry, operations.uninstall_command(entry), ["beta"])
            wait_for(lambda: not self.win._busy and not self.win.scanning)
            self.assertIn("未确认卸载", self.win.status.get_text())

    def test_steam_preview_distinguishes_launcher_and_local_client(self):
        entry = self.apps[1]
        entry.name, entry.package = "Steam", "steam-launcher"
        with patch.object(manager, "preview_apt_removal", return_value=[entry.package]), \
                patch.object(manager.steam_cleanup, "require_stopped"), \
                patch.object(manager.shutil, "which", return_value="/usr/bin/pkexec"), \
                patch.object(self.win, "_confirm") as confirm:
            self.win.uninstall(entry)
            wait_for(lambda: not self.win._busy)
            message = confirm.call_args.args[1]
            self.assertIn("启动器", message)
            self.assertIn("本地客户端", message)
            self.assertIn("软件源", message)
            self.assertIn("purge", confirm.call_args.kwargs["detail"])
            manager.subprocess.run.assert_not_called()

    def test_steam_running_before_or_after_confirmation_blocks_package_removal(self):
        entry = self.apps[1]
        entry.name, entry.package = "Steam", "steam-launcher:amd64"
        busy = OSError("Steam 仍在运行")
        with patch.object(manager.steam_cleanup, "require_stopped", side_effect=[busy, None, busy]), \
                patch.object(manager, "preview_apt_removal", return_value=["steam-launcher"]) as preview, \
                patch.object(manager.shutil, "which", return_value="/usr/bin/pkexec"):
            self.win.uninstall(entry)
            wait_for(lambda: not self.win._busy)
            self.assertIn("仍在运行", self.win.status.get_text())
            self.assertIsNone(self.pending)
            preview.assert_not_called()
            self.win.uninstall(entry)
            wait_for(lambda: self.pending is not None)
            self.respond(True)
            wait_for(lambda: not self.win._busy and not self.win.scanning)
            self.assertIn("仍在运行", self.win.status.get_text())
            manager.subprocess.run.assert_not_called()

    def test_steam_cleanup_needs_separate_confirmation_and_can_be_found_again(self):
        w = self.win
        entry = self.apps[1]
        entry.name, entry.package = "Steam", "steam-launcher"
        plan = manager.steam_cleanup.SteamRemoval((), 1024 ** 3, 0)
        def uninstall(*args, **kwargs):
            self.apps.remove(entry)
            return manager.subprocess.CompletedProcess([], 0, "", "")

        with patch.object(manager.steam_cleanup, "client_exists", return_value=True), \
                patch.object(manager.steam_cleanup, "require_stopped"), \
                patch.object(manager.steam_cleanup, "plan_removal", return_value=plan), \
                patch.object(manager.steam_cleanup, "trash_steam") as trash, \
                patch.object(manager, "preview_apt_removal", return_value=[entry.package]), \
                patch.object(manager, "verify_package_removal", return_value=""), \
                patch.object(manager.subprocess, "run", side_effect=uninstall):
            self.assertFalse(w._has_steam_files())
            w._execute_uninstall(entry, operations.uninstall_command(entry), [entry.package])
            wait_for(lambda: self.pending is not None and not w.scanning)
            self.assertIn("清理 Steam 本地文件", self.pending.get_title())
            self.assertIn("登录信息", self.pending.get_content_area().get_first_child().get_text())
            self.respond(False)
            trash.assert_not_called()
            self.assertTrue(any(item and "Steam" in item[0] for item in w._main_menu()))
            w.search.set_text("Steam")
            w._filter()
            self.assertTrue(w.steam_files.get_visible())
            w.steam_files.emit("clicked")
            wait_for(lambda: self.pending is not None)
            self.respond(True)
            wait_for(lambda: not w._busy and not w.scanning)
            trash.assert_called_once_with(self.desktop, plan, purge_config=False)
            self.assertIn("回收站", w.status.get_text())
            w.search.set_text("no results")
            w._filter()
            self.assertFalse(w.steam_files.get_visible())

    def test_old_steam_configuration_cleanup_requires_a_separate_opt_in(self):
        plan = manager.steam_cleanup.SteamRemoval((), 32, 0, launcher_config=True)
        with patch.object(manager.steam_cleanup, "plan_removal", return_value=plan), \
                patch.object(manager.steam_cleanup, "trash_steam") as trash:
            for enabled in (False, True):
                self.win._inspect_steam()
                wait_for(lambda: self.pending is not None)
                option = self.pending.get_content_area().get_last_child()
                self.assertIsInstance(option, Gtk.CheckButton)
                self.assertFalse(option.get_active())
                option.set_active(enabled)
                self.respond(True)
                wait_for(lambda: not self.win._busy and not self.win.scanning)
                trash.assert_called_once_with(self.desktop, plan, purge_config=enabled)
                trash.reset_mock()

    def test_steam_uninstall_failure_or_auth_cancel_does_not_offer_cleanup(self):
        entry = self.apps[1]
        entry.name, entry.package = "Steam", "steam-launcher"
        with patch.object(manager.steam_cleanup, "require_stopped"), \
                patch.object(manager.steam_cleanup, "client_exists", return_value=True), \
                patch.object(self.win, "_inspect_steam") as inspect, \
                patch.object(self.win, "_show_info"), \
                patch.object(manager, "preview_apt_removal", return_value=[entry.package]), \
                patch.object(manager, "verify_package_removal") as verify:
            for result in (126, 100):
                with patch.object(manager.subprocess, "run",
                                  return_value=manager.subprocess.CompletedProcess([], result, "", "")):
                    self.win._execute_uninstall(entry, operations.uninstall_command(entry), [entry.package])
                    wait_for(lambda: not self.win._busy and not self.win.scanning)
            verify.assert_not_called()
            inspect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
