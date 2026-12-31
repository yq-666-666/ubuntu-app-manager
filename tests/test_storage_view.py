"""存储空间面板的 GTK 交互测试，完全在临时目录中运行。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app_manager as manager
import catalog
import cli_tools
import operations
import storage_scan
from app_manager import Gdk, Gio, GLib, Gtk


def _wait_for(condition, timeout=5.0):
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        ctx.iteration(False)
        time.sleep(0.01)
    raise AssertionError("等待存储面板状态更新超时")


def _write_bytes(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"X" * size)
    return path


@unittest.skipUnless(Gdk.Display.get_default(), "需要 GTK 图形会话")
class StorageViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not GLib.get_prgname():
            GLib.set_prgname("app-manager-storage-tests")
        cls.app = Gtk.Application(
            application_id="org.local.AppManager.StorageTests",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        cls.app.register(None)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.desktop = self.home / "桌面"
        self.desktop.mkdir()
        self.trashed: list[Path] = []
        self.pending = None

        # 构造模拟的 Ubuntu 主目录内容（含虚拟环境、IDE 索引库、久未使用项目与缓存）
        _write_bytes(self.home / ".cache/pip/pkg.whl", 2 * 1024 * 1024)
        _write_bytes(self.home / ".config/Code/Cache/c0", 2 * 1024 * 1024)
        _write_bytes(self.home / ".config/Code/User/settings.json", 4096)
        _write_bytes(self.home / "下载/big_release.iso", 6 * 1024 * 1024)
        _write_bytes(self.home / ".local/share/Trash/files/old.tmp", 512 * 1024)
        conda_pkg = _write_bytes(self.home / "anaconda3/envs/old_ml/lib/python.so", 3 * 1024 * 1024)
        (self.home / "anaconda3/envs/old_ml/conda-meta").mkdir(parents=True, exist_ok=True)
        (self.home / "anaconda3/envs/old_ml/conda-meta/python-3.11.5-h0.json").write_text("{}")
        db = _write_bytes(self.home / "dormant_proj/.vscode/browse.vc.db", 2 * 1024 * 1024)
        old_ts = time.time() - 95 * 86400
        for p in (conda_pkg, db, self.home / "dormant_proj/.vscode", self.home / "dormant_proj"):
            os.utime(p, (old_ts, old_ts))

        def fake_trash(gfile):
            path = Path(gfile.get_path())
            self.trashed.append(path)
            if path.is_dir():
                import shutil
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            return True

        def capture(dialog):
            self.pending = dialog

        for change in (
            patch.object(manager, "desktop_directory", return_value=self.desktop),
            patch.object(manager, "discover_apps", return_value=[]),
            patch.object(manager.ConfirmDialog, "present", capture),
            patch.object(operations, "settings_path", side_effect=lambda name: self.home / name),
            patch.object(catalog, "HOME", self.home),
            patch.object(cli_tools, "_APT_ROOT", self.home),
            patch.object(Gio.File, "trash", fake_trash),
            patch.object(manager.subprocess, "run", side_effect=AssertionError("测试不能调用外部命令")),
        ):
            change.start()
            self.addCleanup(change.stop)

        self.win = manager.AppManagerWindow(self.app)
        self.addCleanup(self.win.close)
        # 指向隔离的测试主目录，使用较低阈值便于测试快速完成
        self.win.storage._scan_kwargs = {
            "home": self.home,
            "include_system": False,
            "large_file_min": 4 * 1024 * 1024,
            "min_cache_bytes": 512 * 1024,
            "min_electron_bytes": 1 * 1024 * 1024,
            "min_misc_cache_bytes": 1 * 1024 * 1024,
            "min_app_bytes": 1 * 1024 * 1024,
            "min_artifact_bytes": 1 * 1024 * 1024,
            "min_dormant_bytes": 1 * 1024 * 1024,
            "min_dormant_days": 30,
        }

    def test_snapshot_open_and_cleanup_skip_scan(self):
        panel = self.win.storage
        panel._snapshot_path = self.home / "snapshot.json"
        panel.open()
        _wait_for(lambda: panel.report is not None and not panel._scanning)
        self.assertTrue(panel._snapshot_path.is_file())
        panel.report = None
        with patch("storage_view.scan_storage", side_effect=AssertionError) as scan:
            self.win.select_view("storage")
            self.assertFalse(panel._scanning)
            self.assertTrue(panel.report.from_cache)
            self.assertIn("上次扫描", panel.hero_note.get_text())
            self.assertEqual(panel.current_dir, self.home)
            panel.select_all_safe()
            panel._run_cleanup(panel._selected_items())
            _wait_for(lambda: not panel._cleaning)
            self.assertFalse(panel.report.safe_reclaimable)
            self.assertFalse(panel.selected_ids)
            panel.set_tab("large")
            item = panel.report.large_files[0]
            panel._run_trash_single(item.path, item.path.name)
            _wait_for(lambda: not panel._cleaning)
            self.assertTrue(panel.large_empty.get_visible())
            cached = storage_scan.load_storage_snapshot(self.home, panel._snapshot_path)
            self.assertFalse(cached.large_files)
            self.assertEqual(cached.cleanup_items, panel.report.cleanup_items)
            self.assertGreater(cached.review_reclaimable, item.size)
            scan.assert_not_called()

    def test_mixed_cleanup_keeps_new_trash_and_failed_paths(self):
        failed = self.home / ".config/Code/GPUCache"
        _write_bytes(failed / "blob", 1048576)
        panel = self.win.storage
        panel.open()
        _wait_for(lambda: panel.report is not None)
        original = panel.report.home_total
        items = {i.id: i for i in panel.report.cleanup_items}
        real_trash = Gio.File.trash

        def partial(gfile):
            if Path(gfile.get_path()) == failed:
                return False
            return real_trash(gfile)

        with patch.object(Gio.File, "trash", partial), patch.object(self.win, "_show_info"), \
                patch("storage_view.scan_storage") as scan:
            panel._run_cleanup([items["config-cache:Code"], items["user:trash"]])
            _wait_for(lambda: not panel._cleaning)
            scan.assert_not_called()
        after = {i.id: i for i in panel.report.cleanup_items}
        self.assertEqual(after["config-cache:Code"].paths, (failed,))
        self.assertEqual(after["user:trash"].size, 2 * 1048576)
        self.assertEqual(panel.report.home_total, original - items["user:trash"].size)

    def test_storage_panel_scan_tabs_drilldown_and_safe_cleanup(self):
        self.win.select_view("storage")
        _wait_for(lambda: self.win.storage.report is not None and not self.win.storage._scanning)

        panel = self.win.storage
        self.assertEqual(self.win.heading.get_text(), "存储空间")
        self.assertTrue(panel.tools.get_visible())
        self.assertEqual(panel.stack.get_visible_child_name(), "cleanup")

        # 勾选全部放心项并确认清理
        panel.select_all_safe()
        self.assertIn("dev:pip", panel.selected_ids)
        self.assertIn("config-cache:Code", panel.selected_ids)
        # 回收站属于按需清理，不应被「勾选放心项」误勾
        self.assertNotIn("user:trash", panel.selected_ids)
        self.assertTrue(panel.clean_selected_btn.get_sensitive())

        panel._clean_selected()
        self.assertIsNotNone(self.pending)
        self.pending.response(Gtk.ResponseType.OK)
        self.pending = None

        _wait_for(lambda: not panel._cleaning and not panel._scanning and not (self.home / ".cache/pip").exists())
        self.assertFalse((self.home / ".cache/pip").exists())
        self.assertFalse((self.home / ".config/Code/Cache").exists())
        # 确认用户的 VS Code 配置文件完好无损
        self.assertTrue((self.home / ".config/Code/User/settings.json").exists())

        # 切换到「环境与产物」，验证 Conda 环境与 IDE 索引库识别及筛选
        panel.set_tab("envs")
        self.assertEqual(panel.stack.get_visible_child_name(), "envs")
        self.assertTrue(panel.clean_safe_artifacts_btn.get_visible())
        panel.set_artifact_filter("env")
        self.assertEqual(self.win.count.get_text(), "1")
        panel.set_artifact_filter("ide")
        self.assertEqual(self.win.count.get_text(), "1")
        panel.set_artifact_filter("all")

        # 切换到「久未使用」，验证 90 天以上筛选与空筛选时筛选栏保持可见
        panel.set_tab("dormant")
        self.assertEqual(panel.stack.get_visible_child_name(), "dormant")
        self.assertEqual(self.win.count.get_text(), "1")
        panel.set_dormant_days(180)
        self.assertEqual(panel.stack.get_visible_child_name(), "dormant")
        self.assertTrue(panel.dormant_empty.get_visible())
        self.assertFalse(panel.dormant_list.get_visible())
        panel.set_dormant_days(30)
        self.assertFalse(panel.dormant_empty.get_visible())
        self.assertTrue(panel.dormant_list.get_visible())

        # 切换到「空间分布」，验证进入项目目录时出现内部诊断横幅
        panel.set_tab("explore")
        self.assertEqual(panel.stack.get_visible_child_name(), "explore")
        panel.enter_directory(self.home / "dormant_proj")
        self.assertTrue(panel.insight_bar.get_visible())
        panel.enter_directory(self.home / ".config")
        self.assertEqual(panel.current_dir, self.home / ".config")
        self.assertTrue(panel.up_btn.get_sensitive())
        panel._go_parent()
        self.assertEqual(panel.current_dir, self.home)
        self.assertFalse(panel.up_btn.get_sensitive())

        # 切换到「大文件」并按类型筛选（空结果时保留分类筛选栏）
        panel.set_tab("large")
        self.assertEqual(panel.stack.get_visible_child_name(), "large")
        self.assertEqual(self.win.count.get_text(), "1")
        panel.set_large_category("media")
        self.assertEqual(panel.stack.get_visible_child_name(), "large")
        self.assertTrue(panel.large_empty.get_visible())
        self.assertFalse(panel.large_list.get_visible())
        panel.set_large_category("installer")
        self.assertEqual(panel.stack.get_visible_child_name(), "large")
        self.assertFalse(panel.large_empty.get_visible())
        self.assertTrue(panel.large_list.get_visible())

        # 切换到「按应用」并测试筛选（始终保留应用筛选栏）
        panel.set_tab("apps")
        self.assertEqual(panel.stack.get_visible_child_name(), "apps")
        panel.set_app_filter("cache")
        self.assertEqual(panel.stack.get_visible_child_name(), "apps")


if __name__ == "__main__":
    unittest.main()
