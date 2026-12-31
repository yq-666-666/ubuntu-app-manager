"""存储扫描、规则保护与安全清理执行器的单元测试（全程隔离在临时目录）。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import storage_rules
import storage_scan


def _write_bytes(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 写入真实数据块，确保 st_blocks > 0
    chunk = b"A" * 65536
    with path.open("wb") as f:
        remaining = size
        while remaining > 0:
            n = min(remaining, len(chunk))
            f.write(chunk[:n])
            remaining -= n
    return path


class StorageRulesTests(unittest.TestCase):
    def test_protected_paths_block_critical_roots_but_allow_inner_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for rel in (
                ".", ".config", ".local", ".local/share", ".ssh", ".ssh/id_ed25519",
                ".gnupg", ".gnupg/secring.gpg", "Documents", "文档", "下载",
                ".local/share/Trash", ".config/ubuntu-app-manager/favorites.json",
            ):
                self.assertTrue(storage_rules.is_protected_path(home / rel, home), rel)
            # 主目录之外也受保护
            self.assertTrue(storage_rules.is_protected_path(Path("/etc/passwd"), home))
            self.assertTrue(storage_rules.is_protected_path(home.parent, home))

            # 具体缓存目录或下载目录里的单个文件允许移到回收站
            for rel in (
                ".cache/pip",
                ".cache/thumbnails",
                ".config/Code/Cache",
                ".config/Code/GPUCache",
                "下载/old-app.deb",
                ".local/share/demo.bak",
            ):
                self.assertFalse(storage_rules.is_protected_path(home / rel, home), rel)

    def test_describe_path_explains_hidden_and_electron_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = storage_rules.describe_path(home / ".cache/uv", home)
            self.assertEqual(cache.safety, storage_rules.SAFE)
            self.assertTrue(cache.is_hidden)
            self.assertIn("uv", cache.title)

            electron = storage_rules.describe_path(home / ".config/Code/Code Cache", home)
            self.assertEqual(electron.safety, storage_rules.SAFE)
            self.assertIn("缓存", electron.title)

            ssh = storage_rules.describe_path(home / ".ssh", home)
            self.assertEqual(ssh.safety, storage_rules.PROTECTED)

            dl_deb = storage_rules.describe_path(home / "下载/installer.deb", home)
            self.assertEqual(dl_deb.category, "遗留安装包")
            self.assertEqual(dl_deb.safety, storage_rules.REVIEW)


class StorageScanAndCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def test_scan_discovers_caches_electron_large_files_and_deduplicates_hardlinks(self):
        # 1. pip 缓存 & uv 缓存
        _write_bytes(self.home / ".cache/pip/wheel.whl", 2 * 1024 * 1024)
        _write_bytes(self.home / ".cache/uv/archive.tar", 2 * 1024 * 1024)
        # 2. Electron 应用藏在 ~/.config 中的缓存 vs 账号配置
        _write_bytes(self.home / ".config/Code/Cache/data_0", 2 * 1024 * 1024)
        _write_bytes(self.home / ".config/Code/GPUCache/shader", 1 * 1024 * 1024)
        _write_bytes(self.home / ".config/Code/Preferences", 16 * 1024)
        # 3. 回收站与旧版备份
        _write_bytes(self.home / ".local/share/Trash/files/deleted.bin", 1 * 1024 * 1024)
        (self.home / ".local/share/Trash/info").mkdir(parents=True, exist_ok=True)
        (self.home / ".local/share/Trash/info/deleted.bin.trashinfo").write_text("[Trash Info]\n")
        _write_bytes(self.home / ".local/share/demo.1.0.bak/blob", 2 * 1024 * 1024)
        # 4. 下载目录大安装包 + 大文件
        _write_bytes(self.home / "下载/ubuntu-sample.iso", 12 * 1024 * 1024)
        # 5. 硬链接（不应重复计费）和符号链接（不应跟随）
        orig = _write_bytes(self.home / "project/data.bin", 1 * 1024 * 1024)
        os.link(orig, self.home / "project/data_hardlink.bin")
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        _write_bytes(Path(outside_dir.name) / "huge_external.bin", 4 * 1024 * 1024)
        (self.home / "project/ext_link").symlink_to(outside_dir.name)

        report = storage_scan.scan_storage(
            home=self.home,
            include_system=False,
            large_file_min=5 * 1024 * 1024,
            min_cache_bytes=512 * 1024,
            min_electron_bytes=1 * 1024 * 1024,
            min_misc_cache_bytes=1 * 1024 * 1024,
            min_app_bytes=1 * 1024 * 1024,
        )

        # 验证硬链接去重且不跟随符号链接
        project_size = report.dir_sizes[self.home / "project"]
        self.assertGreaterEqual(project_size, 1 * 1024 * 1024)
        self.assertLess(project_size, 2 * 1024 * 1024)

        ids = {item.id: item for item in report.cleanup_items}
        self.assertIn("dev:pip", ids)
        self.assertIn("dev:uv", ids)
        self.assertIn("user:trash", ids)
        self.assertEqual(ids["user:trash"].action_kind, "empty_trash")
        self.assertIn("config-cache:Code", ids)
        self.assertIn("review:download-installers", ids)
        # 确认 Code 清理路径只含缓存目录，绝不含 Preferences 或整目录 ~/.config/Code
        code_paths = set(ids["config-cache:Code"].paths)
        self.assertIn(self.home / ".config/Code/Cache", code_paths)
        self.assertIn(self.home / ".config/Code/GPUCache", code_paths)
        self.assertNotIn(self.home / ".config/Code", code_paths)
        self.assertNotIn(self.home / ".config/Code/Preferences", code_paths)

        # 大文件检测
        self.assertEqual(len(report.large_files), 1)
        self.assertEqual(report.large_files[0].path, self.home / "下载/ubuntu-sample.iso")
        self.assertEqual(report.large_files[0].category, "installer")

        # 按应用汇总：VS Code 区分 cache_size 和 data_size
        apps = {a.key: a for a in report.app_usage}
        self.assertIn("vscode", apps)
        self.assertGreaterEqual(apps["vscode"].cache_size, 3 * 1024 * 1024)
        self.assertGreater(apps["vscode"].data_size, 0)

        # 目录浏览列表：验证符号链接和受保护目录被标记为 protected
        top_entries = {e.name: e for e in storage_scan.list_directory_entries(self.home, report)}
        self.assertTrue(top_entries[".config"].protected)
        self.assertTrue(top_entries[".config"].is_hidden)
        self.assertFalse(top_entries[".cache"].protected)
        proj_entries = {e.name: e for e in storage_scan.list_directory_entries(self.home / "project", report)}
        self.assertTrue(proj_entries["ext_link"].is_symlink)
        self.assertTrue(proj_entries["ext_link"].protected)

    NOW = 1_800_000_000

    def aged_file(self, rel, days=45, size=4096):
        path = _write_bytes(self.home / rel, size)
        timestamp = self.NOW - days * 86400
        os.utime(path, (timestamp, timestamp))
        return path

    def scan(self, **options):
        defaults = dict(min_artifact_bytes=1, min_dormant_bytes=1, min_app_bytes=1)
        with patch.object(storage_scan.time, "time", return_value=self.NOW):
            return storage_scan.scan_storage(home=self.home, include_system=False, **(defaults | options))

    def test_snapshot_roundtrip_and_validation(self):
        self.aged_file(".config/Code/Cache/data", size=1048576)
        self.aged_file("project/.pytest_cache/blob", size=1048576)
        self.aged_file("project/tiny/.mypy_cache/file")
        report = self.scan(large_file_min=524288, min_electron_bytes=1)
        path = self.home / "cache/report.json"
        storage_scan.save_storage_snapshot(report, path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        data = json.loads(path.read_bytes())
        self.assertNotIn("project/tiny/.mypy_cache", data["dir_sizes"])
        self.assertIn("project/tiny", data["dir_sizes"])
        with patch.object(storage_scan, "read_disk_volumes", return_value=("fresh",)) as refresh:
            cached = storage_scan.load_storage_snapshot(self.home, path)
            refresh.assert_called_once_with(self.home)
            self.assertTrue(cached.from_cache)
            self.assertEqual(cached.volumes, ("fresh",))
            self.assertEqual(cached.dir_mtimes.keys(), cached.dir_sizes.keys())
            for field in ("home", "scanned_at", "home_total", "breakdown", "cleanup_items", "large_files",
                          "dev_artifacts", "dormant_folders", "app_usage"):
                self.assertTrue(getattr(report, field), field)
                self.assertEqual(getattr(cached, field), getattr(report, field), field)
            self.assertIsNone(storage_scan.load_storage_snapshot(self.home.parent, path))
            self.assertIsNotNone(storage_scan.load_storage_snapshot(self.home, path, refresh_volumes=False))
            refresh.assert_called_once()
        link = self.home / "link"
        link.symlink_to(path)
        self.assertIsNone(storage_scan.load_storage_snapshot(self.home, link))
        storage_scan.save_storage_snapshot(report, link)
        self.assertTrue(link.is_symlink())
        for bad in ({"version": 2}, {"version": True}, {"dir_sizes": {"../outside": 42}},
                    {"app_usage": [{}]}, {"home_total": "bad"}):
            path.write_text(json.dumps(data | bad))
            self.assertIsNone(storage_scan.load_storage_snapshot(self.home, path))
        path.write_text("{")
        self.assertIsNone(storage_scan.load_storage_snapshot(self.home, path))
        storage_scan.save_storage_snapshot(report, path)
        with path.open("ab") as f:
            f.write(b" " * (20 * 1024 * 1024))
        self.assertIsNone(storage_scan.load_storage_snapshot(self.home, path))

    def test_cleanup_incremental_trash_and_empty(self):
        cache = self.aged_file(".config/Code/Cache/data", size=1048576).parent
        other = self.aged_file(".config/Code/GPUCache/data", size=1048576).parent
        self.aged_file(".config/Code/Preferences")
        artifact = self.aged_file("project/.pytest_cache/blob", size=1048576).parent
        big = self.aged_file("project/iso", size=1048576)
        report = self.scan(large_file_min=524288, min_electron_bytes=1)
        total = report.home_total
        with patch.object(storage_scan, "_walk_home", side_effect=AssertionError), \
                patch.object(storage_scan, "read_disk_volumes", return_value=()) as refresh:
            storage_scan.apply_cleanup_to_report(report, removed_paths=[cache, artifact, artifact / "blob", big, big])
            refresh.assert_called_once_with(self.home)
            self.assertFalse(report.volumes)
            self.assertEqual(report.home_total, total)
            self.assertNotIn(cache, report.dir_mtimes)
            self.assertNotIn(artifact, report.dir_sizes)
            self.assertFalse(report.dev_artifacts)
            self.assertFalse(report.dormant_folders)
            self.assertEqual(report.dir_sizes[big.parent], 0)
            self.assertEqual([i.path for i in report.large_files], [other / "data"])
            app = next(a for a in report.app_usage if a.key == "vscode")
            self.assertEqual(app.cache_paths, (other,))
            self.assertEqual(app.cache_size, 1048576)
            self.assertEqual(app.total_size, app.data_size + 1048576)
            ids = {i.id: i for i in report.cleanup_items}
            self.assertEqual(ids["config-cache:Code"].paths, (other,))
            self.assertEqual(ids["user:trash"].size, 3 * 1048576)
            storage_scan.apply_cleanup_to_report(report, [ids["config-cache:Code"]])
            self.assertEqual(report.breakdown["review"], 4 * 1048576)
            self.assertEqual(report.dir_sizes[self.home / ".local/share/Trash/files"], 4 * 1048576)
            storage_scan.apply_cleanup_to_report(report, emptied_trash=True)
            self.assertEqual(report.home_total, total - 4 * 1048576)
            self.assertEqual(report.dir_sizes[self.home], report.home_total)
            self.assertEqual(report.dir_sizes[self.home / ".local"], 0)
            self.assertFalse(report.cleanup_items)
            storage_scan.apply_cleanup_to_report(report, removed_paths=[cache.parent])
            self.assertFalse(report.app_usage)

    def test_system_refresh_skips_home(self):
        self.aged_file(".cache/pip/data", size=1048576)
        report = self.scan()
        user_items = report.cleanup_items
        system = storage_scan.CleanupItem("apt", "apt", "system", storage_rules.SAFE, 123,
                                          "", "", "", "command", command=("pkexec", "/usr/bin/apt-get", "clean"))
        report.cleanup_items += (system,)
        with patch.object(storage_scan, "_walk_home", side_effect=AssertionError), \
                patch.object(storage_scan, "_detect_system_cleanups", return_value=[]) as detect:
            storage_scan.apply_cleanup_to_report(report, refresh_system=True)
            detect.assert_called_once_with()
        self.assertEqual(report.cleanup_items, user_items)
        self.assertEqual(report.breakdown["system"], 0)

    def test_file_times_propagate_through_uncached_dirs_and_empty_fallback(self):
        self.aged_file("repo/old", 80)
        newest = self.aged_file("repo/src/deep/new", 34)
        empty = self.home / "repo/empty"
        empty.mkdir()
        os.utime(empty, (self.NOW, self.NOW))
        self.aged_file("elsewhere/recent", 1)
        (self.home / "repo/link").symlink_to(self.home / "elsewhere")
        (self.home / "copy").mkdir()
        os.link(newest, self.home / "copy/hardlink")
        report = self.scan()
        self.assertEqual(report.dir_sizes.keys(), report.dir_mtimes.keys())
        self.assertNotIn(newest.parent, report.dir_mtimes)
        for rel in ("repo", "repo/src", "copy"):
            self.assertEqual(report.dir_mtimes[self.home / rel], newest.stat().st_mtime)
        self.assertEqual(report.dir_mtimes[empty], self.NOW)
        self.assertEqual(report.dir_mtimes[self.home], self.NOW - 86400)

    def test_conda_metadata_collected_once_from_regular_files(self):
        roots = ("anaconda3", "miniconda3", "miniforge3", "mambaforge", ".conda")
        for root in roots:
            env = self.home / root / "envs/isaac51"
            meta = env / "conda-meta"
            self.aged_file(meta / "python-3.11.8-h123_0.json")
            self.aged_file(meta / "python-dateutil-2.9.0.json")
            self.aged_file(meta / "history")
            (meta / "ignored.json").symlink_to(meta / "history")
            self.aged_file(env / "venv/pyvenv.cfg")
            (env.parent / "alias").symlink_to(env)
        with patch.object(os, "scandir", wraps=os.scandir) as scandir:
            report = self.scan()
        self.assertEqual(sum(call.args[0] == meta for call in scandir.call_args_list), 1)
        self.assertEqual(len(report.dev_artifacts), len(roots))
        self.assertEqual({i.project_name for i in report.dev_artifacts}, set(roots))
        for item in report.dev_artifacts:
            self.assertEqual(item.kind, "conda_env")
            self.assertEqual(item.safety, storage_rules.REVIEW)
            self.assertEqual(item.detail_meta, "Python 3.11 · 2 个包")
            self.assertIn("conda env remove -n isaac51", item.rebuild_hint)
            self.assertEqual(item.dormant_days, 45)
        self.assertFalse(report.dormant_folders)

    def test_project_artifact_types_sizes_hints_and_insights(self):
        project = self.home / "Documents/repo"
        for marker in ("package.json", "Cargo.toml", "CMakeLists.txt"):
            self.aged_file(project / marker)
        expected = {
            "node_modules": "node_modules", "target": "rust_target", "build": "cmake_build",
            "cmake-build-debug": "cmake_build", ".vscode/ipch": "vscode_db",
            ".pytest_cache": "build_cache", ".mypy_cache": "build_cache", "DerivedDataCache": "build_cache",
        }
        for index, name in enumerate(expected, 1):
            self.aged_file(project / name / "blob", size=index * 8192)
        for name in (".venv", "venv", ".env", "env"):
            self.aged_file(project / name / "pyvenv.cfg")
            expected[name] = "venv"
        db = self.aged_file(project / ".vscode/browse.vc.db", 35, 131072)
        expected[".vscode/browse.vc.db"] = "vscode_db"
        self.aged_file("other/.pytest_cache/blob")
        report = self.scan()
        items = storage_scan.folder_insights(project, report)
        self.assertEqual({str(i.path.relative_to(project)): i.kind for i in items}, expected)
        self.assertEqual(len({i.id for i in items}), len(expected))
        self.assertEqual(items[0].path, db)
        self.assertEqual(items[0].dormant_days, 35)
        self.assertEqual([i.size for i in items], sorted((i.size for i in items), reverse=True))
        for item in items:
            self.assertEqual(item.project_name, "repo")
            self.assertTrue(item.summary and item.rebuild_hint and item.kind_label)
            self.assertEqual(item.safety, storage_rules.REVIEW if item.kind in {"venv", "node_modules"} else storage_rules.SAFE)
            self.assertFalse(storage_scan.folder_insights(item.path, report))
        folder = next(i for i in report.dormant_folders if i.path == project)
        self.assertEqual(folder.internal_artifact_count, len(items))
        self.assertEqual(folder.internal_cleanable_size, sum(i.size for i in items))
        self.assertEqual(folder.last_modified, db.stat().st_mtime)
        self.assertEqual(folder.category, folder.explanation.category)
        self.assertEqual([i.path for i in self.scan(min_artifact_bytes=100000).dev_artifacts], [db])

    def test_artifact_markers_symlinks_and_protected_subtrees(self):
        for rel in (".ssh/.mypy_cache/file", ".local/share/keyrings/.pytest_cache/file",
                    ".cache/tmp/.venv/pyvenv.cfg", "repo/env/file", "repo/target/file",
                    "repo/build/file", "repo/node_modules/file", "repo/ipch/file"):
            self.aged_file(rel)
        repo = self.home / "repo"
        for marker in ("env/pyvenv.cfg", "package.json", "Cargo.toml", "CMakeLists.txt"):
            (repo / marker).symlink_to(repo / "env/file")
        (repo / ".vscode").mkdir()
        (repo / ".vscode/browse.vc.db").symlink_to(repo / "env/file")
        (repo / ".vscode/ipch").symlink_to(repo / "ipch")
        (repo / ".pytest_cache").symlink_to(repo / "env")
        (self.home / "alias").symlink_to(repo)
        self.assertFalse(self.scan().dev_artifacts)
        self.aged_file("web/package.json")
        self.aged_file("web/node_modules/lib/package.json")
        self.aged_file("web/node_modules/lib/node_modules/pkg/file")
        self.aged_file("web/node_modules/lib/.pytest_cache/file")
        report = self.scan()
        self.assertEqual([i.kind for i in report.dev_artifacts], ["node_modules", "build_cache"])
        folder = next(i for i in report.dormant_folders if i.name == "web")
        self.assertEqual(folder.internal_cleanable_size, report.dev_artifacts[0].size)
        self.assertEqual(folder.internal_artifact_count, 2)

    def test_dormant_roots_limits_and_thresholds(self):
        roots = ("Documents", "文档", "下载", "Downloads", "Desktop", "桌面")
        for name in roots:
            self.aged_file(f"{name}/old/deep/data", 30, 16384)
        for name in (".cache", ".config", ".local", ".ssh", ".gnupg", ".pytest_cache"):
            self.aged_file(f"{name}/file", 31, 16384)
        self.aged_file("small/file", 50)
        self.aged_file("recent/file", 29, 16384)
        self.aged_file("future/file", -1, 16384)
        self.aged_file("repo/data", 40, 32768)
        report = self.scan(min_dormant_bytes=16384)
        self.assertEqual({i.path for i in report.dormant_folders},
                         {self.home / root / "old" for root in roots} | {self.home / "repo"})
        self.assertEqual(report.dormant_folders[0].name, "repo")
        self.assertEqual(len(self.scan(min_dormant_days=40).dormant_folders), 2)
        for index in range(65):
            self.aged_file(f"old{index}/file")
        self.assertEqual(len(self.scan().dormant_folders), 60)

    def test_app_matching_activity_snap_leftovers_and_claimed_paths(self):
        def app(package, source):
            return SimpleNamespace(name=f"Editor {package}", package=package, icon="icon", source=source,
                                   source_label=source.upper(), desktop_id=f"{package}.desktop")

        installed = [app("code", "apt"), app("custom-app", "apt"), app("draw", "snap"), app("firefox", "snap")]
        self.aged_file(".config/Code/preferences", 70)
        self.aged_file(".vscode/extensions/data", 33)
        self.aged_file(".config/CustomApp/data", 90)
        self.aged_file(".cache/CustomApp/cache", 5)
        self.aged_file("snap/draw/common/data", 65)
        self.aged_file("snap/removed/123/data", 110)
        self.aged_file("snap/firefox/common/data", 2)
        (self.home / "snap/alias").symlink_to(self.home / "snap/draw")
        apps = {i.key: i for i in self.scan(installed_apps=installed).app_usage}
        for key, entry, days in zip(("vscode", "auto:CustomApp", "snap:draw", "firefox"), installed, (33, 5, 65, 2)):
            item = apps[key]
            self.assertTrue(item.installed)
            self.assertEqual(item.desktop_id, entry.desktop_id)
            self.assertEqual(item.source_label, entry.source_label)
            self.assertEqual(item.dormant_days, days)
            self.assertEqual(item.last_active, self.NOW - days * 86400)
        leftover = apps["snap:removed"]
        self.assertFalse(leftover.installed)
        self.assertIsNone(leftover.desktop_id)
        self.assertEqual(leftover.dormant_days, 110)
        self.assertFalse(leftover.cache_paths)
        self.assertNotIn("snap:alias", apps)
        self.assertNotIn("snap:firefox", apps)
        self.assertFalse(self.scan(min_app_bytes=100000).app_usage)
        self.assertTrue(all(i.installed is None for i in self.scan().app_usage))

    def test_scan_cancellation(self):
        _write_bytes(self.home / "a/file.bin", 1024)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(storage_scan.ScanCancelled):
            storage_scan.scan_storage(home=self.home, cancel=cancel, include_system=False)

    def test_trash_refuses_protected_symlink_and_outside_paths(self):
        (self.home / ".ssh").mkdir()
        key = _write_bytes(self.home / ".ssh/id_rsa", 1024)
        safe_file = _write_bytes(self.home / ".cache/demo/junk.bin", 1024)
        link = self.home / ".cache/demo/link"
        link.symlink_to(safe_file)

        moved, errors = storage_scan.trash_user_paths(
            [self.home / ".config", key, link, Path("/etc/hosts")],
            self.home,
        )
        self.assertEqual(moved, 0)
        self.assertGreaterEqual(len(errors), 3)
        self.assertTrue(key.exists())
        self.assertTrue(safe_file.exists())

        # 通过父目录符号链接绕过保护也必须被拒绝
        (self.home / ".cache/sneaky").symlink_to(self.home / ".ssh")
        moved2, errors2 = storage_scan.trash_user_paths([self.home / ".cache/sneaky/id_rsa"], self.home)
        self.assertEqual(moved2, 0)
        self.assertTrue(errors2)
        self.assertTrue(key.exists())

        # 受保护子树（如 keyrings、aws）内部文件也不允许删除
        keyring = _write_bytes(self.home / ".local/share/keyrings/login.keyring", 1024)
        self.assertTrue(storage_rules.is_protected_path(keyring, self.home))
        moved3, errors3 = storage_scan.trash_user_paths([keyring], self.home)
        self.assertEqual(moved3, 0)
        self.assertTrue(errors3)
        self.assertTrue(keyring.exists())

    def test_electron_cache_does_not_follow_intermediate_symlink(self):
        secret = _write_bytes(self.home / "secret_dir/Cache/important.dat", 2 * 1024 * 1024)
        app_cfg = self.home / ".config/FakeApp"
        app_cfg.mkdir(parents=True)
        (app_cfg / "Default").symlink_to(self.home / "secret_dir")
        paths, size = storage_scan._find_electron_caches(app_cfg, {}, None)
        self.assertEqual(paths, ())
        self.assertEqual(size, 0)
        self.assertTrue(secret.exists())

    def test_empty_trash_removes_only_trash_contents(self):
        keep = _write_bytes(self.home / "important.txt", 4096)
        trashed = _write_bytes(self.home / ".local/share/Trash/files/old.dat", 8192)
        nested = _write_bytes(self.home / ".local/share/Trash/files/dir/nested.dat", 4096)
        info = self.home / ".local/share/Trash/info/old.dat.trashinfo"
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_text("[Trash Info]\n")

        count, errors = storage_scan.empty_trash(self.home)
        self.assertEqual(errors, [])
        self.assertEqual(count, 2)
        self.assertFalse(trashed.exists())
        self.assertFalse(nested.exists())
        self.assertFalse(info.exists())
        self.assertTrue(keep.exists())

    def test_system_cleanup_detection_and_command_whitelist(self):
        apt_dir = self.home / "fake_apt"
        journal_dir = self.home / "fake_journal"
        snap_dir = self.home / "fake_snaps"
        _write_bytes(apt_dir / "pkg1.deb", 6 * 1024 * 1024)
        _write_bytes(journal_dir / "system.journal", 160 * 1024 * 1024)
        _write_bytes(snap_dir / "firefox_4000.snap", 2 * 1024 * 1024)

        fake_snap_out = (
            "Name     Version  Rev   Tracking       Publisher  Notes\n"
            "firefox  120.0    4000  latest/stable  mozilla    disabled\n"
            "firefox  121.0    4100  latest/stable  mozilla    -\n"
        )
        fake_res = subprocess.CompletedProcess(["snap", "list", "--all"], 0, fake_snap_out, "")
        with patch.object(storage_scan.shutil, "which", return_value="/usr/bin/snap"), \
                patch.object(storage_scan.subprocess, "run", return_value=fake_res):
            items = storage_scan._detect_system_cleanups(
                apt_cache_dir=apt_dir, journal_dir=journal_dir, snap_dir=snap_dir, include_snap_cli=True,
            )
        by_id = {i.id: i for i in items}
        self.assertIn("sys:apt-cache", by_id)
        self.assertEqual(by_id["sys:apt-cache"].command, ("pkexec", "/usr/bin/apt-get", "clean"))
        self.assertIn("sys:journal", by_id)
        self.assertEqual(by_id["sys:journal"].command, ("pkexec", "/usr/bin/journalctl", "--vacuum-size=100M"))
        self.assertIn("sys:snap:firefox:4000", by_id)
        self.assertEqual(
            by_id["sys:snap:firefox:4000"].command,
            ("pkexec", "/usr/bin/snap", "remove", "firefox", "--revision=4000"),
        )

        # 未在白名单内的命令必须被拒绝
        bad = storage_scan.CleanupItem(
            id="bad", title="bad", group="system", safety=storage_rules.SAFE, size=10,
            summary="", impact="", icon="folder", action_kind="command",
            command=("pkexec", "/bin/rm", "-rf", "/"),
        )
        with self.assertRaises(ValueError):
            storage_scan.execute_cleanup_item(bad, self.home)


if __name__ == "__main__":
    unittest.main()
