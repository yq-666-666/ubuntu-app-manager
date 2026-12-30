"""在无网络、独立 dpkg 的容器里合并两个本地更新和一个 APT 更新。"""
import importlib.util
import shutil
import subprocess
import unittest

from tests.test_apt_sandbox import FIXTURE, SANDBOX, TOOLS

SCRIPT = FIXTURE.split("/usr/bin/python3 -B -", 1)[0] + r"""
mv repo/demo-other-2.0.deb .
for ver in 1.0 2.0; do
    pkg="demo-local-$ver"
    cp -a "demo-other-$ver" "$pkg"
    sed -i 's/demo-other/demo-local/g' "$pkg/DEBIAN/control" "$pkg/usr/share/applications/demo-other.desktop"
    mv "$pkg/usr/share/applications/demo-other.desktop" "$pkg/usr/share/applications/demo-local.desktop"
    mv "$pkg/opt/demo-other" "$pkg/opt/demo-local"
    dpkg-deb --build --root-owner-group "$pkg" >/dev/null
done
dpkg --install demo-local-1.0.deb
(cd repo && apt-ftparchive packages . > Packages)
apt-get update
/usr/bin/python3 -B - <<'END'
import threading
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import deb_install
import updates
import release_sources
import release_updates
from tests.test_release_updates import Server

# 用户和系统包数据库均为 bwrap 中的一次性内容。
deb_install._AUTH = ()
assert not Path("/home").exists()
targets = updates.group_apps(updates.discover_apps())
report = updates.check_updates(targets)
assert len(report.local) == 2 and len(report.items) == 1, report
urls = {}
for t in report.local:
    url = "https://updates.example.org/" + t.package + ".deb"
    release_sources.save_choice(t.package, url)
    urls[url] = Path("/tmp", t.package + "-2.0.deb").read_bytes()
client = Server(urls)
stop = threading.Event()
with patch.object(release_updates, "Client", return_value=client):
    found = updates.check_releases(report, lambda *_: None, stop)
assert len(found.sources) == 2 and len(found.items) == 3 and not found.local, found
assert all(s.state == "update" for s in found.sources)
staging = Path("/tmp/staging")
staging.mkdir(mode=0o700)
records = release_updates.download(found.items, staging, lambda *_: None, stop, client=client)
reject = TestCase().assertRaises
with reject(OSError):
    updates.prepare_updates(found.items)
with reject(OSError):
    updates.prepare_updates(found.items, tuple(reversed(records)))
plan = updates.prepare_updates(found.items, records)
assert [u.target.package for u in plan.dependencies] == ["demo-lib"], plan
assert all(Path("/opt", n).read_text().strip() == "1.0" for n in ("demo-other","demo-local","demo-app"))
release_sources.save_choice("demo-other", "off")
events = []
def progress(*args):
    events.append(args)
with patch.object(deb_install, "_execute") as run:
    assert updates.perform_updates(plan, progress).error
    run.assert_not_called()
    release_sources.save_choice("demo-other", "https://updates.example.org/demo-other.deb")
    records[0].path.chmod(0o600)
    records[0].path.write_bytes(urls["https://updates.example.org/demo-other.deb"])
    assert updates.perform_updates(plan, progress).error
    run.assert_not_called()
for f in records:
    f.path.unlink()
records = release_updates.download(found.items, staging, lambda *_: None, stop, client=client)
plan = updates.prepare_updates(found.items, records)
with patch.object(deb_install, "_execute", wraps=deb_install._execute) as run:
    result = updates.perform_updates(plan, progress)
    assert result.completed == 3 and not result.error, result
    run.assert_called_once()
    cmd = run.call_args.args[0]
    assert "--no-remove" in cmd and "--trivial-only" in cmd
    assert "demo-app=2.0" in cmd and "demo-lib=2.0" in cmd
    assert sum(v.endswith(".deb") for v in cmd) == 2
    assert not any(str(f.path) in cmd for f in records)
for name in ("demo-app", "demo-lib", "demo-other", "demo-local"):
    assert Path("/opt", name).read_text().strip() == "2.0", name
assert not list(Path("/tmp").glob("app-manager-deb-*"))
END
"""


class ReleaseSandboxTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(t) for t in TOOLS) and importlib.util.find_spec("apt"),
                         "需要 Bubblewrap、python3-apt 及 APT 测试工具")
    def test_mixed_batch_with_preflight_and_revalidation(self):
        sandbox = [*SANDBOX, "--setenv", "LC_ALL", "C.UTF-8"]
        probe = subprocess.run([*sandbox, "/bin/true"], capture_output=True, timeout=8)
        if probe.returncode:
            self.skipTest("本机不支持隔离的用户命名空间")
        result = subprocess.run([*sandbox, "/bin/bash"], input=SCRIPT, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
