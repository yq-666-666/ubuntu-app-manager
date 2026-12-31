"""在临时目录中模拟原生 Steam。绝不读写本机 Steam 或调用客户端。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import steam_cleanup as steam
import operations
from catalog import AppEntry


def fixture(home):
    client = home / ".local/share/Steam"
    settings = home / ".steam"
    apps = client / "steamapps"
    desktop = home / "桌面"
    layers = home / ".local/share/vulkan/implicit_layer.d"
    for path in (settings, apps / "sourcemods", desktop, layers, client / "steamrt64",
                 client / "userdata/1/7/remote", home / "proc/self"):
        path.mkdir(parents=True)
    (home / "proc/self/mountinfo").touch()
    (client / "steam.sh").write_text("#!/bin/sh\nexit 1")
    program = client / "steamrt64/steam"
    program.write_bytes(b"\x7fELF" + bytes(8192))
    (client / "steamrt64/duplicate").hardlink_to(program)
    (settings / "root").symlink_to(client)
    (settings / "steam").symlink_to(client)
    (home / ".steampid").symlink_to(settings / "steam.pid")
    (home / ".steampath").symlink_to(settings / "sdk32/steam")
    (apps / "libraryfolders.vdf").touch()
    (client / "userdata/1/7/remote/sharedconfig.vdf").touch()
    (desktop / "steam.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Steam\nExec=/usr/bin/steam %U\n")
    layer = layers / "steamoverlay_x86_64.json"
    layer.write_text(json.dumps({"layer": {"library_path": str(client / "steamrt64/steamoverlayvulkanlayer.so")}}))
    other = home / ".local/share/deskpaper/Steam"
    other.mkdir(parents=True)
    (other / "keep").write_text("unrelated")
    (client / "steamrt64/external").symlink_to(other)
    return client, settings, desktop, layer, other


def round_trip():
    from gi.repository import GLib

    home = Path(sys.argv[1])
    data = home / ".local/share"
    assert home == Path.home() and data == Path(GLib.get_user_data_dir())
    client, settings, desktop, layer, other = fixture(home)
    steam._PROC = home / "proc"
    with patch.object(steam, "_check_launchers", return_value=False):
        plan = steam.plan_removal(desktop)
        expected = {client, settings, home / ".steampid", home / ".steampath", desktop / "steam.desktop", layer}
        assert {v.path for _, v in plan.files} == expected
        usage = subprocess.check_output(["du", "-B1", "-s", str(client), str(settings)], text=True)
        assert plan.size == sum(int(row.split()[0]) for row in usage.splitlines())
        steam.trash_steam(desktop, plan)
        assert not steam.client_exists() and not any(os.path.lexists(p) for p in expected)
        assert (other / "keep").read_text() == "unrelated"
        restored = set()
        for info in (data / "Trash/info").glob("*.trashinfo"):
            key = GLib.KeyFile()
            key.load_from_file(str(info), GLib.KeyFileFlags.NONE)
            original = Path(unquote(key.get_string("Trash Info", "Path")))
            assert original in expected and not os.path.lexists(original)
            (data / "Trash/files" / info.stem).rename(original)
            restored.add(original)
        assert restored == expected and steam.client_exists()
        assert (settings / "root").is_symlink() and (client / "steamrt64/external").is_symlink()


class SteamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.client, self.settings, self.desktop, self.layer, self.other = fixture(self.home)
        for m in (patch.object(Path, "home", return_value=self.home), patch.object(steam, "_check_launchers", return_value=False),
                  patch.object(steam, "_PROC", self.home / "proc")):
            m.start()
            self.addCleanup(m.stop)

    def test_client_can_be_recovered_without_touching_external_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, XDG_DATA_HOME=str(Path(tmp) / ".local/share"),
                       LC_ALL="C.UTF-8", GIO_USE_VFS="local", PATH="/usr/bin:/bin")
            result = subprocess.run([sys.executable, "-Bs", "-c",
                                     "from tests.test_steam_cleanup import round_trip; round_trip()", tmp],
                                    env=env, cwd=Path(__file__).resolve().parents[1], timeout=10,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_running_or_restarted_steam_and_new_games_cancel_cleanup(self):
        plan = steam.plan_removal(self.desktop)
        proc = self.home / "proc/123"
        proc.mkdir()
        (proc / "exe").symlink_to(self.client / "steamrt64/steam")
        with patch("operations.Gio.File.trash") as trash:
            with self.assertRaisesRegex(OSError, "仍在运行"):
                steam.trash_steam(self.desktop, plan)
            (proc / "exe").unlink()
            (self.client / "steamapps/appmanifest_42.acf").touch()
            with self.assertRaisesRegex(OSError, "游戏库"):
                steam.trash_steam(self.desktop, plan)
            trash.assert_not_called()

    def test_save_mods_and_mounts_block_directory_cleanup(self):
        for name in ("userdata/1/340", "userdata/1/760", "steamapps/sourcemods/mod"):
            path = self.client / name
            path.mkdir()
            with self.assertRaises(OSError):
                steam.plan_removal(self.desktop)
            path.rmdir()
        (self.home / "proc/self/mountinfo").write_text(f"1 2 3:0 / {self.client}/steamrt64 rw - ext4 dev rw\n")
        with self.assertRaisesRegex(OSError, "挂载点"):
            steam.plan_removal(self.desktop)

    def test_unknown_data_and_nested_library_are_protected(self):
        for directory in (self.client / "Backups", self.client / "steamapps.old",
                          self.client / "userdata/1/personal", self.client / "steamrt64/steamapps",
                          self.settings / "backup"):
            with self.subTest(directory=directory.name):
                directory.mkdir()
                with self.assertRaises(OSError):
                    steam.plan_removal(self.desktop)
                directory.rmdir()

    def test_other_client_paths_are_recognized_by_process_name(self):
        proc = self.home / "proc/321"
        proc.mkdir()
        (proc / "exe").symlink_to(self.other / "steam")
        (proc / "comm").write_bytes(b"steamwebhelper\n")
        with self.assertRaisesRegex(OSError, "仍在运行"):
            steam.require_stopped()

    def test_partial_failure_explains_how_to_restore_settings_before_retrying(self):
        plan = steam.plan_removal(self.desktop)
        trash = self.home / "Trash"
        trash.mkdir()
        def move(file):
            path = Path(file.get_path())
            if path == self.client:
                return False
            path.rename(trash / path.name)
            return True

        with patch("operations.Gio.File.trash", move), self.assertRaisesRegex(OSError, "还原 .steam"):
            steam.trash_steam(self.desktop, plan)
        self.assertTrue(self.client.is_dir() and (trash / ".steam").is_dir())

    def test_denied_authorization_or_reinstallation_preserves_all_local_files(self):
        with patch.object(steam, "_check_launchers", return_value=True), \
                patch.object(steam, "preview_apt_removal", return_value=["steam-launcher"]), \
                patch.object(steam, "apt_removal_state", return_value="config-files") as status, \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 126)) as run, \
                patch("operations.Gio.File.trash") as trash:
            plan = steam.plan_removal(self.desktop)
            with self.assertRaisesRegex(OSError, "已取消"):
                steam.trash_steam(self.desktop, plan, purge_config=True)
            self.assertEqual(run.call_args.args[0], ["pkexec", "/usr/bin/apt-get", "purge", "-y",
                                                    "--", "steam-launcher"])
            run.reset_mock()
            status.side_effect = OSError("已重新安装")
            with self.assertRaisesRegex(OSError, "已重新安装"):
                steam.trash_steam(self.desktop, plan, purge_config=True)
            run.assert_not_called()
            trash.assert_not_called()

    def test_unrelated_shortcut_layer_and_symlink_are_excluded(self):
        (self.desktop / "steam.desktop").write_text("[Desktop Entry]\nName=Steam\nType=Application\nExec=other\n")
        self.layer.write_text('{"layer":{"library_path":"/opt/other.so"}}')
        (self.home / ".steampid").unlink()
        (self.home / ".steampid").symlink_to(self.other / "keep")
        paths = {v.path for _, v in steam.plan_removal(self.desktop).files}
        self.assertEqual(paths, {self.client, self.settings, self.home / ".steampath"})

    def test_redirected_root_and_changed_targets_stop_before_first_move(self):
        plan = steam.plan_removal(self.desktop)
        with patch("operations.Gio.File.trash") as trash:
            self.layer.write_text("{}")
            with self.assertRaisesRegex(OSError, "变化"):
                steam.trash_steam(self.desktop, plan)
            self.client.rename(self.home / "moved")
            self.client.symlink_to(self.home / "moved")
            with self.assertRaisesRegex(OSError, "归属"):
                steam.trash_steam(self.desktop, plan)
            trash.assert_not_called()


class PackageRemovalTests(unittest.TestCase):
    def test_steam_purge_preview_cannot_expand_to_another_app(self):
        for output in ("Purg other", "Purg steam-launcher\nPurg other", "Remv steam-launcher",
                       "Purg steam-launcher\nInst extra", "Purg "):
            with self.subTest(output=output), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output, "")
            ), self.assertRaises(OSError):
                operations.preview_apt_removal("steam-launcher")

    def test_dpkg_errors_partial_install_and_incomplete_purge_are_not_success(self):
        entry = AppEntry("Steam", "steam.desktop", None, "/usr/bin/steam", "steam", "apt", "steam-launcher")
        for status, output, error in ((1, "", "database unavailable"), (2, "", ""), (0, "", ""),
                                      (0, "half-installed ok", ""), (0, "config-files ok", ""),
                                      (0, "not-installed reinstreq", "")):
            with self.subTest(output=output), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], status, output, error)
            ), self.assertRaises(OSError):
                operations.verify_package_removal(entry)

    def test_package_reinstalled_since_confirmation_stops_before_cleanup(self):
        with patch.object(steam.shutil, "which", return_value=None), \
                patch.object(steam, "apt_removal_state", side_effect=OSError("软件包仍在系统中")), \
                self.assertRaises(OSError):
            steam._check_launchers()
