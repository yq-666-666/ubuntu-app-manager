"""隔离运行、并发占用和失败保护。测试不启动真实浏览器或访问个人配置。"""
import os
import signal
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import background_browser as background
import browser_window
import operations
import web_uninstall
from tests.test_web_apps import WebFixture

check_keyring = background._check_keyring


class BackgroundBrowserTests(WebFixture):
    def setUp(self):
        super().setUp()
        self.entry = self.make("chrome")
        self.app = self.entry.web_app
        self.profile = self.root / "google-chrome" / self.app.profile
        self.profile.mkdir(parents=True)
        self.lock = self.profile.parent / "SingletonLock"
        (self.profile / "Preferences").write_text("{}")
        (self.profile / "Sessions").mkdir()
        (self.profile / "Session Storage").mkdir()
        self.script = Path(web_uninstall.__file__)
        for change in (
            patch.object(background, "xvfb_directory", return_value=Path("/usr/bin")),
            patch.object(background, "supports_window_control", return_value=True),
            patch.object(background, "system_browser", return_value=True),
            patch.object(background, "web_browser_command", return_value=["/usr/bin/google-chrome"]),
            patch.object(background, "_check_keyring"),
        ):
            change.start()
            self.addCleanup(change.stop)

    def test_running_dead_unknown_and_foreign_locks_are_never_deleted(self):
        self.assertFalse(background.browser_in_use(self.app))
        self.lock.symlink_to(f"{os.uname().nodename}-{os.getpid()}")
        self.assertTrue(background.browser_in_use(self.app))
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(background.browser_in_use(self.app))
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertTrue(background.browser_in_use(self.app))
        self.assertTrue(self.lock.is_symlink())
        for target in ("other-host-54321", "malformed", os.uname().nodename + "-1"):
            self.lock.unlink()
            self.lock.symlink_to(target)
            with self.assertRaises(OSError):
                background.browser_in_use(self.app)
            self.assertEqual(os.readlink(self.lock), target)

    def test_lock_and_missing_runtime_never_open_normal_window(self):
        with patch.object(subprocess, "Popen") as start:
            with patch.object(background, "supports_window_control", return_value=False), self.assertRaises(OSError):
                background.run_isolated(self.app, self.script, "approval")
            self.lock.symlink_to(f"{os.uname().nodename}-{os.getpid()}")
            with self.assertRaises(background.BrowserInUse):
                background.run_isolated(self.app, self.script, "approval")
            with self.assertRaises(background.BrowserInUse), background.background_browser(self.app, self.profile, "test"):
                self.fail("不能使用现有浏览器")
            start.assert_not_called()

    def test_no_session_inheritance_or_debugging_flags(self):
        with patch.dict(os.environ, DISPLAY=":3", WAYLAND_DISPLAY="wayland-1", XAUTHORITY="/tmp/test",
                        DESKTOP_STARTUP_ID="test", XDG_ACTIVATION_TOKEN="test", XDG_SESSION_TYPE="wayland"):
            cmd, env = background._isolated_command(self.app, self.script)
        for k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN"):
            self.assertNotIn(k, env)
        self.assertEqual(env["XDG_SESSION_TYPE"], "x11")
        self.assertEqual(cmd[0], "/usr/bin/bwrap")
        self.assertIn("--unshare-net", cmd)
        self.assertIn("/usr/bin/xvfb-run", cmd)
        for path in ("/tmp/.X11-unix", str(self.profile / "Sessions"), str(self.profile / "Session Storage")):
            self.assertEqual(cmd[cmd.index(path) - 1], "--tmpfs")
        self.assertNotIn("remote-debugging", " ".join(cmd))
        self.assertNotIn("--no-sandbox", cmd)
        with self.assertRaises(OSError):
            background.check_isolation(self.profile, os.stat("/proc/self/ns/net").st_ino)

    def test_profile_recreated_or_session_link_stops_before_launch(self):
        approval = operations.plan_web_removal(self.entry, self.desktop)
        self.profile.rename(self.root / "original")
        self.profile.mkdir()
        (self.profile / "Preferences").write_text("{}")
        (self.profile / "Sessions").symlink_to(self.root / "original" / "Sessions")
        with patch.object(background, "run_isolated") as run:
            with self.assertRaises(OSError):
                web_uninstall.uninstall_web_app(self.entry, approval)
            run.assert_not_called()
        with self.assertRaises(OSError):
            background._isolated_command(self.app, self.script)

    def test_success_requires_final_marker_and_exit_code(self):
        for code, output, error in (
            (0, "warning\nremoved\n", None), (0, "removed\nother\n", OSError),
            (2, "removed\n", OSError), (1, "warning\nerror:页面不匹配\n", OSError),
            (3, "browser-busy\n", background.BrowserInUse), (3, "display unavailable", OSError),
        ):
            with self.subTest(code=code, output=output), patch.object(subprocess, "Popen") as start:
                child = start.return_value
                child.returncode = code
                child.communicate.return_value = (output, "")
                if error:
                    with self.assertRaises(error) as caught:
                        background.run_isolated(self.app, self.script, "approval")
                    self.assertIs(type(caught.exception), error)
                    if "页面不匹配" in output:
                        self.assertEqual(str(caught.exception), "页面不匹配")
                else:
                    background.run_isolated(self.app, self.script, "approval")
                self.assertTrue(start.call_args.kwargs["start_new_session"])
                self.assertNotIn("approval", start.call_args.args[0])

    def test_timeout_only_stops_private_process_group(self):
        with patch.object(subprocess, "Popen") as start, patch.object(os, "killpg") as stop:
            child = start.return_value
            child.pid = 90909
            child.communicate.side_effect = subprocess.TimeoutExpired([], 55)
            with self.assertRaisesRegex(OSError, "超时"):
                background.run_isolated(self.app, self.script, "approval")
            stop.assert_called_once_with(child.pid, signal.SIGTERM)
            child.wait.assert_called_once()
            self.assertTrue(self.entry.desktop_path.exists())

    def test_startup_race_rechecks_owner_before_sending_a_url(self):
        with patch.object(subprocess, "Popen") as start, \
                patch.object(background, "browser_in_use", side_effect=[False, True]):
            start.return_value.poll.return_value = 0
            with self.assertRaises(background.BrowserInUse), background.background_browser(
                    self.app, self.profile, "/usr/bin/google-chrome"):
                self.fail("不能发送启动地址")
            argv = start.call_args.args[0]
            self.assertIn("--no-startup-window", argv)
            self.assertFalse(any("://" in arg for arg in argv))
            self.assertNotIn("--no-sandbox", argv)
            start.return_value.terminate.assert_not_called()

    def test_x11_window_owned_by_another_pid_is_never_selected(self):
        window = Mock(pid=2222)
        window._focused.return_value = 74
        output = '_NET_WM_PID = 3333\n_NET_WM_NAME = "Manager-abc"'
        with patch.object(subprocess, "run", return_value=Mock(stdout=output)), \
                patch.object(browser_window, "verified_browser", return_value=True):
            self.assertFalse(browser_window.BrowserWindow.identify(window, "Manager-abc", self.profile, "chrome"))
        self.assertEqual(window.pid, 2222)

    def test_locked_keyring_stops_without_prompting_or_reading_secrets(self):
        from gi.repository import Gio
        bus = Mock()
        bus.call_sync.side_effect = [Mock(unpack=lambda: ("/collection/test",)), Mock(unpack=lambda: (True,))]
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="ubuntu:GNOME"), \
                patch.object(Gio, "bus_get_sync", return_value=bus), self.assertRaisesRegex(OSError, "密钥环尚未解锁"):
            check_keyring()
        self.assertEqual([c.args[3] for c in bus.call_sync.call_args_list], ["ReadAlias", "Get"])
        self.assertTrue(all(c.args[6] == Gio.DBusCallFlags.NO_AUTO_START for c in bus.call_sync.call_args_list))
