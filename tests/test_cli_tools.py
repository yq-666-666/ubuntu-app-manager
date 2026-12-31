"""CLI 的发现、归属及更新测试。所有被扫描的安装目录都是临时副本。"""
import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import catalog
import cli_npm
import cli_tools
import updates


class CliToolsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.prefix = self.home / ".local/opt/node-v32.4.1-linux-x64"
        env = patch.dict(os.environ, HOME=str(self.home), PATH="/usr/bin:/bin")
        env.start()
        self.addCleanup(env.stop)
        system = patch.object(cli_tools, "_APT_ROOT", self.home)
        system.start()
        self.addCleanup(system.stop)

    def command(self, name, target=None, directory=None):
        path = (directory or self.bin) / name
        path.parent.mkdir(exist_ok=True, parents=True)
        if target:
            path.symlink_to(target)
        else:
            path.write_bytes(b"\x7fELFnot a real program")
            path.chmod(0o755)
        return path

    def package(self, name, bins, version="1.2.3", prefix=None, link=True):
        prefix = prefix or self.prefix
        root = prefix / "lib/node_modules" / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "package.json").write_text(json.dumps({"name": name, "version": version, "bin": bins}))
        if isinstance(bins, str):
            bins = {name.split("/")[-1]: bins}
        for command, target in bins.items():
            target = self.command(target, directory=root)
            if link:
                self.command(command, target, prefix / "bin")
        return root

    def node(self, prefix=None):
        prefix = prefix or self.prefix
        self.command("node", directory=prefix / "bin")
        self.package("npm", {"npm": "bin/npm-cli.js", "npx": "bin/npx-cli.js"}, "10.8.0", prefix)

    def test_desktop_without_shell_path_uses_actual_link_not_colliding_npm_bin_name(self):
        self.node()
        self.package("other", {"pnpx": "other.js"}, link=False)
        self.package("pnpm", {"pnpx": "bin/pnpx.mjs", "pnx": "bin/pnpx.mjs"}, "11.28.5")
        with patch.object(subprocess, "run", side_effect=AssertionError("扫描不运行命令")):
            tools = cli_tools.discover()
        tool, = [t for t in tools if "pnpx" in t.aliases]
        self.assertEqual(tool.package, "pnpm")
        self.assertEqual(tool.version, "11.28.5")
        self.assertEqual(set(tool.aliases), {"pnpx", "pnx"})
        self.assertIn(str(self.prefix), tool.uninstall_command)
        self.assertEqual(tool.uninstall_command[-1], "pnpm")

    def test_deduplicates_aliases_without_trusting_an_updater_by_name(self):
        target = self.command("releases/0.221.0/traex", directory=self.home)
        self.command("trae-cli", target)
        self.command("traecli", target)
        with patch.object(subprocess, "run", side_effect=AssertionError("不能启动同名程序")):
            tool, = cli_tools.discover()
        self.assertEqual(tool.command, "trae-cli")
        self.assertEqual(tool.version, "0.221.0")
        self.assertFalse(tool.update_command)
        self.assertEqual(set(tool.aliases), {"trae-cli", "traecli"})

    def test_npm_package_gets_safe_update_and_uninstall_commands(self):
        self.node()
        self.package("@openai/codex", {"codex": "bin/codex.js"}, "0.180.0")
        tool, = [t for t in cli_tools.discover() if t.command == "codex"]
        self.assertEqual(tool.package, "@openai/codex")
        self.assertEqual(tool.version, "0.180.0")
        self.assertEqual(tool.uninstall_command[0], str(self.prefix / "bin/node"))
        self.assertEqual(tool.uninstall_command[-2:], ("--", "@openai/codex"))
        self.assertIn("--prefix", tool.uninstall_command)
        self.assertIn(str(self.prefix), tool.uninstall_command)
        self.assertFalse(tool.update_command, "npm 没有跳过检查的直接更新入口")

    def test_world_writable_node_or_npm_never_authorizes_package_changes(self):
        self.node()
        self.package("sample", "bin/cli.js")
        paths = (self.prefix / "bin/node", self.prefix / "lib/node_modules/npm/bin/npm-cli.js")
        for path in paths:
            with self.subTest(runtime=path.name):
                path.chmod(0o777)
                tool, = (t for t in cli_tools.discover() if t.command == "sample")
                self.assertEqual(tool.package, "sample")
                self.assertIsNone(tool.target)
                self.assertFalse(tool.uninstall_command)
                path.chmod(0o755)
                tool, = (t for t in cli_tools.discover() if t.command == "sample")
                self.assertIsNotNone(tool.target)
                self.assertTrue(tool.uninstall_command)

    def test_backup_scripts_are_ignored(self):
        self.command("old-cli.bak")
        self.assertEqual(cli_tools.discover(), [])

    def test_a_regular_executable_and_a_shadowed_package_name_are_read_only(self):
        self.node()
        self.package("@openai/codex", "bin/codex.js", link=False)
        self.command("codex")
        self.command("standalone")
        self.command("cmd;echo")
        self.command("bad\nname")
        with patch.object(subprocess, "run", side_effect=AssertionError("扫描不运行程序")):
            commands = {t.command: t for t in cli_tools.discover()}
        self.assertIn("standalone", commands)
        self.assertNotIn("cmd;echo", commands)
        self.assertNotIn("bad\nname", commands)
        for name in ("codex", "standalone", "npm", "npx"):
            self.assertIsNone(commands[name].target)
            self.assertFalse(commands[name].uninstall_command)
            self.assertFalse(commands[name].update_command)

    def test_native_update_requires_matching_install_receipt_and_unchanged_file(self):
        program = self.command(".gemini/bin/agy", directory=self.home)
        link = self.command("agy", program)
        receipt = program.with_name("agy.version.json")
        receipt.write_text(json.dumps({"schemaVersion": 1, "version": "1.6.4",
                                       "ino": program.stat().st_ino, "size": program.stat().st_size,
                                       "mtimeMs": program.stat().st_mtime_ns / 1e6}))
        tool, = cli_tools.discover()
        self.assertEqual(tool.version, "1.6.4")
        self.assertEqual(tool.update_command, (str(program), "update"))
        self.assertEqual(set(tool.removal_files), {link, program, receipt})
        self.assertIsNone(tool.target)
        with patch.object(cli_tools, "_manual_debs", side_effect=AssertionError("用户命令复核无需扫描 APT")):
            cli_tools.confirm_tool(tool)
        program.write_bytes(b"\x7fELFchanged")
        changed, = cli_tools.discover()
        self.assertFalse(changed.update_command)
        self.assertFalse(changed.removal_files)
        with self.assertRaises(OSError):
            cli_tools.confirm_tool(tool)

    def test_trae_qoder_and_uv_use_their_own_installer_records(self):
        base = self.home / ".local/share/traecli"
        trae = self.command("releases/0.221.0-x86_64/traex", directory=base)
        (base / "current").symlink_to(trae.parent)
        (base / "current_version").write_text("0.221.0")
        (trae.parent / "trae-installation.json").write_text('{"channel":"public","release_channel":"stable"}')
        self.command("trae-cli", base / "current/traex")
        qoder = self.command(".qoder-cn/bin/qoderclicn/qoderclicn-1.1.109", directory=self.home)
        (qoder.parent / "version.txt").write_text("1.1.109")
        (qoder.parent / ".qoderclicn-install-resource").write_text("curl-bash")
        self.command("qoderclicn", qoder)
        uv = self.command("uv")
        receipt = self.home / ".config/uv/uv-receipt.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"install_prefix": str(self.bin), "binaries": ["uv", "uvx"],
                                       "version": "0.13.6", "source": {"owner": "astral-sh", "name": "uv"}}))
        commands = {t.command: t for t in cli_tools.discover()}
        self.assertEqual(commands["trae-cli"].update_command, (str(trae), "update"))
        self.assertEqual(commands["qoderclicn"].update_command, (str(qoder), "update"))
        self.assertEqual(commands["uv"].update_command, (str(uv), "self", "update"))
        self.assertFalse(any(t.target for t in commands.values()))
        (base / "current_version").write_text("1.0.0")
        receipt.write_text("[]")
        (qoder.parent / "version.txt").unlink()
        self.assertFalse(any(t.update_command for t in cli_tools.discover()))

    def test_npm_outdated_is_translated_to_cli_update(self):
        self.node()
        root = self.package("@openai/codex", {"codex": "bin/codex.js"}, "0.180.0")
        self.package("separate", "app.js")
        target = cli_tools.UpdateTarget("cli", "@openai/codex", str(self.prefix))
        payload = {"@openai/codex": {"current": "0.180.0", "latest": "0.181.0", "location": str(root)}}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, json.dumps(payload), "")) as run:
            items = cli_npm.check_updates((target,))
        self.assertEqual([(u.target, u.current, u.available) for u in items],
                         [(target, "0.180.0", "0.181.0")])
        self.assertIn(str(self.prefix), run.call_args.args[0])
        self.assertIn("outdated", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][-2:], ("--", "@openai/codex"))
        self.assertNotIn("separate", run.call_args.args[0])
        self.assertTrue(items[0].version_id)

    def test_absolute_or_escaping_bin_and_malformed_metadata_never_enable_management(self):
        self.node()
        root = self.package("demo", {"test-app": "run.js"})
        manifest = root / "package.json"
        for relative in (str(root / "run.js"), "../demo/run.js", "bad\x00file", [], None):
            manifest.write_text(json.dumps({"name": "demo", "version": "1.0.0", "bin": {"test-app": relative}}))
            tool, = [t for t in cli_tools.discover() if t.command == "test-app"]
            self.assertFalse(tool.target)
            self.assertFalse(tool.uninstall_command)

    def test_python_user_package_requires_record_digest_and_is_not_sent_to_npm(self):
        script = self.command("demo")
        folder = self.home / ".local/lib/python3.10/site-packages/demo_tools-2.3.4.dist-info"
        folder.mkdir(parents=True)
        digest = base64.urlsafe_b64encode(hashlib.sha256(script.read_bytes()).digest()).decode().rstrip("=")
        (folder / "INSTALLER").write_text("pip\n")
        (folder / "RECORD").write_text(f"../../../bin/demo,sha256={digest},{script.stat().st_size}\n")
        tool, = cli_tools.discover()
        self.assertEqual((tool.manager, tool.package, tool.version), ("pip 用户包", "demo_tools", "2.3.4"))
        self.assertFalse(tool.uninstall_command)
        self.assertFalse(updates.group_apps([catalog._cli_entry(tool)]))
        script.write_text("changed")
        changed, = cli_tools.discover()
        self.assertIsNone(changed.package)

    def test_separate_node_installs_and_aliases_never_share_an_update_or_uninstall(self):
        other = self.home / ".nvm/versions/node/v24.5.1"
        for prefix, version in ((self.prefix, "1.0.0"), (other, "3.0.0")):
            self.node(prefix)
            self.package("sample", {"sample": "a.js", "worker": "b.js"}, version, prefix)
        apps = [catalog._cli_entry(t) for t in cli_tools.discover()]
        groups = updates.group_apps(apps)
        self.assertEqual({t.scope for t in groups}, {str(self.prefix), str(other)})
        self.assertTrue(all(len(entries) == 2 for entries in groups.values()))

        def outdated(argv, **kwargs):
            self.assertEqual(argv[0], str(kwargs["cwd"] / "bin/node"))
            if kwargs["cwd"] == other:
                return subprocess.CompletedProcess(argv, 0, "{}", "")
            return subprocess.CompletedProcess(argv, 1, '{"sample":{"current":"1.0.0","latest":"2.0.0"}}', "")

        with patch.object(subprocess, "run", side_effect=outdated):
            report = updates.check_updates(groups)
        item, = report.items
        self.assertEqual(item.target.scope, str(self.prefix))
        self.assertEqual((item.current, item.available), ("1.0.0", "2.0.0"))
        plan = updates.prepare_updates(report.items)
        with patch.object(updates, "discover_apps", return_value=apps), patch.object(updates, "_execute") as run:
            result = updates.perform_updates(plan, lambda *_: None)
            self.assertEqual(run.call_args.args[0][-1], "sample@2.0.0")
            self.assertEqual(result.completed, 0, "仅命令返回成功不能当成装好了")
            self.assertIn("目标版本", result.error)
            run.reset_mock()
            (self.prefix / "bin/sample").unlink()
            result = updates.perform_updates(plan, lambda *_: None)
            self.assertTrue(result.error)
            run.assert_not_called()
        with self.assertRaises(OSError):
            updates.prepare_updates([replace(item, available="latest")])

    def test_npm_errors_are_isolated_and_nested_dependencies_do_not_trigger_downgrades(self):
        self.node()
        self.package("demo", "demo.js", "2.0.0")
        entries = [catalog._cli_entry(t) for t in cli_tools.discover()]
        groups = updates.group_apps(entries)
        self.assertEqual(len(groups), 1)
        for result in (subprocess.TimeoutExpired("npm", 25), subprocess.CompletedProcess([], 1, '{"error":{}}', ""),
                       subprocess.CompletedProcess([], 1, "[]", ""), subprocess.CompletedProcess([], 1, "", "")):
            with patch.object(subprocess, "run", side_effect=[result]):
                report = updates.check_updates(groups)
                self.assertTrue(report.errors)
                self.assertFalse(report.checked)
        for data in ({"current": "2.0.0", "latest": "1.9.0"},
                     [{"current": "1.0.0", "latest": "3.0.0", "location": "/nested/demo"}]):
            result = subprocess.CompletedProcess([], 1, json.dumps({"demo": data}), "")
            with patch.object(subprocess, "run", return_value=result):
                report = updates.check_updates(groups)
                self.assertTrue(report.checked)
                self.assertFalse(report.items)


if __name__ == "__main__":
    unittest.main()
