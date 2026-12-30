"""在无网络、独立软件源和 dpkg 数据库中做端到端更新，不申请系统授权。"""
import importlib.util
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("bwrap", "apt-get", "dpkg-deb", "apt-ftparchive", "dpkg")
# 入口仅由 bwrap 调用。所有可写目录均处于一次性内存文件系统内。
SANDBOX = [
    "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
    "--uid", "0", "--gid", "0", "--clearenv",
    "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
    "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
    "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/etc",
    "--tmpfs", "/var", "--tmpfs", "/opt", "--tmpfs", "/usr/share/applications",
    "--ro-bind", str(ROOT / "src"), "/project/src",
    "--ro-bind", str(ROOT / "tests"), "/project/tests",
    "--setenv", "LC_ALL", "C", "--setenv", "HOME", "/tmp/home",
    "--setenv", "PATH", "/usr/bin:/usr/sbin:/bin:/sbin", "--setenv", "PYTHONPATH", "/project/src:/project",
]

FIXTURE = r"""
set -euo pipefail
[[ ! -e /var/lib/dpkg/status && ! -e /etc/passwd && -f /project/src/apt_updates.py ]]
mkdir -p /etc/apt/{apt.conf.d,sources.list.d,preferences.d,trusted.gpg.d} /etc/dpkg /var/log/apt
mkdir -p /var/lib/apt/lists/partial /var/cache/apt/archives/partial /var/lib/dpkg/{updates,info,parts,triggers}
echo 'root:x:0:0:root:/tmp/home:/bin/sh' > /etc/passwd
echo 'root:x:0:' > /etc/group
touch /var/lib/dpkg/status /var/lib/dpkg/available
echo 'deb [trusted=yes] file:/tmp/repo ./' > /etc/apt/sources.list
cd /tmp
mkdir home repo
for ver in 1.0 2.0; do
  for name in demo-app demo-lib demo-other; do
    pkg="$name-$ver"
    mkdir -p "$pkg/DEBIAN" "$pkg/opt"
    printf 'Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: QA <qa@example.invalid>\nDescription: Offline demo\n' \
        "$name" "$ver" > "$pkg/DEBIAN/control"
    if [[ "$name" != demo-lib ]]; then
      mkdir -p "$pkg/usr/share/applications"
      printf '[Desktop Entry]\nType=Application\nName=%s\nExec=/usr/bin/true\n' \
          "$name" > "$pkg/usr/share/applications/$name.desktop"
    fi
    if [[ "$name" = demo-app ]]; then echo "Depends: demo-lib (= $ver)" >> "$pkg/DEBIAN/control"; fi
    echo "$ver" > "$pkg/opt/$name"
    dpkg-deb --build --root-owner-group "$pkg" >/dev/null
    if [[ "$ver" = 2.0 ]]; then mv "$pkg.deb" repo/; fi
  done
done
dpkg --install demo-lib-1.0.deb demo-app-1.0.deb demo-other-1.0.deb
(cd repo && apt-ftparchive packages . > Packages)
/usr/bin/python3 -B - <<'END'
from pathlib import Path
import apt_updates
import updates
apt_updates._AUTH = ()  # 仅容器内部的临时 root，测试永远不调用 pkexec。
updates.refresh_sources()
apps = updates.group_apps(updates.discover_apps())
report = updates.check_updates(apps)
assert len(report.items) == 2 and not report.errors, report
plan = updates.prepare_updates(u for u in report.items if u.target.package == "demo-app")
assert len(plan.dependencies) == 1 and plan.dependencies[0].target.package == "demo-lib"
events = []
result = updates.perform_updates(plan, lambda *args: events.append(args))
assert result.completed == 1 and not result.error, result
assert any(percent is not None for _, percent in events), events
for app in ("demo-app", "demo-lib", "demo-other"):
    version = "1.0" if app == "demo-other" else "2.0"
    assert Path("/opt", app).read_text().strip() == version, app
assert [u.target.package for u in updates.check_updates(apps).items] == ["demo-other"]
END
"""


class AptSandboxTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(t) for t in TOOLS) and importlib.util.find_spec("apt"),
                         "需要 Bubblewrap、python3-apt 及 APT 测试工具")
    def test_update_only_selected_package_and_dependencies(self):
        probe = subprocess.run([*SANDBOX, "/bin/true"], capture_output=True, timeout=8)
        if probe.returncode:
            self.skipTest("本机不支持隔离的用户命名空间")
        result = subprocess.run([*SANDBOX, "/bin/bash"], input=FIXTURE, capture_output=True,
                                text=True, errors="replace", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
