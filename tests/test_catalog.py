"""应用发现与搜索测试。使用临时目录，不访问真实菜单或运行测试应用。"""

import gzip
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog
import cli_tools
import operations
import updates


class CatalogTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name)
        self.local = self.home / ".local/share/applications"
        self.system = self.home / "system"
        self.snap = self.home / "snap"
        self.flatpak_user = self.home / "flatpak-user"
        self.flatpak_system = self.home / "flatpak-system"
        self.downloads = self.home / "我的下载"
        menus = [self.local, self.flatpak_user, self.system, self.flatpak_system, self.snap]
        for directory in [*menus, self.downloads]:
            directory.mkdir(parents=True)
        for change in (
            patch.object(cli_tools, "_APT_ROOT", self.home),
            patch.multiple(
                catalog, HOME=self.home, USER_APPLICATIONS=self.local, APPLICATION_DIRS=menus,
                _INSTALLER=self.home / "installer", _SEED=self.home / "seed",
                _SNAP_DIR=self.snap, _FLATPAK_USER=self.flatpak_user, _FLATPAK_SYSTEM=self.flatpak_system,
            ),
            patch.object(catalog.GLib, "get_user_special_dir", return_value=str(self.downloads)),
            patch.object(catalog, "desktop_defaults", return_value=set(), create=True),
            patch.object(catalog.subprocess, "run", side_effect=AssertionError("不应启动外部命令")),
        ):
            change.start()
            self.addCleanup(change.stop)

    def launcher(self, path, command="/bin/true", **values):
        fields = {"Name": "Example", "Type": "Application", "Exec": command, **values}
        key_file = catalog.GLib.KeyFile()
        for name, value in fields.items():
            key_file.set_string("Desktop Entry", name, str(value))
        path.write_text(key_file.to_data()[0])
        return path

    def deb_command(self, package="gh", commands=("gh",), *, status="install ok installed",
                    version="2.4.0+dfsg1-2", extra=()):
        dpkg = self.home / "var/lib/dpkg"
        (dpkg / "info").mkdir(parents=True, exist_ok=True)
        states = self.home / "var/lib/apt/extended_states"
        states.parent.mkdir(exist_ok=True)
        states.touch()
        with (dpkg / "status").open("a") as stream:
            stream.write(f"Package: {package}\nStatus: {status}\nArchitecture: amd64\n"
                         f"Priority: optional\nVersion: {version}\n\n")
        directory = self.home / "usr/bin"
        directory.mkdir(parents=True, exist_ok=True)
        contents = []
        for command in commands:
            program = directory / command
            program.write_text("#!/bin/sh\nexit 1\n")
            program.chmod(0o755)
            contents.append("/usr/bin/" + command)
        (dpkg / "info" / (package + ".list")).write_text("\n".join([*contents, *extra]) + "\n")
        return directory / commands[0]

    def test_manual_apt_cli_is_searchable_and_read_only_after_refresh(self):
        self.assertFalse(catalog.discover_apps())
        gh = self.deb_command()
        entry, = catalog.discover_apps()
        self.assertEqual((entry.name, entry.source, entry.category), ("GitHub CLI", "cli", "cli"))
        self.assertEqual((entry.cli.command, entry.cli.path, entry.cli.entrypoint), ("gh", gh, gh))
        self.assertEqual((entry.cli.manager, entry.package, entry.cli.version),
                         ("APT / DEB", "gh", "2.4.0+dfsg1-2"))
        for term in ("gh", "GitHub CLI", "/usr/bin/gh", "gh apt 仅查看"):
            self.assertTrue(entry.matches(term), term)
        self.assertFalse(entry.matches("可卸载"))
        self.assertFalse(entry.matches("可更新"))
        self.assertIsNone(operations.uninstall_command(entry))
        self.assertFalse(updates.group_apps([entry]))
        self.assertFalse(entry.cli.removal_files or entry.cli.update_command)
        gh.unlink()
        self.assertFalse(catalog.discover_apps())

    def test_cli_records_are_independent_of_python_apt_and_ignore_continuation_lines(self):
        self.deb_command()
        (self.home / "var/lib/dpkg/status").write_bytes(
            b"Package: gh\r\nStatus: install ok installed\r\nVersion: 2.4.0\r\n"
            b"Description: CLI\r\n Package: other\r\n Status: deinstall ok config-files")
        (self.home / "var/lib/apt/extended_states").write_text(
            "Package: dependency\nAuto-Installed: 1\n\nPackage: gh\nAuto-Installed: 0")
        with patch.dict("sys.modules", {"apt_pkg": None, "apt": None}):
            entry, = catalog.discover_apps()
        self.assertEqual((entry.cli.command, entry.cli.version), ("gh", "2.4.0"))

    def test_apt_cli_uses_package_records_and_excludes_system_and_desktop_entries(self):
        self.deb_command()
        self.deb_command("ripgrep", ("rg",), status="hold ok installed")
        self.deb_command("ffmpeg", ("ffplay", "ffmpeg", "ffprobe"))
        self.deb_command("stock", ("stock",))
        self.deb_command("dependency", ("dependency",))
        self.deb_command("unpacked", ("unpacked",), status="install ok unpacked")
        self.deb_command("editor", ("editor",), extra=("/usr/share/applications/editor.desktop",))
        self.deb_command("broken", ("broken",)).chmod(0o644)
        self.deb_command("redirect", ("redirect",)).unlink()
        (self.home / "usr/bin/redirect").symlink_to(self.home / "usr/bin/gh")
        self.deb_command("unlisted", ("unlisted",))
        (self.home / "var/lib/dpkg/info/unlisted.list").unlink()
        catalog._INSTALLER.mkdir()
        (catalog._INSTALLER / "initial-status").write_text("Package: stock\nStatus: install ok installed\n")
        states = self.home / "var/lib/apt/extended_states"
        states.write_text("Package: dependency\nArchitecture: amd64\nAuto-Installed: 1\n")
        apps = catalog.discover_apps()
        self.assertEqual({(a.cli.command, a.package) for a in apps},
                         {("gh", "gh"), ("rg", "ripgrep"), ("ffmpeg", "ffmpeg")})
        states.write_text("Package: gh\nAuto-Installed: 1\n")
        self.assertEqual({a.cli.command for a in catalog.discover_apps()}, {"dependency", "rg", "ffmpeg"})
        states.unlink()
        self.assertFalse(catalog.discover_apps())

    def test_apt_cli_merges_real_aliases_but_keeps_same_named_user_tool_separate(self):
        gh = self.deb_command()
        local = self.home / ".local/bin"
        local.mkdir(parents=True)
        (local / "mygh").symlink_to(gh)
        states = self.home / "var/lib/apt/extended_states"
        states.write_text("Package: gh\nAuto-Installed: 1\n")
        original, = catalog.discover_apps()
        states.write_text("")
        entry, = catalog.discover_apps()
        self.assertEqual(entry.desktop_id, original.desktop_id)
        self.assertEqual(set(entry.cli.aliases), {"mygh", "gh"})
        self.assertEqual(entry.cli.manager, "APT / DEB")
        (local / "gh").touch(mode=0o755)
        commands = {e.cli.path: e for e in catalog.discover_apps()}
        self.assertEqual(set(commands), {gh, local / "gh"})
        self.assertEqual(commands[gh].package, "gh")
        self.assertIsNone(commands[local / "gh"].package)
        self.assertNotEqual(commands[gh].desktop_id, commands[local / "gh"].desktop_id)

    def test_bad_apt_records_do_not_hide_user_commands_or_authorize_another_path(self):
        self.deb_command()
        local = self.home / ".local/bin"
        local.mkdir(parents=True)
        (local / "demo").touch(mode=0o755)
        info = self.home / "var/lib/dpkg/info/gh.list"
        info.write_text("/usr/bin/../../.local/bin/demo\n")
        entry, = catalog.discover_apps()
        self.assertEqual(entry.name, "demo")
        self.assertIsNone(entry.package)
        info.write_text("/usr/bin/gh\n")
        (self.home / "var/lib/apt/extended_states").write_text("corrupt record\n")
        self.assertEqual(catalog.discover_apps(), [entry])

    def test_local_files_and_hidden_overrides_take_priority(self):
        self.launcher(self.local / "example.desktop", Name="用户版本")
        self.launcher(self.system / "example.desktop", Name="系统版本")
        self.launcher(self.system / "hidden.desktop")
        (self.local / "hidden.desktop").write_text("[Desktop Entry]\nHidden=true\n")
        self.launcher(self.local / "background.desktop", NoDisplay="true")
        self.launcher(self.local / "weird.desktop", Type="Link")
        (self.local / "broken.desktop").write_text("not an application")
        entries = catalog.discover_apps()
        self.assertEqual([(e.name, e.source, e.package) for e in entries], [("用户版本", "other", None)])

    def test_initial_packages_and_snap_seeds_determine_group_not_current_version_or_source(self):
        installer = catalog._INSTALLER
        seed = catalog._SEED
        installer.mkdir()
        seed.mkdir()
        snapshot = installer / "initial-status.gz"
        snapshot.write_bytes(gzip.compress(
            b"Package: stock\nStatus: install ok installed\nVersion: 1.0\n\n"
            b"Package: removed\nStatus: deinstall ok config-files\n\n"))
        (seed / "seed.yaml").write_text("snaps:\n  -\n    name: snap-store\n  - name: firefox\n")
        original = self.launcher(self.system / "stock.desktop", Name="New name")
        added = self.launcher(self.system / "added.desktop")
        removed = self.launcher(self.system / "removed.desktop")
        self.launcher(self.local / "my-app.desktop")
        self.launcher(self.snap / "snap-store_app.desktop", "/snap/bin/snap-store")
        self.launcher(self.snap / "photo_app.desktop", "/snap/bin/photo")
        owners = {original: "stock:amd64", added: "new-editor", removed: "removed"}
        with patch.object(catalog, "_package_owners", return_value=owners):
            entries = {a.desktop_id: a for a in catalog.discover_apps()}
            expected = {"stock.desktop", "snap-store_app.desktop"}
            self.assertEqual({i for i, a in entries.items() if a.category == "system"}, expected)
            self.assertTrue(all(a.category == "personal" for i, a in entries.items() if i not in expected))
            self.assertTrue(entries["stock.desktop"].matches("系统自带 apt"))
            self.assertTrue(entries["added.desktop"].matches("自己安装"))
            self.assertFalse(entries["added.desktop"].matches("安装"))
            self.assertTrue(entries["my-app.desktop"].matches("后装"))
            snapshot.write_bytes(b"not a complete gzip")
            after = {a.desktop_id: a for a in catalog.discover_apps()}
            self.assertEqual(set(after), set(entries))
            self.assertIsNone(after["stock.desktop"].preinstalled)
            self.assertEqual(after["stock.desktop"].category, "personal")
            self.assertEqual(after["snap-store_app.desktop"].category, "system")
            self.assertEqual(after["stock.desktop"].package, "stock:amd64")

    def test_plain_installer_record_custom_launcher_and_seed_package_fallback(self):
        catalog._INSTALLER.mkdir()
        (catalog._INSTALLER / "initial-status.gz").write_bytes(b"corrupt")
        (catalog._INSTALLER / "initial-status").write_bytes(
            b"Package: editor\r\nStatus: hold ok installed\r\n\r\n"
            b"Package: unavailable\nStatus: install ok unpacked\n")
        snap_dir = catalog._SEED / "snaps"
        snap_dir.mkdir(parents=True)
        (snap_dir / "original_123.snap").touch()
        apps = [
            catalog.AppEntry("Custom", "editor.desktop", self.local / "editor.desktop", "editor", "",
                             "other", update_package="editor:amd64"),
            catalog.AppEntry("Later", "other.desktop", None, "other", "", "apt", package="unavailable"),
            catalog.AppEntry("Original", "snap.desktop", None, "snap", "", "snap", package="original"),
            catalog.AppEntry("Other", "other-snap.desktop", None, "snap", "", "snap", package="new"),
        ]
        catalog._classify(apps)
        self.assertEqual([app.preinstalled for app in apps], [True, False, True, False])
        self.assertIsNone(apps[0].package)
        self.assertEqual(apps[0].update_package, "editor:amd64")
        (catalog._INSTALLER / "initial-status").unlink()
        (snap_dir / "original_123.snap").unlink()
        catalog._classify(apps)
        self.assertTrue(all(app.preinstalled is None for app in apps))
        self.assertTrue(all(app.category == "personal" for app in apps))

    def test_same_program_on_different_machines_uses_local_evidence(self):
        entry = catalog.AppEntry("Editor", "editor.desktop", None, "run", "", "apt", "example:amd64")
        catalog._INSTALLER.mkdir()
        status = catalog._INSTALLER / "initial-status"
        for name, category in (("example", "system"), ("another", "personal")):
            status.write_text(f"Package: {name}\nStatus: install ok installed\n")
            catalog._classify([entry])
            self.assertEqual(entry.category, category)
        catalog.desktop_defaults.assert_not_called()
        status.unlink()
        catalog.desktop_defaults.return_value = {"example"}
        catalog._classify([entry])
        catalog.desktop_defaults.assert_called_once_with({"example"})
        self.assertEqual(entry.category, "system")
        self.assertIsNone(entry.preinstalled)
        self.assertTrue(entry.desktop_default)
        catalog.desktop_defaults.return_value = set()
        catalog._classify([entry])
        self.assertEqual(entry.category, "personal")
        self.assertFalse(entry.desktop_default)

    def test_name_keywords_description_source_and_multiple_terms(self):
        self.launcher(self.local / "wechat.desktop", Name="WeChat", GenericName="Messenger",
                      Keywords="Chat;Contacts;", Comment="Talk to friends", **{"Name[zh_CN]": "微信"})
        entry, = catalog.discover_apps()
        for query in ("", "  微信  ", "WECHAT messenger", "friends", "ｗｅｉｘｉｎ", "微信 其他来源", "contacts"):
            with self.subTest(query=query):
                self.assertTrue(entry.matches(query))
        self.assertFalse(entry.matches("微信 未匹配词"))
        vscode = catalog.AppEntry("Visual Studio Code", "com.microsoft.VSCode.desktop", None,
                                  "code", "code", "apt", "code-insiders")
        self.assertTrue(vscode.matches("visualstudiocode deb"))
        self.assertTrue(vscode.matches("VS code ＡＰＴ"))
        self.assertTrue(vscode.matches("com.microsoft.vscode insiders"))

    def test_package_lookup_is_batched_and_never_trusts_user_paths(self):
        system = Path("/usr/share/applications")
        good = system / "vim.desktop"
        another = system / "ambiguous.desktop"
        user = self.local / "vim.desktop"
        output = f"vim-common: {good}\npkg1, pkg2: {another}\nother: {user}\n"
        with patch.object(catalog.shutil, "which", return_value="/usr/bin/dpkg-query"), \
                patch.object(catalog.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, output)) as run:
            self.assertEqual(catalog._package_owners([good, another, user]), {good: "vim-common"})
            run.assert_called_once()
            self.assertNotIn(str(user), run.call_args.args[0])
            self.assertIn(str(another), run.call_args.args[0])

    def test_custom_icon_and_actions_preserve_the_verified_deb_update_target_only(self):
        from updates import target_for, UpdateTarget
        program = self.home / "editor"
        program.touch(mode=0o755)
        cmd = f"{program} --open-file %U"
        original = self.launcher(self.system / "editor.desktop", cmd, Icon="standard")
        local = self.local / original.name
        for name, line, owner, expected in (
                ("Example", cmd, "editor", UpdateTarget("apt", "editor")),
                ("Different", cmd, "editor", None),
                ("Example", cmd + " --unrelated", "editor", None),
                ("Example", cmd, "other-package", None)):
            self.launcher(local, line, Icon="/my/icon.svg", Actions="custom;", Name=name)
            result = subprocess.CompletedProcess([], 0, f"editor: {original}\n{owner}: {program}\n")
            with patch.object(catalog, "_DEB_MENU", self.system), \
                    patch.object(catalog.subprocess, "run", return_value=result):
                entry, = catalog.discover_apps()
            self.assertEqual((entry.source, entry.package), ("other", None))
            self.assertEqual(target_for(entry), expected)
            self.assertEqual(entry.icon, "/my/icon.svg")

    def test_proxy_copy_keeps_the_package_and_the_users_launch_command(self):
        program = self.home / "editor"
        program.touch(mode=0o755)
        original = self.launcher(self.system / "editor.desktop", f"{program} %U")
        proxy = "http://127.0.0.1:7890"
        cmd = f"/usr/bin/env HTTPS_PROXY={proxy} {program} --proxy-server={proxy} %U"
        local = self.launcher(self.local / original.name, cmd, TryExec=program)
        result = subprocess.CompletedProcess([], 0, f"editor: {original}\neditor: {program}\n")
        with patch.object(catalog, "_DEB_MENU", self.system), \
                patch.object(catalog.subprocess, "run", return_value=result):
            entry, = catalog.discover_apps()
        self.assertEqual((entry.source, entry.package), ("apt", "editor"))
        self.assertEqual((entry.desktop_path, entry.exec_line), (local, cmd))

    def test_uninstalled_program_is_not_kept_alive_by_its_proxy_launcher(self):
        missing = self.home / "removed"
        self.launcher(self.local / "removed.desktop",
                      f"/usr/bin/env HTTP_PROXY=http://127.0.0.1:7890 {missing} %U", TryExec=missing)
        self.assertEqual(catalog.discover_apps(), [])

    def test_proxy_copy_never_infers_ownership_from_a_filename_or_different_package(self):
        program = self.home / "editor"
        program.touch(mode=0o755)
        original = self.launcher(self.system / "editor.desktop", f"{program} %U")
        cmd = f"/usr/bin/env HTTP_PROXY=http://127.0.0.1:7890 {program} %U"
        for command, title, owner in (
            (cmd.replace(str(program), "/bin/true"), "Example", "editor"),
            (cmd + " --unrelated", "Example", "editor"),
            (cmd.replace("HTTP_PROXY=", "OTHER="), "Example", "editor"),
            (cmd, "Different app", "editor"),
            (cmd, "Example", "editor-helper"),
        ):
            with self.subTest(command=command, title=title, owner=owner):
                self.launcher(self.local / original.name, command, TryExec=program, Name=title)
                result = subprocess.CompletedProcess([], 0, f"editor: {original}\n{owner}: {program}\n")
                with patch.object(catalog, "_DEB_MENU", self.system), \
                        patch.object(catalog.subprocess, "run", return_value=result):
                    entry, = catalog.discover_apps()
                self.assertEqual((entry.source, entry.package), ("other", None))

    def test_proxy_copy_replaced_during_package_lookup_cannot_inherit_the_package(self):
        program = self.home / "editor"
        program.touch(mode=0o755)
        original = self.launcher(self.system / "editor.desktop", f"{program} %U")
        cmd = f"/usr/bin/env HTTPS_PROXY=http://127.0.0.1:7890 {program} %U"
        local = self.launcher(self.local / original.name, cmd, TryExec=program)

        def lookup(*args, **kwargs):
            self.launcher(local, "/bin/true", Name="Different app")
            return subprocess.CompletedProcess([], 0, f"editor: {original}\neditor: {program}\n")

        with patch.object(catalog, "_DEB_MENU", self.system), \
                patch.object(catalog.subprocess, "run", side_effect=lookup):
            entry, = catalog.discover_apps()
        self.assertEqual((entry.name, entry.source, entry.package), ("Different app", "other", None))

    def test_snap_and_flatpak_use_exact_package_and_scope(self):
        self.launcher(self.snap / "sample_tool.desktop", "env HINT=foo /snap/bin/sample.tool %U",
                      **{"X-SnapInstanceName": "sample"})
        self.launcher(self.snap / "wrong_tool.desktop", "/snap/bin/unrelated")
        command = "/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=test --file-forwarding "
        self.launcher(self.flatpak_user / "org.test.Tool.desktop", command + "org.test.Tool @@ %U @@",
                      **{"X-Flatpak": "org.test.Tool"})
        self.launcher(self.flatpak_system / "com.test.System.desktop", command + "com.test.System")
        self.launcher(self.flatpak_system / "org.test.Other.desktop", command + "org.test.Tool")
        self.launcher(self.local / "flatpak-helper.desktop", "/bin/echo flatpak run org.test.Fake")
        entries = {e.desktop_id: (e.source, e.package, e.flatpak_scope) for e in catalog.discover_apps()}
        self.assertEqual(entries["sample_tool.desktop"], ("snap", "sample", None))
        self.assertEqual(entries["wrong_tool.desktop"], ("snap", None, None))
        self.assertEqual(entries["org.test.Tool.desktop"], ("flatpak", "org.test.Tool", "user"))
        self.assertEqual(entries["com.test.System.desktop"], ("flatpak", "com.test.System", "system"))
        self.assertIsNone(entries["org.test.Other.desktop"][1])
        self.assertEqual(entries["flatpak-helper.desktop"], ("other", None, None))

    def test_localized_appimage_folders_stable_ids_and_symlinks(self):
        directories = [self.downloads, self.home / "Applications", self.home / "Downloads", self.home / "下载"]
        files = []
        for index, directory in enumerate(directories):
            directory.mkdir(exist_ok=True)
            image = directory / ("测试.appimage" if index == 0 else "测试.AppImage")
            image.touch()
            files.append(image)
        (self.downloads / "链接.APPIMAGE").symlink_to(files[-1])
        entries = catalog.discover_apps()
        self.assertEqual({e.appimage_path for e in entries}, set(files))
        self.assertEqual(len({e.desktop_id for e in entries}), len(files))
        ids = {e.appimage_path: e.desktop_id for e in entries}
        files[1].rename(files[1].with_suffix(".old"))
        self.assertEqual(len(catalog.discover_apps()), 3)
        for entry in catalog.discover_apps():
            self.assertEqual(entry.desktop_id, ids[entry.appimage_path])

    def test_integrated_appimage_is_not_duplicated_and_exec_round_trips(self):
        image = self.downloads / "My '特殊' 100%F $tool.AppImage"
        image.touch()
        original, = catalog.discover_apps()
        self.assertEqual(catalog._command(catalog._exec_argv(original.exec_line)), [str(image)])
        launcher = self.launcher(self.local / original.desktop_id, original.exec_line,
                                 **{"X-UbuntuAppManager-AppImage": image})
        integrated, = catalog.discover_apps()
        self.assertEqual(integrated.source, "appimage")
        self.assertEqual(integrated.desktop_path, launcher)
        self.assertEqual(integrated.appimage_path, image)
        self.launcher(launcher, original.exec_line)
        legacy, = catalog.discover_apps()
        self.assertIsNone(legacy.appimage_path)

    def test_duplicate_directory_aliases_do_not_duplicate_downloads(self):
        (self.home / "Downloads").symlink_to(self.downloads, target_is_directory=True)
        (self.downloads / "A-Tool.APPIMAGE").touch()
        (self.downloads / "newline\nfile.AppImage").touch()
        app, = catalog.discover_apps()
        self.assertEqual(app.name, "A-Tool")

    def test_untrusted_markers_cannot_authorize_file_operations(self):
        owned = self.downloads / "app.AppImage"
        outside = self.home / "outside.AppImage"
        linked = self.downloads / "link.AppImage"
        owned.touch()
        outside.touch()
        linked.symlink_to(owned)
        for directory, actual, marker in (
            (self.local, owned, outside),
            (self.local, outside, outside),
            (self.local, linked, linked),
            (self.system, owned, owned),
        ):
            path = self.launcher(directory / "untrusted.desktop", str(actual),
                                 **{"X-UbuntuAppManager-AppImage": marker})
            self.assertIsNone(catalog._load_desktop(path).appimage_path)


if __name__ == "__main__":
    unittest.main()
