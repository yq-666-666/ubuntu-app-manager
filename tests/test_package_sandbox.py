"""在断网、一次性文件系统内安装实际发布包。宿主机不调用 dpkg 安装。"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
DEPS = ("python3", "python3-gi", "python3-apt", "gir1.2-gtk-4.0", "apt", "pkexec", "ca-certificates")

# 只有 bwrap 可以运行下列代码。实际写入目标 /usr/share、/etc 和 /var 都在内存中。
INSTALL = r"""
set -euo pipefail
[[ ! -e /var/lib/dpkg/status && ! -e /etc/passwd && ! -e /home && -r /inputs/status ]]
mkdir -p /etc/dpkg /etc/apt/{apt.conf.d,sources.list.d,preferences.d} /var/log/apt /home/demo/桌面
mkdir -p /var/lib/dpkg/{updates,info,parts,triggers} /var/lib/apt/lists/partial /var/cache/apt/archives/partial
printf 'root:x:0:0:root:/home/demo:/bin/sh\n' >/etc/passwd
printf 'root:x:0:\n' >/etc/group
cp /inputs/status /var/lib/dpkg/status
touch /var/lib/dpkg/available /etc/apt/sources.list
cd /tmp
deb=(/inputs/*.deb)
apt-get --simulate --no-install-recommends install "${deb[0]}"
dpkg --install "${deb[0]}"
cd /
md5sum --quiet -c /var/lib/dpkg/info/ubuntu-app-manager.md5sums
cd /usr/share/ubuntu-app-manager
test -f /usr/share/applications/ubuntu-app-manager.desktop
test ! -e "$HOME/.config/ubuntu-app-manager"
/usr/bin/python3 -Bs - <<'PY'
from pathlib import Path
import catalog
import operations
import app_manager
assert Path(app_manager.__file__).parent == Path("/usr/share/ubuntu-app-manager")
app, = catalog.discover_apps()
assert app.package == "ubuntu-app-manager" and app.category == "personal", app
assert not operations.load_categories() and not operations.load_favorites()
operations.save_categories({app.desktop_id: "system"})
PY
if [[ -x /runtime/Xvfb ]]; then
    /runtime/xvfb-run -e /dev/stderr -a -s '-screen 0 1280x900x24 -nolisten tcp' /usr/bin/python3 -Bs - <<'PY'
import app_manager as manager
from app_manager import Gio, GLib, Gtk
app = Gtk.Application(application_id="org.local.DistributionTest", flags=Gio.ApplicationFlags.NON_UNIQUE)
app.register(None)
w = manager.AppManagerWindow(app)
w.present()
assert w.view == "personal" and len(w.apps) == 1 and not w.shown
w.select_view("system")
entry, = w.shown
assert entry.category_override == "system"
w._set_category(entry, None)
w.select_view("personal")
assert w.shown == [entry]
w.close()
PY
fi
cd /tmp
dpkg --install "${deb[0]}"
dpkg --remove ubuntu-app-manager
test ! -e /usr/share/applications/ubuntu-app-manager.desktop
test ! -e /usr/share/applications/ubuntu-app-manager-deb.desktop
test ! -e /usr/share/ubuntu-app-manager/app_manager.py
test ! -e /usr/share/icons/hicolor/scalable/apps/ubuntu-app-manager.svg
test -f "$HOME/.config/ubuntu-app-manager/categories.json"
"""


class DistributionTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(t) for t in ("bwrap", "dpkg-query", "dpkg-deb", "apt-get")),
                         "需要 Bubblewrap 和 Ubuntu 打包工具")
    def test_deb_on_clean_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 仅拷贝运行时依赖的版本字段，不带入宿主机的软件列表、日志和用户目录。
            fmt = ("Package: ${Package}\nStatus: ${Status}\nArchitecture: ${Architecture}\n"
                   "Version: ${Version}\nDescription: Runtime dependency\nMaintainer: Local QA <qa@localhost>\n\n")
            deps = subprocess.run(["dpkg-query", "-W", "-f=" + fmt, *DEPS], capture_output=True, text=True)
            if deps.returncode or deps.stdout.count("ok installed") != len(DEPS):
                self.skipTest("本机不具备此安装包需要的运行环境")
            (Path(tmp) / "status").write_text(deps.stdout)
            subprocess.run([SOURCE / "build-deb.sh", tmp], check=True, capture_output=True, timeout=20)
            sandbox = [
                "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--uid", "0", "--gid", "0",
                "--clearenv", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/sbin", "/sbin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/etc", "--tmpfs", "/var",
                # Hosted runners can have additional launchers under /usr/local/share/applications.
                "--tmpfs", "/usr/local", "--tmpfs", "/usr/share",
                "--ro-bind", tmp, "/inputs", "--setenv", "HOME", "/home/demo",
                "--setenv", "LC_ALL", "C.UTF-8", "--setenv", "PATH", "/runtime:/usr/bin:/usr/sbin:/bin:/sbin",
                "--setenv", "GIO_USE_VFS", "local", "--setenv", "GSETTINGS_BACKEND", "memory",
                "--setenv", "DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null", "--setenv", "GSK_RENDERER", "cairo",
                "--setenv", "GTK_A11Y", "none", "--chdir", "/tmp",
            ]
            # On Ubuntu 26.04, X11/xkb is a symlink into xkeyboard-config-2.
            for name in ("glib-2.0", "fonts", "fontconfig", "icons/Adwaita", "icons/hicolor/index.theme",
                         "gir-1.0", "gtk-4.0", "X11", "xkeyboard-config-2", "mime", "dpkg"):
                path = "/usr/share/" + name
                if Path(path).exists():
                    sandbox.extend(["--ro-bind", path, path])
            if Path("/etc/fonts").exists():
                sandbox.extend(["--ro-bind", "/etc/fonts", "/etc/fonts"])
            if all(shutil.which(tool) for tool in ("Xvfb", "xvfb-run", "xauth")):
                for tool in ("Xvfb", "xvfb-run", "awk"):
                    if program := shutil.which(tool):
                        sandbox.extend(["--ro-bind", os.path.realpath(program), "/runtime/" + tool])
            probe = subprocess.run([*sandbox, "/bin/true"], capture_output=True, timeout=8)
            if probe.returncode:
                self.skipTest("本机无法创建隔离命名空间 " + probe.stderr.decode(errors="replace"))
            result = subprocess.run([*sandbox, "/bin/bash"], input=INSTALL, capture_output=True,
                                    text=True, errors="replace", timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
