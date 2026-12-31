"""在临时用户目录验证菜单、图标和卸载。测试不会启动图形程序。"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gi.repository import Gio, GLib


class InstallTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("dpkg-deb"), "需要 dpkg-deb")
    def test_shareable_deb_uses_system_paths_and_includes_no_local_state(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="管家 打包-") as tmp:
            home = Path(tmp)
            data = home / "个人数据"
            output = home / "输出"
            root = home / "解包"
            config = home / ".config/ubuntu-app-manager"
            config.mkdir(parents=True)
            (config / "categories.json").write_text('{"only-on-build-machine":"personal"}')
            env = dict(os.environ, HOME=tmp, XDG_DATA_HOME=str(data), XDG_CONFIG_HOME=str(config.parent),
                       SOURCE_DATE_EPOCH="1700000000")

            def run(*args):
                return subprocess.run(args, env=env, cwd=home, check=True, text=True, capture_output=True).stdout

            run(source / "build-deb.sh", output)
            package, = output.glob("ubuntu-app-manager_*_all.deb")
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            self.assertEqual((output / (package.name + ".sha256")).read_text(), digest + "  " + package.name + "\n")
            run(source / "build-deb.sh", output)
            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), digest)
            self.assertFalse(data.exists())
            self.assertEqual(run("dpkg-deb", "-f", package, "Package").strip(), "ubuntu-app-manager")
            self.assertEqual(run("dpkg-deb", "-f", package, "Architecture").strip(), "all")
            self.assertIn("gir1.2-gtk-4.0", run("dpkg-deb", "-f", package, "Depends"))
            from app_info import PROJECT_URL, VERSION
            self.assertEqual(run("dpkg-deb", "-f", package, "Homepage").strip(), PROJECT_URL)
            self.assertTrue(run("dpkg-deb", "-f", package, "Version").startswith(VERSION + "-"))
            run("dpkg-deb", "-R", package, root)
            self.assertEqual((root / "usr/share/doc/ubuntu-app-manager/copyright").read_bytes(),
                             (source / "LICENSE").read_bytes())
            self.assertEqual({p.name for p in (root / "DEBIAN").iterdir()}, {"control", "md5sums"})
            appdir = root / "usr/share/ubuntu-app-manager"
            for path in root.rglob("*"):
                self.assertFalse(path.is_symlink())
                if not path.is_file():
                    continue
                content = path.read_bytes()
                for marker in (str(source), tmp, "only-on-build-machine"):
                    self.assertNotIn(marker.encode(), content, path)
                self.assertNotIn(path.suffix, (".log", ".json", ".pyc", ".snap"))
                self.assertFalse(path.name.startswith("test_"))
                if path.parent == appdir:
                    self.assertEqual(content, (source / "src" / path.name).read_bytes())
            self.assertTrue((appdir / "app_manager.py").is_file())
            self.assertTrue((appdir / "cli_tools.py").is_file())
            self.assertTrue((root / "usr/share/icons/hicolor/scalable/apps/ubuntu-app-manager.svg").is_file())
            for suffix, arguments in (("", []), ("-deb", ["%F"])):
                desktop = root / f"usr/share/applications/ubuntu-app-manager{suffix}.desktop"
                if shutil.which("desktop-file-validate"):
                    run("desktop-file-validate", desktop)
                app = Gio.DesktopAppInfo.new_from_filename(str(desktop))
                self.assertEqual(GLib.shell_parse_argv(app.get_commandline())[1],
                                 ["/usr/bin/python3", "/usr/share/ubuntu-app-manager/app_manager.py", *arguments])
            run("/usr/bin/python3", "-B", "-s", "-c",
                f"import sys; sys.path.insert(0, {str(appdir)!r}); import app_manager, web_uninstall")

    def test_install_update_uninstall(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="管家 测试-") as tmp:
            home = Path(tmp)
            data = home / "应用数据"
            install = data / "ubuntu-app-manager"
            icon = data / "icons/hicolor/scalable/apps/ubuntu-app-manager.svg"
            launcher = data / "applications/ubuntu-app-manager.desktop"
            handler = data / "applications/ubuntu-app-manager-deb.desktop"
            mimeapps = home / ".config/mimeapps.list"
            mimeapps.parent.mkdir()
            settings = "[Default Applications]\napplication/vnd.debian.binary-package=example.desktop\n"
            mimeapps.write_text(settings)
            env = dict(os.environ, HOME=tmp, XDG_DATA_HOME=str(data), XDG_CONFIG_HOME=str(mimeapps.parent))

            def run(script):
                subprocess.run([source / script], env=env, cwd=home, check=True, capture_output=True)

            run("install.sh")
            self.assertEqual((install / "LICENSE").read_bytes(), (source / "LICENSE").read_bytes())
            note = install / "保留.txt"
            note.write_text("个人文件")
            icon.write_text("旧图标")
            run("install.sh")
            for name in ("app_manager.py", "app_info.py", "self_update.py", "catalog.py", "cli_files.py", "cli_npm.py", "cli_tools.py",
                         "operations.py", "running_apps.py", "local_apps.py", "steam_cleanup.py",
                         "storage_rules.py", "storage_scan.py", "storage_charts.py", "storage_view.py", "browser_window.py",
                         "background_browser.py", "web_uninstall.py", "ui_widgets.py", "update_model.py",
                         "apt_updates.py", "store_updates.py", "updates.py", "update_view.py",
                         "release_http.py", "release_sources.py", "release_providers.py", "release_vendors.py",
                         "release_updates.py", "release_view.py", "deb_install.py", "deb_view.py", "style.css", icon.name):
                self.assertEqual((install / name).read_bytes(), (source / "src" / name).read_bytes())
            self.assertEqual(icon.read_bytes(), (source / "src" / icon.name).read_bytes())
            if shutil.which("desktop-file-validate"):
                subprocess.run(["desktop-file-validate", launcher], check=True, env=env)
                subprocess.run(["desktop-file-validate", handler], check=True, env=env)
            app = Gio.DesktopAppInfo.new_from_filename(str(launcher))
            self.assertEqual(app.get_name(), "应用管家")
            self.assertIn("软件管家", app.get_keywords())
            self.assertEqual(app.get_startup_wm_class(), icon.stem)
            self.assertIn(icon.stem, app.get_icon().get_names())
            _, argv = GLib.shell_parse_argv(app.get_commandline())
            self.assertEqual(argv, ["/usr/bin/python3", str(install / "app_manager.py")])

            opener = Gio.DesktopAppInfo.new_from_filename(str(handler))
            self.assertTrue(opener.get_nodisplay())
            self.assertTrue(any(Gio.content_type_equals(t, "application/vnd.debian.binary-package")
                                for t in opener.get_supported_types()))
            self.assertEqual(GLib.shell_parse_argv(opener.get_commandline())[1], argv + ["%F"])
            self.assertEqual(mimeapps.read_text(), settings)
            run("uninstall.sh")
            run("uninstall.sh")
            self.assertFalse(handler.exists())
            self.assertEqual(mimeapps.read_text(), settings)
            self.assertFalse(icon.exists())
            self.assertFalse(launcher.exists())
            self.assertEqual(list(install.iterdir()), [note])
            self.assertEqual(note.read_text(), "个人文件")


if __name__ == "__main__":
    unittest.main()
