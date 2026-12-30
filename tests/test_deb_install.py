"""DEB 检查与授权边界。仅构造并读取测试包，不触发系统授权。"""
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import deb_install as deb


class DebFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.folder = self.home / "下载"
        self.folder.mkdir()
        self.package = self.folder / "hello.deb"
        self.package.write_bytes(b"!<arch>\ntest data")

    def test_download_listing_is_shallow_and_does_not_inspect_packages(self):
        a = self.folder / "新 文件.DEB"
        a.write_bytes(b"new")
        os.utime(a, (2_000_000_000, 2_000_000_000))
        for name in (".part.deb", "not-a-deb", "test.deb.part"):
            (self.folder / name).write_bytes(b"x")
        other = self.home / "外部.deb"
        other.touch()
        (self.folder / "文件夹.deb").mkdir()
        (self.folder / "文件夹.deb/nested.deb").touch()
        (self.folder / "link.deb").symlink_to(a)
        os.mkfifo(self.folder / "pipe.deb")
        with patch.object(subprocess, "Popen", side_effect=AssertionError("列表不需要解包")):
            files = deb.list_debs([self.folder, self.folder, self.home / "missing"], [other, self.package])
        self.assertEqual([f.path for f in files[:1]], [a])
        self.assertEqual({f.path for f in files}, {a, self.package, other})
        self.assertEqual(len(files), 3)

    def test_regular_absolute_local_deb_only(self):
        link = self.folder / "link.deb"
        link.symlink_to(self.package)
        pipe = self.folder / "fifo.deb"
        os.mkfifo(pipe)
        bad = self.folder / "fake.deb"
        bad.write_bytes(b"not an archive")
        with patch.object(subprocess, "Popen", side_effect=AssertionError("无效文件不应执行命令")):
            for path in (Path("relative.deb"), link, pipe, bad, self.folder, self.home / "missing.deb"):
                with self.subTest(path=path), self.assertRaises(OSError):
                    deb.preview_deb(path)

    def test_preview_copy_is_private_and_does_not_outlive_operation(self):
        with deb._snapshot(self.package) as (staged, identity, digest):
            self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(staged.stat().st_mode & 0o777, 0o400)
            self.assertEqual(staged.read_bytes(), self.package.read_bytes())
            self.assertEqual(identity[-1], self.package.stat().st_size)
            self.assertEqual(len(digest), 64)
        self.assertFalse(staged.parent.exists())
        self.assertTrue(self.package.exists())

    def test_command_only_passes_staged_path_and_never_allows_removal(self):
        with deb._snapshot(self.package) as (staged, *_):
            argv = deb._command(staged, simulate=False)
            self.assertEqual(argv[:3], ["/usr/bin/pkexec", "--disable-internal-agent", "/usr/bin/apt-get"])
            self.assertEqual(argv[-3:], ["install", "--", str(staged)])
            self.assertIn("--no-remove", argv)
            self.assertNotIn("--allow-unauthenticated", argv)
            self.assertNotIn(str(self.package), argv)
            self.assertEqual(deb._command(staged, simulate=True)[:2], ["/usr/bin/apt-get", "--simulate"])

    def test_malformed_metadata_and_disguised_names(self):
        self.assertNotIn("\u202e", deb.display_text("hello\u202e.gnp"))
        self.assertNotIn("\n", deb.display_text("x\nPackage: another"))
        with patch.object(deb, "_read") as read:
            for text in ("broken", "-y\n1\nall\n0\nname\nDescription\n",
                         "sample\n2/unstable\nall\n3\norg\napp\n",
                         "sample\n2\n--all\n3\norg\napp\n"):
                read.return_value = subprocess.CompletedProcess([], 0, text, "")
                with self.assertRaises(OSError):
                    deb._metadata(self.package)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "需要 dpkg-deb")
    def test_truncated_payload_while_control_metadata_is_still_valid(self):
        root = self.home / "build"
        (root / "DEBIAN").mkdir(parents=True)
        (root / "DEBIAN/control").write_text(
            "Package: demo-test\nVersion: 2.0\nArchitecture: all\nMaintainer: Test <test@example.invalid>\n"
            "Description: Example test\n")
        (root / "data").write_bytes(os.urandom(8192))
        subprocess.run(["/usr/bin/dpkg-deb", "--build", str(root), str(self.package)],
                       check=True, capture_output=True)
        deb._check_payload(self.package)
        self.package.write_bytes(self.package.read_bytes()[:-1024])
        self.assertEqual(deb._metadata(self.package)[0], "demo-test")
        with self.assertRaisesRegex(OSError, "损坏"):
            deb._check_payload(self.package)

    def test_unexpected_apt_selection_is_blocked(self):
        api = Mock()
        api.get_architectures.return_value = ["amd64", "i386"]
        cache = Mock(broken_count=0)
        valid = "Inst test (2 local-deb [amd64])\nConf test (2 local-deb [amd64])"
        self.assertEqual(deb._dependencies(valid, cache, api, "test", "2", "amd64", ""), ())
        for invalid in (valid.replace("local-deb", "remote"), valid.replace("[amd64]", "[i386]"),
                        valid.replace("(2", "(3"), valid.splitlines()[0], valid + "\nRemv another",
                        valid + "\n" + valid, valid.replace("test (", "test [1] (")):
            with self.subTest(output=invalid), self.assertRaises(OSError):
                deb._dependencies(invalid, cache, api, "test", "2", "amd64", "")

    def test_digest_and_dependency_change_stop_before_pkexec(self):
        with deb._snapshot(self.package) as (_, identity, digest):
            plan = deb.DebPlan(self.package, "test", "2", "all", "", 17, None, "QA", "Test",
                               (), identity, digest)
        with patch.object(deb, "_execute") as execute, patch.object(deb, "_inspect") as inspect:
            with self.assertRaisesRegex(OSError, "变化"):
                deb.install_deb(replace(plan, digest="wrong"), Mock())
            inspect.assert_not_called()
            inspect.return_value = replace(plan, installed="1")
            with self.assertRaisesRegex(OSError, "改变"):
                deb.install_deb(plan, Mock())
            execute.assert_not_called()
