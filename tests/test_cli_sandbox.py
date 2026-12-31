"""在独立 HOME 中实测 GIO 回收站和 npm。npm 用断网容器中的临时软件源。"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

SOURCE = Path(__file__).resolve().parents[1]


def native_trash():
    from gi.repository import GLib
    import cli_tools
    import operations

    home = Path.home()
    cli_tools._APT_ROOT = home
    data = home / ".local/share"
    assert Path(GLib.get_user_data_dir()) == data
    for command in ("agy", "qoderclicn"):
        prefix = home / (".gemini/bin" if command == "agy" else ".qoder-cn/bin/qoderclicn")
        prefix.mkdir(parents=True)
        binary = prefix / ("agy" if command == "agy" else "qoderclicn-1.0.0")
        link = home / ".local/bin" / command
        link.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"\x7fELFexample")
        binary.chmod(0o755)
        link.symlink_to(binary)
        if command == "agy":
            receipt = prefix / "agy.version.json"
            receipt.write_text(json.dumps({"schemaVersion": 1, "version": "1.0.0", "ino": binary.stat().st_ino,
                                           "size": binary.stat().st_size, "mtimeMs": binary.stat().st_mtime_ns / 1e6}))
            expected = {link, binary, receipt}
        else:
            version = prefix / "version.txt"
            version.write_text("1.0.0")
            source = prefix / ".qoderclicn-install-resource"
            source.write_text("curl-bash")
            expected = {link, binary, version, source}
        kept = (prefix / "older.old", prefix.parent / "personal.json")
        for path in kept:
            path.write_text("keep")
        tool = next(t for t in cli_tools.discover() if t.command == command)
        assert set(tool.removal_files) == expected
        operations.trash_cli(tool)
        assert not any(os.path.lexists(path) for path in expected)
        assert all(path.read_text() == "keep" for path in kept)
        assert command not in [t.command for t in cli_tools.discover()]
        restored = set()
        trash = data / "Trash"
        for info in (trash / "info").glob("*.trashinfo"):
            key = GLib.KeyFile()
            key.load_from_file(str(info), GLib.KeyFileFlags.NONE)
            path = Path(unquote(key.get_string("Trash Info", "Path")))
            assert path in expected and not os.path.lexists(path)
            (trash / "files" / info.stem).rename(path)
            info.unlink()
            restored.add(path)
        assert expected == restored and link.is_symlink() and link.resolve() == binary
        assert any(t.command == command and t.removal_files for t in cli_tools.discover())


def npm_in_container():
    import catalog
    import cli_tools
    import operations
    import updates

    assert Path.home() == Path("/tmp/cli-home") and not Path("/home").exists()
    home = Path.home()
    home.mkdir()
    # 容器中宿主的系统文件会映射到 nobody，复制一份用户自有的 Node 运行环境。
    prefix = home / ".local/opt/node-user-sandbox"
    (prefix / "bin").mkdir(parents=True)
    shutil.copy2("/runtime/node", prefix / "bin/node")
    npm = prefix / "lib/node_modules/npm"
    shutil.copytree("/runtime/npm", npm, symlinks=True)
    (prefix / "bin/npm").symlink_to(npm / "bin/npm-cli.js")
    (prefix / "bin/npx").symlink_to(npm / "bin/npx-cli.js")
    # CI 的共享工具缓存可能允许其他用户写入。只给沙箱内的新副本设置常规安装权限。
    (prefix / "bin/node").chmod(0o755)
    (npm / "bin/npm-cli.js").chmod(0o755)
    catalog.APPLICATION_DIRS = [home / ".local/share/applications"]
    catalog.appimage_dirs = lambda: ()
    archives = {}
    latest = "2.0.0"

    class Registry(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            key = unquote(self.path.lstrip("/"))
            if key in archives:
                data = archives[key]
                content = "application/octet-stream"
            elif key in packages:
                data = json.dumps({"name": key, "dist-tags": {"latest": latest},
                                   "versions": packages[key]}).encode()
                content = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    packages = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), Registry) as registry:
        url = "http://127.0.0.1:%d/" % registry.server_port
        for name, command in (("@example/thing", "thing"), ("untouched", "untouched")):
            versions = packages[name] = {}
            for ver in ("1.0.0", "2.0.0", "3.0.0"):
                manifest = {"name": name, "version": ver, "bin": {command: "index.js", command + "-alt": "index.js"}}
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                    files = {"package.json": json.dumps(manifest).encode(),
                             "index.js": b"#!/bin/sh\ntouch /tmp/cli-called\n"}
                    for filename, data in files.items():
                        entry = tarfile.TarInfo("package/" + filename)
                        entry.size = len(data)
                        entry.mode = 0o755 if filename.endswith(".js") else 0o644
                        tar.addfile(entry, io.BytesIO(data))
                path = command + "-" + ver + ".tgz"
                data = archives[path] = buf.getvalue()
                versions[ver] = {**manifest, "dist": {"tarball": url + path, "shasum": hashlib.sha1(data).hexdigest()}}
        os.environ["npm_config_registry"] = url
        os.environ["npm_config_prefix"] = str(home / "decoy")
        os.environ["npm_config_fetch_retries"] = "0"
        # 安装测试包的初始版本。虚拟文件系统中没有宿主机的目录或注册表。
        threading.Thread(target=registry.serve_forever, daemon=True).start()
        try:
            subprocess.run([prefix / "bin/node", npm / "bin/npm-cli.js",
                            "install", "--global", "--prefix", str(prefix),
                            "--no-fund", "--no-audit", "--no-update-notifier", "--",
                            "@example/thing@1.0.0", "untouched@1.0.0"], check=True)
            groups = updates.group_apps(catalog.discover_apps())
            assert len(groups) == 2, groups
            report = updates.check_updates(groups)
            assert len(report.items) == 2 and not report.errors, report
            item = next(i for i in report.items if i.target.package == "@example/thing")
            assert item.available == "2.0.0"
            plan = updates.prepare_updates((item,))
            latest = "3.0.0"  # 确认以后才发布的版本不能被顺带安装。
            result = updates.perform_updates(plan, lambda *_: None)
            assert result == updates.Result(1), result
            tools = {t.command: t for t in cli_tools.discover()}
            assert tools["thing"].version == "2.0.0" and tools["untouched"].version == "1.0.0", tools
            assert set(tools["thing"].aliases) == {"thing", "thing-alt"}
            with unittest.TestCase().assertRaises(OSError):
                operations.run_cli_command(groups[item.target][0].cli, uninstall=True)
            removed = operations.run_cli_command(tools["thing"], uninstall=True)
            assert removed.returncode == 0, removed
            assert not (prefix / "lib/node_modules/@example/thing").exists()
            assert not any(os.path.lexists(prefix / "bin" / n) for n in ("thing", "thing-alt"))
            assert [t.command for t in cli_tools.discover() if t.target] == ["untouched"]
            assert not Path("/tmp/cli-called").exists()
            assert not (home / "decoy/lib/node_modules/@example/thing").exists()
        finally:
            registry.shutdown()


class CliIntegrationTests(unittest.TestCase):
    def test_native_files_trash_and_restore_without_touching_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, XDG_DATA_HOME=tmp + "/.local/share", PATH="/usr/bin:/bin",
                       GIO_USE_VFS="local", LC_ALL="C.UTF-8")
            result = subprocess.run([sys.executable, "-B", "-s", "-c", "import tests.test_cli_sandbox as t; t.native_trash()"],
                                    cwd=SOURCE, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("bwrap"), "需要 Bubblewrap")
    def test_isolated_real_npm_exact_version_then_uninstall(self):
        # On CI, Node can live in a hosted tool cache outside /usr.
        node, npm = shutil.which("node"), shutil.which("npm")
        if not node or not npm:
            self.skipTest("需要 Node.js 和 npm")
        entry = Path(npm).resolve()
        if entry.parts[-2:] != ("bin", "npm-cli.js") or not (entry.parents[1] / "package.json").is_file():
            self.skipTest("未找到标准的 npm 安装目录")
        sandbox = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                   "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                   "--tmpfs", "/tmp", "--tmpfs", "/etc", "--chdir", "/tmp",
                   "--ro-bind", str(Path(node).resolve()), "/runtime/node",
                   "--ro-bind", str(entry.parents[1]), "/runtime/npm",
                   "--ro-bind", str(SOURCE / "src"), "/project/src",
                   "--ro-bind", str(SOURCE / "tests"), "/project/tests",
                   "--setenv", "HOME", "/tmp/cli-home", "--setenv", "LC_ALL", "C.UTF-8",
                   "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "PYTHONPATH", "/project/src:/project"]
        if subprocess.run([*sandbox, "/bin/true"], capture_output=True, timeout=5).returncode:
            self.skipTest("当前系统无法创建隔离命名空间")
        result = subprocess.run([*sandbox, "/usr/bin/python3", "-B", "-s", "-c",
                                 "import tests.test_cli_sandbox as t; t.npm_in_container()"],
                                text=True, capture_output=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
