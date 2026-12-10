"""App 启动时一次性加载邮件授权码的回归测试（macOS 专属）。

背景：2026-08-30 真实发生过 App 连续运行两天未重启，`self._mail_auth_code`
一直是 __init__ 里的初始值 None，CodeX 7 天额度提前刷新触发了通知逻辑，却
因为拿不到授权码、重试耗尽也没能发出提醒（诊断日志记为
missing_session_auth_code -> retry_exhausted）。修复是在 __init__ 里额外调用
一次 _load_session_auth_code_on_startup，只在进程启动这一刻读一次 Keychain，
之后仍然维持"轮询期间绝不自行读 Keychain"的既有原则不变。

这里跟 test_macos_early_refresh_confirm.py 用同一手法绕过 __init__（真实
__init__ 会走 rumps.App 的 NSApplication 生命周期），只单独调
_load_session_auth_code_on_startup 验证其行为。
"""
import importlib.util
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
MENUBAR_DIR = ROOT / "menubar"
sys.path[:0] = [str(MENUBAR_DIR), str(ROOT)]

app = None
_load_error = None
if sys.platform == "darwin":
    try:
        import AppKit
        import objc

        spec = importlib.util.spec_from_file_location(
            "ai_limit_app_startup_auth_code_test", MENUBAR_DIR / "ai-limit-app.py"
        )
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
    except Exception as e:  # pragma: no cover - only exercised on macOS
        _load_error = e


@unittest.skipUnless(sys.platform == "darwin", "macOS-only: requires AppKit")
class StartupAuthCodeLoadTests(unittest.TestCase):
    def setUp(self):
        if _load_error is not None:
            self.fail(f"failed to import menubar/ai-limit-app.py on macOS: {_load_error!r}")
        self.instance = app.AiLimitApp.__new__(app.AiLimitApp)
        self.instance._mail_auth_code = None

    def test_loads_code_when_account_saved(self):
        self.instance._state = {
            "mail_from": "user@gmail.com",
            "mail_auth_code_saved": True,
        }
        with mock.patch.object(app, "mail_get_auth_code_ex", return_value=("secret", None)) as get, \
             mock.patch.object(app, "_append_mail_diagnostic") as diag:
            self.instance._load_session_auth_code_on_startup()
        get.assert_called_once_with("user@gmail.com")
        self.assertEqual(self.instance._mail_auth_code, "secret")
        diag.assert_called_once_with("startup", "mail_auth_code_load", "startup_auth_code_loaded", None)

    def test_saving_enabled_notifications_reuses_the_saved_code(self):
        sender = "user@gmail.com"
        self.instance._state = {"mail_from": sender, "mail_auth_code_saved": True}
        self.instance._lang = lambda: "en"
        self.instance._update_status_checks = mock.Mock()
        settings = {
            "claude": {"enabled": False, "early_refresh": False, "components": []},
            "codex": {"enabled": False, "early_refresh": True, "components": []},
        }
        with (mock.patch.object(app, "_show_mail_settings_dialog",
                                return_value=(sender, "", "", settings)),
              mock.patch.object(app, "mail_get_auth_code", return_value="existing-code"),
              mock.patch.object(app, "_save_state") as save):
            self.instance._open_mail_settings()
        save.assert_called_once_with(self.instance._state)
        self.assertTrue(self.instance._state["mail_auth_code_saved"])
        self.assertEqual(self.instance._mail_auth_code, "existing-code")

    def test_skips_read_when_not_saved(self):
        self.instance._state = {
            "mail_from": "user@gmail.com",
            "mail_auth_code_saved": False,
        }
        with mock.patch.object(app, "mail_get_auth_code_ex") as get, \
             mock.patch.object(app, "_append_mail_diagnostic") as diag:
            self.instance._load_session_auth_code_on_startup()
        get.assert_not_called()
        diag.assert_not_called()
        self.assertIsNone(self.instance._mail_auth_code)

    def test_skips_read_when_no_account(self):
        self.instance._state = {
            "mail_from": "",
            "mail_auth_code_saved": True,
        }
        with mock.patch.object(app, "mail_get_auth_code_ex") as get, \
             mock.patch.object(app, "_append_mail_diagnostic") as diag:
            self.instance._load_session_auth_code_on_startup()
        get.assert_not_called()
        diag.assert_not_called()
        self.assertIsNone(self.instance._mail_auth_code)

    def test_stays_none_when_keychain_read_returns_nothing(self):
        # 例如授权码在 Keychain 里被外部删除，但 state 里的标记还没同步。
        self.instance._state = {
            "mail_from": "user@gmail.com",
            "mail_auth_code_saved": True,
        }
        with mock.patch.object(app, "mail_get_auth_code_ex", return_value=(None, "KeyringLocked")), \
             mock.patch.object(app, "_append_mail_diagnostic") as diag:
            self.instance._load_session_auth_code_on_startup()
        self.assertIsNone(self.instance._mail_auth_code)
        diag.assert_called_once_with("startup", "mail_auth_code_load", "startup_auth_code_empty", "KeyringLocked")


if __name__ == "__main__":
    unittest.main()
