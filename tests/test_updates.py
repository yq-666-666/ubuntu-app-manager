"""检查候选、预演、授权及结果核对。所有执行器均使用替身。"""
import os
import subprocess
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace as Fields
from unittest.mock import Mock, patch

import apt_updates as apt
from catalog import AppEntry
from update_model import Update, UpdateTarget
import updates

APP = UpdateTarget("apt", "test-editor")
SNAP = UpdateTarget("snap", "photo")
CURRENT = Update(APP, "1", "2", 500, "updates.invalid", security=True)
STORE = Update(SNAP, "1", "2", 500, version_id="51")
ENTRIES = (
    AppEntry("Editor", "edit.desktop", None, "edit", "", "apt", APP.package),
    AppEntry("Photo", "photo.desktop", None, "photo", "", "snap", SNAP.package),
)
API = Fields(SELSTATE_HOLD=2, CURSTATE_INSTALLED=6, version_compare=lambda a, b: int(a) - int(b))
SIMULATION = """Reading state information...
Inst test-editor [1] (2 Ubuntu:22.04/jammy-security [amd64]) []
Inst helper (2 Ubuntu:22.04/jammy-security [all])
Conf test-editor (2 Ubuntu:22.04/jammy-security [amd64])
Conf helper (2 Ubuntu:22.04/jammy-security [all])
"""


def package(name, installed="1", *, trusted=True, hold=False, phased="100"):
    origin = Fields(origin="Ubuntu", archive="jammy-security", site="updates.invalid", trusted=trusted)
    new = Fields(version="2", size=500, record={"Phased-Update-Percentage": phased},
                 downloadable=True, origins=[origin])
    return Fields(_pkg=Fields(selected_state=2 if hold else 1, current_state=6),
                  fullname=name + ":amd64", installed=Fields(version=installed) if installed else None,
                  candidate=new, versions=[new])


class Cache(dict):
    broken_count = 0


class AptTests(unittest.TestCase):
    def setUp(self):
        self.cache = Cache({"test-editor": package("test-editor"), "helper": package("helper", None)})
        self.cache["test-editor:amd64"] = self.cache["test-editor"]
        mock = patch.object(apt, "_cache", side_effect=lambda: nullcontext((self.cache, API)))
        mock.start()
        self.addCleanup(mock.stop)

    def test_desktop_defaults_use_installed_ubuntu_profile_and_local_records_only(self):
        def add(name, tasks, *, meta=False, installed=True, trusted=True):
            entry = self.cache[name] = package(name, trusted=trusted)
            entry.installed = entry.candidate if installed else None
            entry.candidate.record.update(Task=tasks, Section="metapackages" if meta else "utils")

        add("test-desktop", "test-desktop", meta=True)
        add("other-desktop", "other-desktop", meta=True, installed=False)
        add("addon-desktop", "addon-desktop")
        add("utility", "other-desktop, test-desktop")
        add("photo", "other-desktop")
        add("random", "addon-desktop")
        add("external", "test-desktop", trusted=False)
        names = {"utility", "photo", "random", "external", "not-in-cache"}
        self.assertEqual(apt.desktop_defaults(names), {"utility"})
        self.cache["test-desktop"].installed = None
        self.cache["other-desktop"].installed = self.cache["other-desktop"].candidate
        self.assertEqual(apt.desktop_defaults(names), {"photo", "utility"})
        with patch.object(apt, "_cache", side_effect=OSError("缺少本机索引")):
            self.assertEqual(apt.desktop_defaults(names), set())

    def test_without_metapackage_only_infer_base_tasks_of_current_desktop_session(self):
        for name, tasks in (("example-session", "example-desktop-minimal, example-desktop"),
                            ("basic-tool", "example-desktop-minimal, example-desktop"),
                            ("optional-tool", "example-desktop")):
            entry = self.cache[name] = package(name)
            entry.installed = entry.candidate
            entry.installed.record.update(Task=tasks)
        names = {"basic-tool", "optional-tool"}
        with patch.dict(os.environ, XDG_SESSION_DESKTOP="example-xorg"):
            self.assertEqual(apt.desktop_defaults(names), {"basic-tool"})
        with patch.dict(os.environ, XDG_SESSION_DESKTOP="different"):
            self.assertFalse(apt.desktop_defaults(names))

    def test_hold_phased_untrusted_and_local(self):
        self.assertEqual(apt.check_apt([APP]), ([CURRENT], []))
        for options in ({"hold": True}, {"trusted": False}, {"phased": "30"}):
            self.cache[APP.package] = package(APP.package, **options)
            item, = apt.check_apt([APP])[0]
            self.assertTrue(item.blocked)
            with self.assertRaises(OSError):
                apt.apt_command([item])
        self.cache[APP.package] = package(APP.package, installed="2")
        self.cache[APP.package].candidate.downloadable = False
        self.assertEqual(apt.check_apt([APP]), ([], [APP]))
        self.cache[APP.package] = package(APP.package, installed="3")
        self.assertEqual(apt.check_apt([APP]), ([], []))

    def test_pinned_update_no_global_upgrade_or_shell(self):
        command = apt.apt_command([CURRENT])
        self.assertEqual(command[:3], ["/usr/bin/pkexec", "--disable-internal-agent", "/usr/bin/apt-get"])
        self.assertEqual(command[-3:], ["install", "--", "test-editor=2"])
        self.assertIn("--only-upgrade", command)
        self.assertIn("--no-remove", command)
        self.assertNotIn("--simulate", command)
        self.assertNotIn("upgrade", command)
        for bad in ("-y", "--allow-downgrades", "file/local.deb", "editor=1", "a *", "x;sh", "foo\n"):
            with self.assertRaises(OSError):
                apt.apt_command([replace(CURRENT, target=UpdateTarget("apt", bad))])
        for bad in ("-x", "/", "2 --allow-downgrades", "2/unstable"):
            with self.assertRaises(OSError):
                apt.apt_command([replace(CURRENT, available=bad)])
        with self.assertRaises(OSError):
            apt.apt_command([])

    def test_both_new_and_existing_dependencies_preview_with_architecture(self):
        item = replace(CURRENT, target=UpdateTarget("apt", "test-editor:amd64"))
        process = subprocess.CompletedProcess([], 0, SIMULATION, "")
        with patch.object(apt.subprocess, "run", return_value=process) as run:
            plan = updates.prepare_updates([item])
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["/usr/bin/apt-get", "--simulate"])
        self.assertEqual(command[-1], "test-editor:amd64=2")
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")
        self.assertEqual(len(plan.apt_changes), 2)
        self.assertEqual(plan.dependencies[0].current, "")
        self.cache["helper"] = package("helper")
        changes = apt._changes(SIMULATION.replace("Inst helper ", "Inst helper [1] "), [item], self.cache, API)
        self.assertEqual(changes[0].current, "1")

    def test_rejects_extra_configuration_removals_missing_targets_and_version_drift(self):
        for output in ("", SIMULATION + "Remv other\n", SIMULATION + "Purg other\n",
                       SIMULATION + "Conf test-editor:amd64-new (3)\n",
                       SIMULATION.replace("Inst helper", "Inst missing"),
                       SIMULATION.replace("[1]", "[0]"), SIMULATION.replace("(2", "(3"),
                       SIMULATION.replace("Conf helper", "Skipped helper"),
                       SIMULATION + "Inst test-editor [1] (2)\n", "Inst ???\n"):
            with self.subTest(output=output), self.assertRaises(OSError):
                apt._changes(output, [CURRENT], self.cache, API)
        self.cache["helper"] = package("helper", None, hold=True)
        with self.assertRaisesRegex(OSError, "锁定"):
            apt._changes(SIMULATION, [CURRENT], self.cache, API)
        self.cache["helper"] = package("helper", None, trusted=False)
        with self.assertRaisesRegex(OSError, "信任"):
            apt._changes(SIMULATION, [CURRENT], self.cache, API)

    def test_verify_requires_configured_exact_version(self):
        with self.assertRaises(OSError):
            apt.verify_apt([CURRENT])
        self.cache[APP.package].installed.version = "2"
        apt.verify_apt([CURRENT])
        self.cache[APP.package]._pkg.current_state = 4
        with self.assertRaises(OSError):
            apt.verify_apt([CURRENT])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.patches = {}
        for name, result in (("discover_apps", ENTRIES), ("preview_apt", (CURRENT,)),
                             ("_execute", None), ("verify_apt", None), ("verify_store", True),
                             ("check_snap", [STORE])):
            fake = patch.object(updates, name, return_value=result)
            self.patches[name] = fake.start()
            self.addCleanup(fake.stop)

    def test_scope_dedup_and_partial_source_failure(self):
        alias = replace(ENTRIES[0], desktop_id="editor-2.desktop")
        flat = replace(alias, package="org.example.App", source="flatpak", flatpak_scope="system")
        groups = updates.group_apps([*ENTRIES, alias, flat, replace(flat, flatpak_scope="user"),
                                      replace(flat, flatpak_scope=None), replace(alias, source="web")])
        self.assertEqual(len(groups), 4)
        self.assertEqual(groups[APP], [ENTRIES[0], alias])
        with patch.object(updates, "check_apt", return_value=([CURRENT], [])), \
                patch.object(updates, "check_flatpak", side_effect=OSError("暂时无法连接")):
            report = updates.check_updates(groups)
        self.assertEqual(report.items, (CURRENT, STORE))
        self.assertEqual(report.checked, ("APT", "Snap"))
        self.assertEqual(len(report.errors), 2)
        self.patches["check_snap"].return_value = [CURRENT]
        self.assertTrue(updates.check_updates((SNAP,)).errors)

    def test_confirmation_invalidated_on_dependency_or_entry_change(self):
        for invalid in ((), (CURRENT, CURRENT), (replace(CURRENT, blocked="hold"),)):
            with self.assertRaises(OSError):
                updates.prepare_updates(invalid)
        plan = updates.prepare_updates([CURRENT])
        self.patches["preview_apt"].return_value += (replace(CURRENT, target=UpdateTarget("apt", "extra")),)
        result = updates.perform_updates(plan, Mock())
        self.assertIn("已变化", result.error)
        self.patches["discover_apps"].return_value = []
        self.assertIn("入口", updates.perform_updates(plan, Mock()).error)
        self.patches["_execute"].assert_not_called()

    def test_changed_store_revision_stops_before_authorization(self):
        plan = updates.prepare_updates([STORE])
        self.patches["check_snap"].return_value = [replace(STORE, version_id="52")]
        self.assertIn("已变化", updates.perform_updates(plan, Mock()).error)
        self.patches["_execute"].assert_not_called()

    def test_combined_updates_report_partial_failure_and_verified_success(self):
        plan = updates.prepare_updates([CURRENT, STORE])
        self.patches["verify_store"].return_value = False
        result = updates.perform_updates(plan, Mock())
        self.assertEqual(result.completed, 1)
        self.assertIn("未能确认目标版本", result.error)
        self.patches["verify_apt"].assert_called_once_with((CURRENT,))
        self.patches["verify_store"].return_value = True
        self.assertEqual(updates.perform_updates(plan, Mock()), updates.Result(2))

    def test_cancel_or_failed_verification_stops_before_next_source(self):
        plan = updates.prepare_updates([CURRENT, STORE])
        run = self.patches["_execute"]
        run.side_effect = updates.Cancelled("已取消")
        self.assertTrue(updates.perform_updates(plan, Mock()).cancelled)
        run.assert_called_once()
        run.side_effect = None
        self.patches["verify_apt"].side_effect = OSError("未核实")
        result = updates.perform_updates(plan, Mock())
        self.assertTrue(result.error)
        self.assertEqual(result.completed, 0)
        self.patches["check_snap"].assert_not_called()


class CommandTests(unittest.TestCase):
    def test_installer_finishes_even_if_another_process_still_holds_stdout(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as read, os.fdopen(write_fd, "wb") as inherited:
            inherited.write(b"pmstatus:app:12:...\r\nlast")
            inherited.flush()
            proc = Mock(stdout=read)
            proc.poll.return_value = 0
            self.assertEqual(list(updates._command_lines(proc)), ["pmstatus:app:12:...", "", "last"])

    @patch.object(updates, "_command_lines")
    @patch.object(subprocess, "Popen")
    def test_status_fd_percent_cancel_auth_failure_and_lock(self, popen, output):
        proc = popen.return_value.__enter__.return_value
        output.return_value = ["dlstatus:1:22.5:File", "dlstatus:1:22.7:File", "pmstatus:app:80,6:Unpack",
                               "pmstatus:app:999:Ignore", "Could not get lock /var/lib/dpkg/lock"]
        proc.wait.return_value = 0
        progress = Mock()
        updates._execute(apt.apt_command([CURRENT]), progress)
        self.assertEqual([c.args for c in progress.call_args_list], [("正在下载", 22), ("正在安装", 80)])
        self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotIn("shell", popen.call_args.kwargs)
        for code, exception, text in [(126, updates.Cancelled, "取消"), (127, OSError, "授权"),
                                      (100, OSError, "软件管理工具")]:
            proc.wait.return_value = code
            with self.assertRaisesRegex(exception, text):
                updates.refresh_sources()
            self.assertEqual(popen.call_args.args[0][-1], "update")
            self.assertIn("--error-on=any", popen.call_args.args[0])

    @patch.object(updates.os, "killpg")
    @patch.object(updates, "_command_lines", side_effect=updates.CommandTimeout("刷新超时"))
    @patch.object(subprocess, "Popen")
    def test_refresh_timeout_stops_only_its_private_process_group(self, popen, _lines, killpg):
        proc = popen.return_value.__enter__.return_value
        proc.pid = 4321
        with self.assertRaisesRegex(updates.CommandTimeout, "刷新超时"):
            updates.refresh_sources()
        killpg.assert_called_once_with(4321, updates.signal.SIGTERM)
