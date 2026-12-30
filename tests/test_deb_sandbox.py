"""在一次性离线系统中用真实 DEB 核对安装范围、版本和依赖。"""
import importlib.util
import shutil
import subprocess
import unittest

from tests.test_apt_sandbox import SANDBOX, TOOLS


# 仅由 bwrap 执行。/etc、/var、/opt 和 /tmp 都是独立的内存文件系统。
PREPARE = r"""
set -euo pipefail
[[ ! -e /var/lib/dpkg/status && ! -e /etc/passwd && -f /project/tests/test_deb_sandbox.py ]]
mkdir -p /etc/apt/{apt.conf.d,sources.list.d,preferences.d,trusted.gpg.d} /etc/dpkg /var/log/apt
mkdir -p /var/lib/apt/lists/partial /var/cache/apt/archives/partial /var/lib/dpkg/{updates,info,parts,triggers}
echo 'root:x:0:0:root:/tmp/home:/bin/sh' > /etc/passwd
echo 'root:x:0:' > /etc/group
touch /var/lib/dpkg/status /var/lib/dpkg/available
echo 'deb [trusted=yes] file:/tmp/repo ./' > /etc/apt/sources.list
cd /tmp
mkdir -p home/下载 repo

build_package() {
    local name="$1" version="$2" output="$3" body="$4" relation="$5"
    local arch="${6:-all}"
    local dir
    dir="$(mktemp -d)"
    mkdir -p "$dir/DEBIAN" "$dir/opt"
    printf 'Package: %s\nVersion: %s\nArchitecture: %s\nMaintainer: QA <qa@example.invalid>\nDescription: Offline demo\n' \
        "$name" "$version" "$arch" > "$dir/DEBIAN/control"
    if [[ -n "$relation" ]]; then echo "$relation" >> "$dir/DEBIAN/control"; fi
    echo "$body" > "$dir/opt/$name"
    dpkg-deb --build --root-owner-group "$dir" "$output" >/dev/null
}
build_package demo-lib 1.0 repo/lib.deb library ''
build_package demo-support 1.0 repo/support.deb support ''
build_package demo-race 1.0 race.deb race 'Depends: demo-support, demo-lib'
build_package demo-app 1.0 'home/下载/示例 软件 1.deb' first 'Depends: demo-lib (= 1.0)'
build_package demo-app 2.0 'home/下载/示例 软件 2.deb' second 'Depends: demo-lib (= 1.0)'
build_package demo-app 2.0 replacement.deb replaced 'Depends: demo-lib (= 1.0)'
build_package demo-addon 1.0 addon.deb addon 'Depends: demo-lib (= 1.0)'
build_package demo-conflict 1.0 conflict.deb conflict 'Conflicts: demo-app'
foreign=arm64
if [[ "$(dpkg --print-architecture)" == arm64 ]]; then foreign=amd64; fi
build_package demo-foreign 1.0 foreign.deb foreign '' "$foreign"
(cd repo && apt-ftparchive packages . > Packages)
apt-get update
"""

CHECKS = r"""
/usr/bin/python3 -B - <<'END'
from pathlib import Path
import subprocess
from unittest import TestCase
from unittest.mock import patch
import deb_install

deb_install._AUTH = ()  # 仅在隔离的临时 root 中运行，不启动 pkexec。
preview = deb_install.preview_deb
install = deb_install.install_deb
reject = TestCase().assertRaises
events = []

def progress(message, percent):
    events.append((message, percent))

downloads = Path.home() / "下载"
first = downloads / "示例 软件 1.deb"
second = downloads / "示例 软件 2.deb"
app = Path("/opt/demo-app")
lib = Path("/opt/demo-lib")
# APT 可能为当前系统不支持的架构生成有效的预演。
with reject(OSError):
    preview(Path("/tmp/foreign.deb"))
plan = preview(first)
assert (plan.package, plan.version, plan.architecture, plan.installed) == ("demo-app", "1.0", "all", ""), plan
assert [(d.target.package, d.current, d.available) for d in plan.dependencies] == [("demo-lib", "", "1.0")]
addon = preview(Path("/tmp/addon.deb"))
assert not app.exists() and not lib.exists()
install(plan, progress)
assert app.read_text().strip() == "first" and lib.read_text().strip() == "library"
assert events and first.is_file()

# 同一依赖已由第一次操作安装，之前的预演不能再代表当前变更。
with reject(OSError):
    install(addon, progress)
assert not Path("/opt/demo-addon").exists()

# 同版本和会移除现有应用的安装包都应在授权前被拒绝。
with reject(OSError):
    preview(first)
with reject(OSError):
    preview(Path("/tmp/conflict.deb"))
assert app.read_text().strip() == "first" and not Path("/opt/demo-conflict").exists()

# 同一包名和版本的另一份文件替换原路径后，之前的确认必须失效。
plan = preview(second)
assert plan.installed == "1.0" and plan.version == "2.0" and not plan.dependencies
saved = second.rename("/tmp/saved.deb")
Path("/tmp/replacement.deb").rename(second)
with reject(OSError):
    install(plan, progress)
assert app.read_text().strip() == "first"
saved.replace(second)

# 授权期间再出现的下载文件不能替代已经复核的内容。
execute = deb_install._execute
def change_during_authorization(command, callback):
    assert Path(command[-1]) != second
    second.write_bytes(b"new download")
    return execute(command, callback)

with patch.object(deb_install, "_execute", change_during_authorization):
    install(preview(second), progress)
assert app.read_text().strip() == "second" and second.read_bytes() == b"new download"
with reject(OSError):
    preview(first)
assert app.read_text().strip() == "second"
assert not list(Path("/tmp").glob("app-manager-deb-*"))

# 模拟复核完毕、授权期间另一个安装器移走了一个原本已安装的依赖。
subprocess.run(["dpkg", "--install", "/tmp/repo/support.deb"], check=True)
race = preview(Path("/tmp/race.deb"))
assert not race.dependencies
def dependency_changed(command, callback):
    subprocess.run(["dpkg", "--remove", "demo-support"], check=True)
    return execute(command, callback)
with patch.object(deb_install, "_execute", dependency_changed), reject(OSError):
    install(race, progress)
assert not Path("/opt/demo-race").exists() and not Path("/opt/demo-support").exists()
END
"""


class DebSandboxTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(t) for t in TOOLS) and importlib.util.find_spec("apt"),
                         "需要 Bubblewrap、python3-apt 及 APT 测试工具")
    def test_local_deb_install_upgrade_and_revalidation(self):
        sandbox = [*SANDBOX, "--setenv", "LC_ALL", "C.UTF-8"]
        probe = subprocess.run([*sandbox, "/bin/true"], capture_output=True, timeout=8)
        if probe.returncode:
            self.skipTest("本机不支持隔离的用户命名空间")
        result = subprocess.run([*sandbox, "/bin/bash"], input=PREPARE + CHECKS, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
