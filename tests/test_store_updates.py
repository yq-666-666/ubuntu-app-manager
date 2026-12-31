"""只模拟商店的只读命令，绝不在测试中运行真实管理器或更新命令。"""
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from store_updates import check_flatpak, check_snap, store_app_installed, store_command, verify_store
from update_model import Update, UpdateTarget


SNAP = UpdateTarget("snap", "editor_work")
FLATPAK = UpdateTarget("flatpak", "org.example.Editor", "user")
REF = "app/org.example.Editor/x86_64/stable"
OLD = "a" * 64
NEW = "b" * 64


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.snap_list = (
            "Name  Version  Rev  Tracking  Publisher  Notes\n"
            "editor_work  1.0  12  latest/stable  maker**  -\n"
        )
        self.snap_pending = (
            "Name  Version  Rev  Size  Publisher  Notes\n"
            "core24  20261201  200  72.6MB  canonical**  base\n"
            "editor  2.0  19  54MB  maker**  -\n"
            "editor_work  1.0  18  1.2MB  maker**  -\n"
        )
        self.snap_time = "timer: 00:00~24:00/4\nlast: 2026-12-29T19:00:00+08:00\n"
        self.flat_list = (
            f"org.example.Editor\tx86_64\tstable\tflathub\t1.0\tcurrent\t{OLD[:12]}\n"
            f"org.example.Editor\tx86_64\tbeta\tflathub\t1.1\t\t{OLD[:12]}\n"
        )
        self.flat_pending = f"org.example.Editor\tx86_64\tstable\tflathub\t2.0\t24.5 MB\t{NEW[:12]}\n"
        self.flat_commit = NEW
        self.flat_active = OLD
        self.mask = ""
        mock = patch("store_updates.subprocess.run", side_effect=self.read)
        self.run = mock.start()
        self.addCleanup(mock.stop)

    def read(self, argv, **kwargs):
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(kwargs["env"]["LANGUAGE"], "C")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        if argv[0] == "/usr/bin/snap":
            output = {
                "list": self.snap_list,
                "refresh --list": self.snap_pending,
                "refresh --time": self.snap_time,
            }[" ".join(argv[1:3]) if argv[1] == "refresh" else argv[1]]
        else:
            self.assertEqual(argv[0], "/usr/bin/flatpak")
            output = {
                "list": self.flat_list, "remote-ls": self.flat_pending, "mask": self.mask,
                "remote-info": self.flat_commit, "info": self.flat_active,
            }[argv[1]]
        return subprocess.CompletedProcess(argv, 0, output, "")

    def test_no_unscoped_checks(self):
        self.assertEqual(check_snap([]), [])
        self.assertEqual(check_flatpak([], "user"), [])
        with self.assertRaises(OSError):
            check_snap([replace(SNAP, package="--all")])
        with self.assertRaises(OSError):
            check_flatpak([FLATPAK], "system")
        self.run.assert_not_called()

    def test_removal_checks_local_snap_instance_and_flatpak_installation(self):
        self.assertTrue(store_app_installed("snap", "editor_work", None))
        self.assertFalse(store_app_installed("snap", "editor", None))
        self.flat_list = "org.example.Editor\n"
        self.assertTrue(store_app_installed("flatpak", "org.example.Editor", "user"))
        self.assertIn("--user", self.run.call_args.args[0])
        self.flat_list = ""
        self.assertFalse(store_app_installed("flatpak", "org.example.Editor", "system"))
        self.assertIn("--system", self.run.call_args.args[0])
        self.flat_list = "unrecognized output"
        with self.assertRaises(OSError):
            store_app_installed("flatpak", "org.example.Editor", "user")
        with self.assertRaises(OSError):
            store_app_installed("flatpak", "org.example.Editor", None)

    def test_snap_only_explicit_instance_and_revision(self):
        item, = check_snap([SNAP, SNAP])
        self.assertEqual(item.target, SNAP)
        self.assertEqual((item.current, item.available), ("1.0 (r12)", "1.0 (r18)"))
        self.assertEqual(item.size, 1_200_000)
        self.assertEqual(store_command(item), [
            "/usr/bin/pkexec", "--disable-internal-agent", "/usr/bin/snap",
            "refresh", "--revision=18", "--", "editor_work",
        ])
        self.assertFalse(verify_store(item))
        self.snap_list = self.snap_list.replace(" 12 ", " 18 ")
        self.assertTrue(verify_store(item))
        self.assertEqual(check_snap([SNAP]), [])

    def test_snap_does_not_override_holds_or_force_downgrades(self):
        original = self.snap_list
        for row in ("classic,held", "disabled", "devmode", "broken"):
            with self.subTest(row=row):
                self.snap_list = original.replace("  -\n", f"  {row}\n")
                item, = check_snap([SNAP])
                self.assertTrue(item.blocked)
                with self.assertRaises(OSError):
                    store_command(item)
        self.snap_list = original.replace(" 12 ", " 23 ")
        item, = check_snap([SNAP])
        self.assertIn("回退", item.blocked)
        self.snap_list = original
        self.snap_time += "hold: forever\n"
        item, = check_snap([SNAP])
        self.assertIn("暂停", item.blocked)

    def test_snap_no_updates_and_query_errors_are_distinct(self):
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 0, "", "All snaps up to date.\n")
        self.assertEqual(check_snap([SNAP]), [])
        for status, message in [(1, "network error"), (0, ""), (0, "unexpected result")]:
            self.run.return_value = subprocess.CompletedProcess([], status, "", message)
            with self.assertRaises(OSError):
                check_snap([SNAP])
        self.run.side_effect = subprocess.TimeoutExpired([], 20)
        with self.assertRaisesRegex(OSError, "超时"):
            check_snap([SNAP])

    def test_flatpak_matches_current_branch_origin_arch_and_scope(self):
        stable = self.flat_pending
        self.flat_pending = "".join([
            stable.replace("stable", "beta"),
            stable.replace("flathub", "other"),
            stable.replace("x86_64", "aarch64"),
            stable.replace(".Editor", ".Editor2"),
        ])
        self.assertEqual(check_flatpak([FLATPAK], "user"), [])
        self.flat_pending += stable
        for scope in ("user", "system"):
            self.run.reset_mock()
            target = replace(FLATPAK, scope=scope)
            item, = check_flatpak([target], scope)
            self.assertEqual(item.target, target)
            self.assertEqual(item.origin, "flathub")
            self.assertEqual((item.current, item.available, item.size), ("1.0", "2.0", 24_500_000))
            self.assertEqual(store_command(item), [
                "/usr/bin/flatpak", "update", f"--{scope}", "--app", "--noninteractive",
                "-y", f"--commit={NEW}", REF,
            ])
            self.assertEqual(self.run.call_args.args[0][-2:], ["flathub", REF])
            self.flat_active = OLD
            self.assertFalse(verify_store(item))
            self.flat_active = NEW
            self.assertTrue(verify_store(item))
            self.assertEqual(self.run.call_args.args[0][-2:], ["--show-commit", REF])
            for call in self.run.call_args_list:
                self.assertIn(f"--{scope}", call.args[0])

    def test_flatpak_rejects_unverified_commits_and_uses_labels_when_version_is_missing(self):
        self.flat_pending = self.flat_pending.replace("\t2.0\t", "\t\t")
        for commit in (NEW[:12], OLD, "unexpected"):
            self.flat_commit = commit
            item, = check_flatpak([FLATPAK], "user")
            self.assertIn(NEW[:12], item.available)
            self.assertTrue(item.blocked)
            with self.assertRaises(OSError):
                store_command(item)

    def test_flatpak_can_read_a_local_remote_without_a_cached_summary(self):
        self.flat_pending = self.flat_pending.replace("24.5 MB", "161 bytes")
        item, = check_flatpak([FLATPAK], "user")
        self.assertEqual(item.size, 161)
        self.assertEqual(item.version_id, NEW)
        self.assertNotIn("--cached", self.run.call_args.args[0])

    def test_flatpak_ambiguous_current_branch_or_malformed_rows_fail_closed(self):
        self.flat_list = self.flat_list.replace("\t\t", "\tcurrent\t")
        with self.assertRaisesRegex(OSError, "当前分支"):
            check_flatpak([FLATPAK], "user")
        self.flat_list = "org.example.Editor\tx86_64\tstable\n"
        with self.assertRaisesRegex(OSError, "版本列表"):
            check_flatpak([FLATPAK], "user")

    def test_flatpak_mask_rules_respect_partial_refs(self):
        for rule in ("org.example.*", "app/org.example.Editor//stable", "*", "*/x86_64/*"):
            self.mask = f"  {rule}\n"
            item, = check_flatpak([FLATPAK], "user")
            self.assertIn("暂停", item.blocked)
            with self.assertRaises(OSError):
                store_command(item)
        self.mask = "  runtime/org.example.*\n  org.example.Editor//beta\n"
        item, = check_flatpak([FLATPAK], "user")
        self.assertFalse(item.blocked)

    def test_flatpak_empty_success_and_failure_do_not_look_alike(self):
        self.flat_pending = ""
        self.assertEqual(check_flatpak([FLATPAK], "user"), [])
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, self.flat_list, ""),
            subprocess.CompletedProcess([], 0, "", "Warning: Unable to fetch summary"),
        ]
        with self.assertRaisesRegex(OSError, "查询失败"):
            check_flatpak([FLATPAK], "user")
        self.run.side_effect = FileNotFoundError()
        with self.assertRaisesRegex(OSError, "安装"):
            check_flatpak([FLATPAK], "user")

    def test_never_generate_an_unscoped_or_forged_command(self):
        flat = Update(FLATPAK, "1", "2", reference=REF, version_id=NEW, origin="flathub")
        snap = Update(SNAP, "1", "2", version_id="17")
        for bad in (
            replace(snap, version_id=""), replace(snap, version_id="0"),
            replace(snap, version_id="12 --amend"), replace(snap, blocked="暂停"),
            replace(snap, target=replace(SNAP, package="--unhold")),
            replace(snap, target=replace(SNAP, package="")),
            replace(flat, reference="app/org.example.Other/x86_64/stable"),
            replace(flat, reference=REF.replace("app/", "runtime/")),
            replace(flat, reference="app/org.example.Editor//stable"),
            replace(flat, reference=REF + "/../beta"),
            replace(flat, origin=""), replace(flat, origin="--unverified"),
            replace(flat, target=replace(FLATPAK, scope="")),
            replace(flat, version_id=NEW[:12]),
        ):
            with self.subTest(item=bad), self.assertRaises(OSError):
                store_command(bad)
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
