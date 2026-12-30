"""网页应用卸载的防误操作测试。使用临时文件与模拟的窗口，不操作真实浏览器。"""
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call, patch

import browser_window
import operations
import web_uninstall as worker
from tests.test_web_apps import APP_ID, WebFixture


class RequestTest(WebFixture):
    def setUp(self):
        super().setUp()
        for change in (
            patch.object(worker, "USER_APPLICATIONS", self.menu),
            patch.object(worker, "desktop_directory", return_value=self.desktop),
        ):
            change.start()
            self.addCleanup(change.stop)

    def test_only_standard_browser_with_exact_flags_can_be_automated(self):
        app = self.make(profile="Profile 1")
        self.assertTrue(operations.standard_web_launcher(app))
        self.assertTrue(operations.standard_web_launcher(replace(app, exec_line=app.exec_line + " --app-url=https://example.org/")))
        for line in (
            "env CHROME_CONFIG_HOME=/tmp " + app.exec_line,
            app.exec_line.replace("/opt/microsoft/msedge/", "/tmp/"),
            app.exec_line.replace("Profile 1", "Profile 2"),
            app.exec_line.replace(APP_ID, "b" * 32),
            app.exec_line + " --incognito",
            app.exec_line + " --user-data-dir=/tmp",
            app.exec_line + " --app-id=" + APP_ID,
            "/missing/dsh-web-app",
        ):
            with self.subTest(line=line):
                self.assertFalse(operations.standard_web_launcher(replace(app, exec_line=line)))

    def test_worker_rechecks_files_and_rejects_custom_launcher(self):
        entry = self.make("chrome")
        plan = operations.plan_web_removal(entry, self.desktop)
        approval = worker._approval(entry, plan)
        self.assertEqual(worker._read_request(approval), entry)
        self.copy_to_desktop(entry)
        with self.assertRaises(OSError):
            worker._read_request(approval)
        with self.assertRaises(ValueError):
            worker._read_request(approval.replace(entry.desktop_id, "../" + entry.desktop_id))
        custom = self.make(broken=True)
        plan = operations.plan_web_removal(custom, self.desktop)
        with self.assertRaises(OSError):
            worker._read_request(worker._approval(custom, plan))
        with patch.object(subprocess, "run") as run, self.assertRaises(OSError):
            worker.uninstall_web_app(custom, plan)
        run.assert_not_called()

    def test_missing_evidence_never_reports_success(self):
        app = self.make()
        plan = operations.plan_web_removal(app, self.desktop)
        for result in (None, OSError("未收到确认"), OSError("等待超时")):
            with self.subTest(result=result), patch.object(worker, "run_isolated", side_effect=[result]):
                with self.assertRaises(OSError):
                    worker.uninstall_web_app(app, plan)
                self.assertTrue(app.desktop_path.is_file())
        with patch.object(Path, "lstat", side_effect=PermissionError), self.assertRaises(PermissionError):
            worker._absent(app.desktop_path)
        app.desktop_path.unlink()
        app.desktop_path.symlink_to(self.root / "missing")
        self.assertFalse(worker._absent(app.desktop_path))

    def test_browser_success_does_not_remove_replaced_desktop_file(self):
        app = self.make()
        shortcut = self.copy_to_desktop(app)
        plan = operations.plan_web_removal(app, self.desktop)
        def browser(*args, **kwargs):
            app.desktop_path.unlink()
            shortcut.write_text("其他文件")
        with patch.object(worker, "run_isolated", side_effect=browser):
            self.assertIn("同名桌面文件", worker.uninstall_web_app(app, plan))
        self.assertEqual(shortcut.read_text(), "其他文件")
        self.assertFalse(list(self.trash.iterdir()))


class WindowTest(unittest.TestCase):
    def setUp(self):
        # 用不同的标识模拟 AT-SPI 的角色和状态，测试无需启用无障碍服务。
        self.roles = Mock()
        self.states = Mock()
        change = patch.multiple(worker, create=True, Role=self.roles, State=self.states)
        change.start()
        self.addCleanup(change.stop)

    def node(self, role, name="", *, attrs=None, children=(), states=()):
        node = Mock()
        node.get_role.return_value = role
        node.get_name.return_value = name
        node.get_attributes.return_value = attrs or {}
        node.get_child_count.return_value = len(children)
        node.get_child_at_index.side_effect = children.__getitem__
        node.get_state_set.return_value.contains.side_effect = states.__contains__
        return node

    def dialog(self, checkbox_label, *, extra=(), duplicate=False):
        role, state = self.roles, self.states
        check = self.node(role.CHECK_BOX, checkbox_label, states=(state.VISIBLE, state.SHOWING, state.ENABLED, *extra))
        button = self.node(role.PUSH_BUTTON, "卸载", attrs={"class": "MdTextButton"}, states=(state.IS_DEFAULT,))
        nodes = [self.node(role.STATIC, "测试应用"), check, button, self.node(role.PUSH_BUTTON, "取消")]
        if duplicate:
            nodes.append(check)
        dialog = self.node(role.DIALOG, "是否卸载？", attrs={"class": "RootView"}, children=nodes)
        return self.node(role.FRAME, children=[dialog]), button

    def test_confirmation_requires_exact_data_option_and_app(self):
        for browser, label in [("msedge", "删除应用历史记录和数据"), ("chrome", "从 Chrome 中移除此应用的数据"),
                               ("chrome", "Remove this app's data from Chrome"), ("msedge", "Delete app history and data")]:
            with self.subTest(browser=browser, label=label):
                frame, button = self.dialog(label)
                self.assertIs(worker._confirmation(frame, "测试应用", browser), button)
                self.assertIsNone(worker._confirmation(frame, "别的应用", browser))
                for state in (self.states.CHECKED, self.states.INDETERMINATE):
                    frame, _ = self.dialog(label, extra=(state,))
                    with self.assertRaises(OSError):
                        worker._confirmation(frame, "测试应用", browser)
                frame, _ = self.dialog(label, duplicate=True)
                self.assertIsNone(worker._confirmation(frame, "测试应用", browser))
        for wrong in ("保留数据", "Keep all data", "删除应用历史记录和数据", "从 Chrome 中移除此应用的数据？"):
            frame, _ = self.dialog(wrong)
            self.assertIsNone(worker._confirmation(frame, "测试应用", "chrome"))

    def test_profile_and_management_documents_must_match(self):
        version = "chrome://version/"
        tab = Mock()
        tab.bar.get_text.return_value = version
        field = self.node(self.roles.STATIC, "/other/Default", attrs={"id": "profile_path", "tag": "td"})
        page = self.node(self.roles.DOCUMENT_WEB, children=[field])
        page.get_document_attribute_value.return_value = version
        tab.document.return_value = page
        with self.assertRaisesRegex(OSError, "其他用户配置"):
            worker._check_profile(tab, version, Path("/expected/Default"))
        self.assertTrue(worker._check_profile(tab, version, Path("/other/Default")))
        url = "chrome://app-settings/" + APP_ID
        tab.bar.get_text.return_value = url
        self.assertIsNone(worker._management_document(tab, url))
        page.get_document_attribute_value.return_value = "chrome-error://chromewebdata/"
        with self.assertRaises(worker._UnavailablePage):
            worker._management_document(tab, url)
        tab.bar.get_text.return_value = "edge://apps"
        page.get_document_attribute_value.return_value = "edge://apps/"
        with self.assertRaises(worker._UnavailablePage):
            worker._management_document(tab, "edge://apps/details/app/" + APP_ID)

    def test_replacement_tabs_and_extra_tabs_are_rejected(self):
        role = self.roles
        original = self.node(role.PAGE_TAB, attrs={"setsize": "1"})
        bar = self.node(role.ENTRY, attrs={"class": "OmniboxViewViews"})
        doc = self.node(role.DOCUMENT_WEB)
        frame = self.node(role.FRAME, children=[original, doc, bar])
        self.assertIs(worker._Tab(frame, original, bar).document(), doc)
        self.assertIsNone(worker._Tab(frame, Mock(), bar).document())
        self.assertIsNone(worker._Tab(frame, original, Mock()).document())
        original.get_attributes.return_value = {"setsize": "2"}
        self.assertIsNone(worker._Tab(frame, original, bar).document())

    def test_no_untrusted_url_and_stop_typing_on_focus_change(self):
        window = Mock()
        for url in ("https://example.org", "file:///tmp/test", "chrome://settings/",
                    "chrome://app-settings/" + APP_ID + "/other", "edge://apps/details/app/" + "z" * 32):
            with self.assertRaises(ValueError):
                browser_window.BrowserWindow.type_management_url(window, url, lambda: True)
        window._key.assert_not_called()
        with self.assertRaises(OSError):
            browser_window.BrowserWindow.type_management_url(window, "chrome://version/", Mock(side_effect=[True, False]))
        self.assertEqual(window._key.call_args_list, [call(ord("c"))])


if __name__ == "__main__":
    unittest.main()
