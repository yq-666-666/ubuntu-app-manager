"""更新页交互测试。虚构的目录和更新清单，禁止启动任何外部命令。"""
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import app_manager as manager
import catalog
from cli_npm import NpmPackage
from cli_tools import CliTool
from app_manager import Gdk, Gio, GLib, Gtk
from catalog import AppEntry
from tests.test_manager import wait_for
from update_model import Update, UpdateTarget
from update_view import confirmation
import updates


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class UpdateViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not GLib.get_prgname():
            GLib.set_prgname("app-manager-update-tests")
        cls.app = Gtk.Application(application_id="org.local.AppManager.UpdateTests",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.apps = [
            AppEntry("Editor", "edit.desktop", None, "/bin/true", "", "apt", "code"),
            AppEntry("Editor Help", "help.desktop", None, "/bin/true", "", "apt", "code"),
            AppEntry("IDE", "other.desktop", None, "/bin/true", "", "apt", "other-code"),
            AppEntry("Locked", "locked.desktop", None, "/bin/true", "", "apt", "held"),
            AppEntry("Offline", "local.desktop", None, "/bin/true", "", "apt", "local"),
            AppEntry("Photo", "snap.desktop", None, "/bin/true", "", "snap", "photo"),
        ]
        self.first = Update(UpdateTarget("apt", "code"), "1", "2", 4000000)
        self.other = Update(UpdateTarget("apt", "other-code"), "1", "2", 7000000)
        self.held = Update(UpdateTarget("apt", "held"), "1", "2", blocked="已锁定版本")
        self.report = updates.Report((self.first, self.other, self.held),
                                     (UpdateTarget("apt", "local"),), ("APT", "Snap"))
        self.pending = None
        self.check = Mock(side_effect=lambda _: self.report)
        self.run = Mock(return_value=updates.Result(1))
        self.refresh = Mock()
        self.prepare = Mock(side_effect=lambda items: updates.Plan(tuple(items), tuple(items)))

        def capture(dialog):
            self.pending = dialog

        for change in (
            patch.object(manager, "desktop_directory", return_value=Path(temp.name)),
            patch.object(manager, "discover_apps", return_value=self.apps),
            patch.object(manager, "load_view", return_value=(False, 0)),
            patch.object(manager, "load_favorites", return_value=set()),
            patch.object(manager.ConfirmDialog, "present", capture),
            patch.object(updates, "check_updates", self.check),
            patch.object(updates, "perform_updates", self.run),
            patch.object(updates, "refresh_sources", self.refresh),
            patch.object(updates, "prepare_updates", self.prepare),
            patch.object(manager.subprocess, "Popen", side_effect=AssertionError("不能启动真实更新程序")),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.w = manager.AppManagerWindow(self.app)
        self.addCleanup(self.w.close)
        self.panel = self.w.updates

    def open(self):
        self.w.activate_action("win.updates", None)
        wait_for(lambda: self.panel.report and not self.panel.stage)

    def respond(self, ok):
        wait_for(lambda: self.pending is not None)
        dialog, self.pending = self.pending, None
        dialog.response(Gtk.ResponseType.OK if ok else Gtk.ResponseType.CANCEL)

    def idle(self):
        wait_for(lambda: not self.panel.stage and not self.w.scanning and not self.w._busy)

    def test_navigation_and_independent_selection(self):
        w, panel = self.w, self.panel
        self.check.assert_not_called()
        w.rows["edit.desktop"].check.set_active(True)
        self.open()
        self.assertEqual(w.pages.get_visible_child_name(), "updates")
        self.assertFalse(w.batch.get_reveal_child())
        self.assertFalse(w.order.get_visible())
        self.assertEqual(len(panel.groups), 5)
        self.assertEqual(w.nav_counts["updates"].get_text(), "2")
        self.assertFalse(panel.rows[self.held.target].action.get_sensitive())
        self.assertFalse(panel.rows[self.held.target].check.get_sensitive())
        w._select_visible()
        self.assertEqual(panel.selected, {self.first.target, self.other.target})
        self.assertIn("11.0 MB", panel.summary.get_text())
        w.search.set_text("Help")
        self.assertEqual(panel.selected, {self.first.target})
        self.assertTrue(panel.select_all.get_active())
        panel.apply.emit("clicked")
        self.respond(False)
        self.prepare.assert_called_once_with((self.first,))
        self.run.assert_not_called()
        w._escape()
        self.assertTrue(panel.select_all.get_inconsistent())
        w._escape()
        self.assertFalse(panel.selected)
        w.select_view("all")
        self.assertTrue(w.batch.get_reveal_child())
        self.assertTrue(w.order.get_visible())
        self.assertEqual(w.selected_ids, {"edit.desktop"})

    def test_per_app_uses_exact_target_until_search_edit(self):
        w, panel = self.w, self.panel
        w._show_updates_for(self.apps[0])
        self.idle()
        self.assertEqual(panel.eligible, (self.first,))
        w.search.set_text("cod")
        self.assertEqual(panel.eligible, (self.first, self.other))
        w._show_updates_for(self.apps[4])
        self.assertIn("软件源", panel.empty_title.get_text())
        w._show_updates_for(self.apps[5])
        self.assertIn("Photo", panel.empty_title.get_text())
        with patch.object(w, "launch") as launch:
            w.search.emit("activate")
            launch.assert_not_called()
        panel.reset.emit("clicked")
        self.assertFalse(w.search.get_text())
        self.assertEqual(len(panel.eligible), 2)
        w.refresh_button.emit("clicked")
        self.idle()
        self.assertEqual(self.check.call_count, 2)
        self.refresh.assert_not_called()

    def test_update_filter_tracks_category_without_rechecking_or_hiding_system_updates(self):
        self.open()
        self.w.search.set_text("系统自带")
        self.assertFalse(self.panel.eligible)
        self.apps[2] = replace(self.apps[2], preinstalled=True)
        self.w.refresh(background=False)
        self.assertEqual(self.panel.eligible, (self.other,))
        self.w.search.set_text("自己安装")
        self.assertEqual(self.panel.eligible, (self.first,))
        self.w.search.set_text("")
        self.assertEqual(set(self.panel.eligible), {self.first, self.other})
        self.check.assert_called_once()

    def test_leaving_single_tool_check_restores_home_without_an_extra_network_check(self):
        w, panel = self.w, self.panel
        prefix = Path("/home/example/.nvm/versions/node/v25.0.0")
        package = NpmPackage(prefix, "sample", "1.0.0", ("sample",), ("node", "npm-cli.js"), "snapshot")
        tool = CliTool("Sample", "sample", package.directory / "index", prefix / "bin/sample",
                       ("sample",), "1.0.0", "npm 全局包", package.name, package)
        entry = catalog._cli_entry(tool)
        self.apps.append(entry)
        w.refresh(background=False)
        self.check.return_value = updates.Report(checked=("命令行工具",))
        w._show_updates_for(entry)
        w.select_view("personal")
        self.idle()
        self.assertEqual(w.search.get_text(), "")
        self.assertEqual(len(w.shown), 6)
        self.assertIsNone(panel.focus_target)
        self.check.assert_called_once_with((package.target,))
        self.check.return_value = self.report
        self.open()
        self.assertIn(self.first, panel.eligible)

    def test_individual_cli_check_avoids_system_refresh_and_lists_related_commands(self):
        w, panel = self.w, self.panel
        prefix = Path("/home/example/.nvm/versions/node/v25.0.0")
        package = NpmPackage(prefix, "@vendor/tool", "1.0.0", ("helper", "tool"),
                             ("node", "npm-cli.js"), "snapshot")
        for command in package.commands:
            tool = CliTool(command, command, package.directory / command, prefix / "bin" / command,
                           (command,), "1.0.0", "npm 全局包", package.name, package)
            self.apps.append(catalog._cli_entry(tool))
        item = Update(package.target, "1.0.0", "2.0.0", version_id="snapshot", origin="npm 全局包")
        scoped = updates.Report((item,), checked=("命令行工具",))
        self.check.side_effect = lambda targets: scoped if targets == (item.target,) else self.report
        w.refresh(background=False)
        w.select_view("cli")
        entry = self.apps[-2]
        w.rows[entry.desktop_id].open_button.emit("clicked")
        self.idle()
        self.assertEqual(panel.eligible, (item,))
        self.assertEqual(panel.groups[item.target][0].name, "tool")
        self.assertEqual(self.check.call_args.args[0], (item.target,))
        panel.online.emit("clicked")
        self.idle()
        self.assertIsNone(self.pending)
        self.refresh.assert_not_called()
        message, detail = confirmation(updates.Plan((item,), ()), panel.groups)
        self.assertIn(str(prefix), detail)
        self.assertIn("helper、tool", detail)
        self.assertNotIn("授权", message)
        w.search.set_text("")
        self.idle()
        self.assertIn(self.first, panel.eligible)
        self.assertIn(self.first.target, self.check.call_args.args[0])
        w.select_view("cli")
        w.uninstall(entry)
        wait_for(lambda: self.pending is not None)
        detail = self.pending.get_content_area().get_last_child().get_child().get_child().get_text()
        self.assertIn("helper、tool", detail)
        self.assertIn(str(prefix), detail)
        self.respond(False)
        self.run.assert_not_called()

    def test_preview_mentions_related_gui_apps_and_new_packages(self):
        self.open()
        lib = Update(UpdateTarget("apt", "lib-test"), "", "2", 1000000)
        plan = updates.Plan((self.first,), (self.first, self.other, lib))
        message, detail = confirmation(plan, self.panel.groups)
        self.assertIn("12.0 MB", message)
        self.assertIn("IDE", message)
        self.assertIn("新增 1", detail)
        self.assertIn("lib-test", detail)

    def test_online_refresh_is_explicit_and_keeps_cached_results_after_error(self):
        self.open()
        panel = self.panel
        panel.online.emit("clicked")
        self.respond(False)
        self.refresh.assert_not_called()
        self.refresh.side_effect = OSError("镜像离线")
        panel.online.emit("clicked")
        self.respond(True)
        self.idle()
        self.refresh.assert_called_once()
        self.assertTrue(panel.status.has_css_class("check-error"))
        self.assertEqual(len(panel.eligible), 2)
        with patch.object(self.w, "_show_info") as info:
            panel.details.emit("clicked")
            self.assertIn("镜像离线", info.call_args.args[1])
            self.assertIn("Offline", info.call_args.args[1])
        self.run.assert_not_called()

    def test_preview_and_confirmation_must_remain_valid(self):
        self.open()
        w, panel = self.w, self.panel
        w._busy.add("uninstalling")
        panel.prepare_visible()
        self.prepare.assert_not_called()
        w._busy.clear()
        panel.rows[self.first.target].action.emit("clicked")
        wait_for(lambda: self.pending is not None)
        self.apps.pop(0)
        self.apps.pop(0)
        self.report = replace(self.report, items=(self.other,))
        w.refresh(background=False)
        self.idle()
        self.respond(True)
        self.run.assert_not_called()
        self.assertIn("已变化", w.status.get_text())

    def test_progress_and_close_guard_release_after_verified_success(self):
        self.open()
        w, panel = self.w, self.panel
        release = threading.Event()
        self.addCleanup(release.set)

        def execute(plan, progress):
            progress("正在安装", 60)
            if not release.wait(4):
                raise TimeoutError()
            self.report = replace(self.report, items=(self.other, self.held))
            return updates.Result(1)

        self.run.side_effect = execute
        panel.rows[self.first.target].action.emit("clicked")
        self.respond(True)
        wait_for(lambda: panel.progress.get_visible())
        self.assertAlmostEqual(panel.progress.get_fraction(), .6)
        self.assertTrue(w._on_close())
        self.assertFalse(w.disposed)
        self.assertFalse(panel.apply.get_sensitive())
        w.uninstall(self.apps[0])
        self.assertIn("更新", w.status.get_text())
        w.select_view("all")
        release.set()
        self.idle()
        self.assertEqual(w.pages.get_visible_child_name(), "list")
        self.assertNotIn(self.first.target, panel.rows)
        self.assertEqual(w.nav_counts["updates"].get_text(), "1")
        self.assertIn("已完成所选 1", w.status.get_text())

    def test_cancel_failure_and_empty_exception_never_report_success(self):
        self.open()
        for outcome, text in [(updates.Result(0, "用户取消", True), "取消"),
                              (updates.Result(0), "未全部完成"),
                              (AssertionError(), "未全部完成")]:
            self.run.side_effect = [outcome]
            self.panel.rows[self.first.target].action.emit("clicked")
            self.respond(True)
            self.idle()
            self.assertIn(text, self.w.status.get_text())
            self.assertIn(self.first.target, self.panel.rows)

    def test_catalog_changes_during_preview_and_cancelled_index_refresh(self):
        self.open()
        panel = self.panel
        for operation in ("preview", "refresh"):
            with patch.object(self.w, "_background") as background:
                if operation == "refresh":
                    panel._refresh_sources()
                else:
                    panel.prepare_visible()
                self.apps.pop()
                self.w.refresh(background=False)
                self.assertIsNone(panel.report)
                done = background.call_args.args[1]
            done(None, updates.Cancelled("已取消") if operation == "refresh" else OSError("预演过期"))
            self.idle()
            self.assertFalse(panel.spinner.get_spinning())
            self.assertIsNotNone(panel.report)
            self.assertIn("APT", panel.note.get_text())
        self.run.assert_not_called()

    def independent(self, *, pending=()):
        from release_providers import Asset
        from release_sources import Source
        from release_updates import Release, Status
        target = self.report.local[0]
        src = Source("github", "https://github.com/example/local")
        asset = Asset("https://github.com/example/local/releases/download/v2/editor.deb", ("github.com",))
        release = Release(src, asset, "amd64", "release-assets.githubusercontent.com", "a" * 64, 312)
        item = Update(target, "1.0", "2.0", 12345, "github.com", origin=src.label, external=release)
        status = Status(target, item.current, src, "update", "可更新到 2.0", item)
        self.report = replace(self.report, local=(), items=(item,), sources=(status,), pending=pending)
        self.open()
        return item

    def test_channel_editor_for_an_arbitrary_application_validates_and_persists(self):
        import release_sources
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(release_sources, "preferences_path", return_value=Path(directory) / "prefs.json"):
            item = self.independent()
            self.assertTrue(self.panel.channels.get_visible())
            self.panel.channels.emit("clicked")
            dialog = self.panel.channel_dialog
            dialog.edit(self.report.sources[0])
            dialog.custom.set_active(True)
            dialog.address.set_text("http://localhost/file.deb")
            dialog.save.emit("clicked")
            self.assertTrue(dialog.error.get_text())
            self.assertFalse(release_sources.read_choices())
            dialog.address.set_text("https://example.org/editor.deb")
            dialog.save.emit("clicked")
            self.idle()
            self.assertEqual(release_sources.read_choices(), {item.target.package: "https://example.org/editor.deb"})
            self.assertEqual(self.check.call_count, 2)
            self.assertIsNone(self.panel.channel_dialog)

    def test_channel_window_filters_and_bulk_ignore_unavailable(self):
        import release_sources
        from release_sources import Source
        from release_updates import Status
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(release_sources, "preferences_path", return_value=Path(directory) / "prefs.json"):
            ok_target = UpdateTarget("apt", "code")
            bad_target = UpdateTarget("apt", "local")
            ok_status = Status(ok_target, "1.0", Source("github", "https://github.com/example/ok"), "current", "版本一致")
            bad_status = Status(bad_target, "1.0", Source("unknown", ""), "unknown", "未发现公开发布地址")
            self.report = replace(self.report, local=(), items=(), sources=(ok_status, bad_status))
            self.open()
            self.assertIn("1 个可用独立渠道", self.panel.note.get_text())
            self.assertNotIn("1/2", self.panel.note.get_text())
            self.panel.channels.emit("clicked")
            dialog = self.panel.channel_dialog
            self.assertTrue(dialog.ignore_unavailable.get_visible())
            dialog.set_filter("working")
            visible_working = [r for r, _b, _t in dialog.entries if r.get_visible()]
            self.assertEqual(len(visible_working), 1)
            dialog.set_filter("unavailable")
            visible_bad = [r for r, _b, _t in dialog.entries if r.get_visible()]
            self.assertEqual(len(visible_bad), 1)
            # 忽略操作在窗口内即时更新，不关闭窗口也不触发全量重扫
            calls_before = self.check.call_count
            dialog.ignore_unavailable.emit("clicked")
            self.assertEqual(release_sources.read_choices(), {"local": "off"})
            self.assertIs(self.panel.channel_dialog, dialog)
            self.assertEqual(self.check.call_count, calls_before)
            self.assertFalse(dialog.ignore_unavailable.get_visible())
            self.assertIn("(0)", dialog.filter_buttons["unavailable"].get_label())
            self.assertIn("(1)", dialog.filter_buttons["disabled"].get_label())
            # 单行恢复也不关闭窗口，仅在关闭窗口后统一检查一次
            dialog._quick_toggle("local", "")
            self.assertEqual(release_sources.read_choices(), {})
            self.assertIs(self.panel.channel_dialog, dialog)
            self.assertEqual(self.check.call_count, calls_before)
            dialog.close()
            self.idle()
            self.assertIsNone(self.panel.channel_dialog)
            self.assertEqual(self.check.call_count, calls_before + 1)

    def test_incomplete_system_package_is_named_before_downloading(self):
        self.independent(pending=("unfinished-app",))
        self.panel.prepare_visible()
        self.assertIsNone(self.pending)
        self.assertIn("unfinished-app", self.panel.note.get_text())
        self.prepare.assert_not_called()
        self.run.assert_not_called()

    def test_external_download_is_separate_from_install_and_cancel_cleans_up(self):
        import release_updates
        item = self.independent()
        folders = []

        def fake_download(items, directory, progress, stop):
            folders.append(directory)
            self.assertEqual(tuple(items), (item,))
            (directory / "test.deb").write_text("staged")
            return ("staged",)

        self.prepare.side_effect = lambda items, files: updates.Plan(tuple(items), tuple(items), files)
        with patch.object(release_updates, "download", side_effect=fake_download), \
                patch.object(release_updates, "validate_sources"), \
                patch("update_view.pending_configurations", return_value=()):
            self.panel.prepare_visible()
            self.respond(False)
            self.assertFalse(folders)
            self.panel.prepare_visible()
            self.respond(True)
            self.idle()
            self.assertTrue(folders[0].is_dir())
            self.run.assert_not_called()
            self.respond(False)
            self.assertFalse(folders[0].exists())
            self.panel.prepare_visible()
            self.respond(True)
            self.respond(True)
            self.idle()
            self.run.assert_called_once()
            self.assertFalse(folders[1].exists())
