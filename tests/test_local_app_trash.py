"""在临时用户目录中验证本地应用通过 GIO 卸载和还原。"""

import base64
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote


def check_round_trip():
    # 在子进程设置 HOME 后才导入 GLib，以免复用真实用户的目录缓存。
    from gi.repository import GLib
    import catalog
    import cli_tools
    import local_apps
    import running_apps

    home = Path(sys.argv[1])
    data = home / ".local/share"
    assert Path.home() == home and Path(GLib.get_user_data_dir()) == data
    assert catalog.USER_APPLICATIONS == data / "applications"
    catalog.APPLICATION_DIRS = [catalog.USER_APPLICATIONS]
    cli_tools._APT_ROOT = home

    bundle = data / "antigravity"
    binary = bundle / "antigravity-app"
    wrapper = home / ".local/bin/antigravity"
    icon = data / "icons/antigravity.png"
    menu = catalog.USER_APPLICATIONS / "antigravity.desktop"
    desktop = home / "桌面"
    shortcut = desktop / menu.name
    launcher = (f"[Desktop Entry]\nType=Application\nName=Antigravity\nComment=Google Antigravity\n"
                f"Exec={wrapper} %F\nIcon={icon}\nStartupWMClass=Antigravity\n").encode()
    files = {
        binary: b"\x7fELF\x02\x01\x01" + bytes(100),
        bundle / "resources/app.asar": b"test archive",
        bundle / "resources.pak": b"test resources",
        bundle / "locales/en-US.pak": b"test locale",
        bundle / "version": b"42.0.0",
        bundle / "icudtl.dat": b"test data",
        wrapper: (f'#!/usr/bin/env bash\nexport HTTP_PROXY="http://127.0.0.1:7890"\n'
                  f'exec {binary} --proxy-server="http://127.0.0.1:7890" "$@"\n').encode(),
        icon: base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                               "+A8AAQUBAScY42YAAAAASUVORK5CYII="),
        menu: launcher,
        shortcut: launcher + b"# desktop copy\n",
    }
    kept = {
        data / "antigravity.2.38.0.bak/antigravity-app": b"previous version",
        home / ".config/Antigravity/settings.json": b"{}",
        home / "Documents/antigravity.txt": b"personal notes",
    }
    for path, content in (files | kept).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for executable in (binary, wrapper, menu, shortcut):
        executable.chmod(0o755)
    alias = bundle / "antigravity"
    alias.symlink_to(binary.name)
    helper = bundle / "libexec/helper"
    helper.parent.mkdir()
    shutil.copy2("/usr/bin/sleep", helper)

    entry, = catalog.discover_apps()
    plan = local_apps.plan_local_removal(entry, desktop)
    child = subprocess.Popen([str(helper), "30"])
    try:
        try:
            local_apps.trash_local_app(entry, desktop, plan)
        except running_apps.AppRunning:
            pass
        else:
            raise AssertionError("running helper must block local removal")
        assert child.poll() is None and all(p.exists() for p in files)
    finally:
        child.terminate()
        child.wait(timeout=3)
    local_apps.trash_local_app(entry, desktop, plan)
    expected = {bundle, wrapper, icon, menu, shortcut}
    assert not any(path.exists() or path.is_symlink() for path in expected)
    assert not catalog.discover_apps()
    assert all(path.read_bytes() == content for path, content in kept.items())

    # 程序目录和启动脚本同名，两份启动器也同名，按回收站记录逐一还原。
    trash = data / "Trash"
    restored = set()
    for info in (trash / "info").glob("*.trashinfo"):
        key = GLib.KeyFile()
        key.load_from_file(str(info), GLib.KeyFileFlags.NONE)
        original = Path(unquote(key.get_string("Trash Info", "Path")))
        assert original in expected and not original.exists() and not original.is_symlink(), original
        (trash / "files" / info.stem).rename(original)
        restored.add(original)
    assert restored == expected
    assert all(path.read_bytes() == content for path, content in files.items())
    assert alias.is_symlink() and alias.readlink() == Path(binary.name)
    assert all(path.stat().st_mode & 0o100 for path in (wrapper, binary, shortcut))
    assert catalog.discover_apps() == [entry]


class LocalAppTrashTest(unittest.TestCase):
    def test_bundle_and_launchers_can_be_recovered_together(self):
        with tempfile.TemporaryDirectory(prefix="manager-local-app-") as tmp:
            home = Path(tmp)
            env = dict(HOME=tmp, XDG_DATA_HOME=str(home / ".local/share"),
                       XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
                       LC_ALL="C.UTF-8", PATH="/usr/bin:/bin", GIO_USE_VFS="local")
            result = subprocess.run(
                [sys.executable, "-B", "-s", "-c", "import tests.test_local_app_trash as t; t.check_round_trip()", tmp],
                cwd=Path(__file__).resolve().parents[1], env=env, text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
