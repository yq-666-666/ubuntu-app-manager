"""使用临时进程表和包记录检查卸载保护，避免依赖桌面上正在运行的软件。"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cli_tools
import operations
import running_apps as running
from catalog import AppEntry
from cli_npm import NpmPackage


class RunningAppsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.info = self.root / "var/lib/dpkg/info"
        self.info.mkdir(parents=True)
        for change in (patch.object(running, "_PROC", self.proc), patch.object(cli_tools, "_APT_ROOT", self.root)):
            change.start()
            self.addCleanup(change.stop)

    def process(self, exe, *argv, label=None):
        folder = self.proc / str(8000000 + len(list(self.proc.iterdir())))
        folder.mkdir()
        (folder / "exe").symlink_to(exe)
        (folder / "cmdline").write_bytes(b"".join(os.fsencode(a) + b"\0" for a in (argv or [exe])))
        (folder / "cwd").symlink_to(self.root)
        if label:
            (folder / "attr").mkdir()
            (folder / "attr/current").write_text(label)
        return folder

    def test_direct_executable_and_wrapper_are_not_matched_by_name_or_document(self):
        entry = AppEntry("Demo", "demo.desktop", None, "env TEST=yes /opt/demo/editor %U",
                         "demo", "apt", "editor")
        self.process("/opt/another/editor", "editor", "/opt/demo/editor")
        self.process("/usr/bin/python3", "python3", "-c", "/opt/demo/editor")
        running.require_packages_stopped(entry, ["editor"])
        self.process("/opt/demo/editor (deleted)")
        with self.assertRaisesRegex(running.AppRunning, "Demo"):
            running.require_packages_stopped(entry, ["editor"])

    def test_interpreter_itself_is_shared_but_exact_script_is_not(self):
        entry = AppEntry("Demo", "demo.desktop", None, "/usr/bin/python3 -B /opt/demo/main.py",
                         "demo", "apt", "demo")
        self.process("/usr/bin/python3.10", "python3", "/opt/other/main.py", "/opt/demo/main.py")
        self.process("/usr/bin/python3.10", "python3", "-m", "other", "/opt/demo/main.py")
        running.require_packages_stopped(entry, ["demo"])
        self.process("/usr/bin/python3.10", "python3", "-B", "/opt/demo/main.py")
        with self.assertRaises(running.AppRunning):
            running.require_packages_stopped(entry, ["demo"])

    def test_bundle_contains_running_helper_but_not_neighboring_installation(self):
        self.process("/opt/tool-backup/helper")
        running.require_files_stopped("Tool", directory=Path("/opt/tool"))
        self.process("/opt/tool/libexec/helper")
        with self.assertRaises(running.AppRunning):
            running.require_files_stopped("Tool", directory=Path("/opt/tool"))

    def test_script_directories_are_resolved_before_matching(self):
        bundle = self.root / "tool"
        bundle.mkdir()
        self.process("/usr/bin/python3", "python3", bundle / "../unrelated/task.py")
        running.require_files_stopped("Tool", directory=bundle)
        (self.root / "alias").symlink_to(bundle)
        self.process("/usr/bin/node", "node", self.root / "alias/main.js")
        with self.assertRaises(running.AppRunning):
            running.require_files_stopped("Tool", directory=bundle)

    def test_known_interpreter_flags_and_relative_entrypoints(self):
        for exe, args, name in (("python3", ["-X", "utf8"], "main.py"),
                                ("node", ["--no-warnings", "--enable-source-maps"], "main.js")):
            with self.subTest(exe=exe):
                self.process("/usr/bin/" + exe, exe, *args, "other/../" + name)
                with self.assertRaises(running.AppRunning):
                    running.require_files_stopped("Tool", self.root / name)

    def test_mounted_appimage_checks_original_path_not_similar_mount_names(self):
        image = self.root / "Editor.AppImage"
        self.process("/tmp/.mount_Editor1/bin/editor", "/other/Editor.AppImage")
        running.require_files_stopped("Editor", image, image=True)
        self.process("/tmp/.mount_Editor2/bin/editor", image, "example.txt")
        with self.assertRaises(running.AppRunning):
            running.require_files_stopped("Editor", image, image=True)

    def test_snap_exact_instance_and_sandbox_label(self):
        entry = AppEntry("Editor", "editor.desktop", None, "/snap/bin/editor", "editor", "snap", "editor")
        self.process("/snap/editor_work/33/editor", label="snap.editor_work.editor (enforce)")
        self.process("/snap/editor-beta/33/editor")
        running.require_packages_stopped(entry, ["editor"])
        self.process("/snap/editor/55/helpers/render")
        with self.assertRaises(running.AppRunning):
            running.require_packages_stopped(entry, ["editor"])
        entry.package = "viewer"
        self.process("/usr/bin/python3", label="snap.viewer.run (enforce)")
        with self.assertRaises(running.AppRunning):
            running.require_packages_stopped(entry, ["viewer"])

    def test_flatpak_checks_exact_live_app_id_and_fails_closed_on_inventory_error(self):
        entry = AppEntry("Editor", "org.demo.Editor.desktop", None, "flatpak run org.demo.Editor",
                         "editor", "flatpak", "org.demo.Editor", flatpak_scope="user")
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "org.demo.EditorBeta\n", "")
            running.require_packages_stopped(entry, [entry.package])
            self.assertEqual(run.call_args.args[0], ["/usr/bin/flatpak", "ps", "--columns=application"])
            run.return_value = subprocess.CompletedProcess([], 0, "org.demo.Editor\n", "")
            with self.assertRaises(running.AppRunning):
                running.require_packages_stopped(entry, [entry.package])
            run.return_value = subprocess.CompletedProcess([], 1, "", "error")
            with self.assertRaises(OSError):
                running.require_packages_stopped(entry, [entry.package])

    def test_npm_alias_can_start_a_sibling_script_without_blocking_unrelated_node(self):
        npm = NpmPackage(self.root, "editor", "1.0", ("edit", "format"), ("node", "npm-cli.js"), "v1")
        tool = cli_tools.CliTool("Editor", "edit", npm.directory / "edit.js", self.root / "bin/edit",
                                 ("edit", "format"), package="editor", npm=npm)
        self.process("/usr/bin/node", "node", self.root / "example.js", tool.entrypoint)
        running.require_cli_stopped(tool)
        sibling = self.root / "bin/format"
        sibling.parent.mkdir()
        sibling.symlink_to(npm.directory / "format.js")
        self.process("/usr/bin/node", "node", sibling)
        with patch.object(cli_tools, "confirm_tool"), patch.object(subprocess, "run") as command, \
                self.assertRaises(running.AppRunning):
            operations.run_cli_command(tool, uninstall=True)
        command.assert_not_called()

    def test_disappearing_process_is_ignored_but_missing_process_table_is_not(self):
        (self.proc / "456").mkdir()
        running.require_files_stopped("Demo", self.root / "demo")
        self.proc.rename(self.root / "missing")
        with self.assertRaisesRegex(OSError, "已停止卸载"):
            running.require_files_stopped("Demo", self.root / "demo")
