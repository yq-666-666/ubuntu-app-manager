"""在独立用户目录中用真实的 GIO 回收站验证 AppImage 卸载和还原。"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


# GLib 会缓存用户目录，必须在导入前为子进程设置好隔离环境。
ROUND_TRIP = """
import sys
from pathlib import Path
from urllib.parse import unquote

from gi.repository import GLib
import catalog
import cli_tools
import operations

home = Path(sys.argv[1])
data = home / "data"
assert Path.home() == home and Path(GLib.get_user_data_dir()) == data
assert catalog.USER_APPLICATIONS == data / "applications"
catalog.APPLICATION_DIRS = [catalog.USER_APPLICATIONS]
cli_tools._APT_ROOT = home
desktop = home / "Desktop"
image = home / "Applications" / "示例 100%F.AppImage"
image.parent.mkdir()
image.write_bytes(b"AppImage test fixture")

# 先创建快捷方式再集成，两份同名启动器的内容不同，能验证是否分别还原。
raw, = catalog.discover_apps()
operations.create_shortcut(raw, desktop, operations.appimage_approval(raw))
launcher = operations.integrate_appimage(raw, operations.appimage_approval(raw))
entry, = catalog.discover_apps()
shortcut = desktop / entry.desktop_id
before = {path: path.read_bytes() for path in (image, launcher, shortcut)}
assert shortcut.name == launcher.name and before[shortcut] != before[launcher]

plan = operations.plan_appimage_removal(entry, desktop)
operations.trash_appimage(entry, desktop, plan)
assert not any(path.exists() for path in before)
assert not catalog.discover_apps()

trash = data / "Trash"
restored = {}
for info in (trash / "info").glob("*.trashinfo"):
    key = GLib.KeyFile()
    key.load_from_file(str(info), GLib.KeyFileFlags.NONE)
    path = Path(unquote(key.get_string("Trash Info", "Path")))
    assert path in before and not path.exists(), path
    (trash / "files" / info.stem).rename(path)
    restored[path] = path.read_bytes()
assert restored == before
assert catalog.discover_apps() == [entry]
"""


class AppImageTrashTest(unittest.TestCase):
    def test_integrated_image_and_both_launchers_can_be_recovered(self):
        with tempfile.TemporaryDirectory(prefix="manager-appimage-") as tmp:
            home = Path(tmp)
            env = dict(HOME=tmp, XDG_DATA_HOME=str(home / "data"),
                       XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
                       LC_ALL="C.UTF-8", PATH="/usr/bin:/bin", GIO_USE_VFS="local")
            result = subprocess.run(
                [sys.executable, "-B", "-s", "-", tmp], cwd=Path(__file__).resolve().parents[1] / "src",
                input=ROUND_TRIP, env=env, text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
