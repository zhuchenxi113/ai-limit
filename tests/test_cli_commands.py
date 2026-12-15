import contextlib
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import usage


class CliCommandsTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.state = pathlib.Path(self.sandbox.name) / "preferences.json"

    def run_cli(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(sys, "argv", ["usage.py", *arguments]),
              patch.object(usage, "LANG", "en"),
              patch.dict(usage._ACCOUNT_PREF),
              patch.dict(os.environ, {"AI_LIMIT_STATE_PATH": str(self.state)}),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            status = usage.main()
        return status, out.getvalue(), err.getvalue()

    def test_accounts_lists_selection_values(self):
        with patch.object(usage, "scan_accounts", return_value=[
            {"value": "Firefox", "label": "Firefox · a***@example.com"},
        ]) as scan:
            status, output, _ = self.run_cli("accounts", "codex")
        scan.assert_called_once_with("codex")
        self.assertEqual((status, output), (0, "Firefox\tFirefox · a***@example.com\n"))

    def test_selected_claude_shows_web_quota_without_local_records(self):
        def fetch():
            self.assertEqual(usage._ACCOUNT_PREF["claude"], "test-org")
            return {"five_hour": {"utilization": 12}}

        with (patch.object(usage, "collect_claude", return_value={}),
              patch.object(usage, "live_claude_usage", side_effect=fetch),
              patch.object(usage, "render_codex")):
            status, output, _ = self.run_cli("--claude-account", "test-org")
        self.assertIsNone(status)
        self.assertIn("88%", output)

    def test_selected_codex_does_not_fall_back_to_a_different_account(self):
        with (patch.object(usage, "collect_claude", return_value={}),
              patch.object(usage, "live_claude_usage", return_value={}),
              patch.object(usage, "live_codex_web_usage", side_effect=usage.CodexWebError("offline")),
              patch.object(usage, "_load_window_cache") as cache,
              patch.object(usage, "latest_codex_rate_limits") as snapshot):
            status, output, _ = self.run_cli("--codex-account", "Firefox")
        self.assertEqual(status, 1)
        self.assertIn("offline", output)
        cache.assert_not_called()
        snapshot.assert_not_called()

    def test_models_subprocess_filters_and_rejects_stale_data(self):
        feed_path = self.state.with_name("models.json")
        now = datetime.datetime.now(datetime.timezone.utc)
        feed = {
            "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "models": [
                {"id": "gpt-active", "vendor": "openai", "verified": "official",
                 "input": 1.25, "output": 2, "cache_read": 0},
                {"id": "gpt-unverified", "vendor": "openai", "verified": "unverified"},
                {"id": "gpt-old", "vendor": "openai", "verified": "official", "shutdown": "2020-01-01"},
            ],
        }
        env = {**os.environ, "AI_LIMIT_LANG": "en", "AI_LIMIT_MODELS_FEED_OVERRIDE": feed_path.as_uri()}
        cli = pathlib.Path(usage.__file__).resolve()
        command = [sys.executable, "-B", str(cli), "models", "--vendor", "openai", "gpt"]
        feed_path.write_text(json.dumps(feed), encoding="utf-8")
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
        self.assertIn("gpt-active\t1.25\t2\t0\tofficial", result.stdout)
        self.assertNotIn("gpt-unverified", result.stdout)
        self.assertNotIn("gpt-old", result.stdout)
        feed["updated_at"] = (now - datetime.timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        feed_path.write_text(json.dumps(feed), encoding="utf-8")
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Latest model prices unavailable.", result.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "writes macOS preferences")
    def test_mail_configure_and_test_use_shared_settings_and_keychain(self):
        self.state.write_text(json.dumps({"panel_services": ["codex"], "lang": "ja"}), encoding="utf-8")
        with (patch.object(usage, "_cli_check_mail_writer"),
              patch.object(sys.stdin, "isatty", return_value=True),
              patch("getpass.getpass", return_value="secret"),
              patch.object(usage, "mail_get_auth_code_ex", return_value=(None, None)),
              patch.object(usage, "mail_set_auth_code") as store):
            status, _, error = self.run_cli(
                "mail", "configure", "--from", "test@gmail.com", "--set-auth-code",
                "--codex-early-refresh", "on", "--codex-status", "on",
                "--codex-components", "codex_app", "codex_cli")
        self.assertEqual((status, error), (0, ""))
        store.assert_called_once_with("test@gmail.com", "secret")
        saved = self.state.read_text(encoding="utf-8")
        self.assertNotIn("secret", saved)
        self.assertEqual(json.loads(saved)["panel_services"], ["codex"])
        self.assertTrue(json.loads(saved)["mail_notify_codex_early_refresh"])
        self.assertEqual(json.loads(saved)["mail_notify_codex_components"], ["App", "CLI"])
        status, output, _ = self.run_cli("mail", "show")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)["mail_notify_codex_components"],
                         ["codex_app", "codex_cli"])
        with (patch.object(usage, "mail_get_auth_code_ex", return_value=("secret", None)),
              patch.object(usage, "send_test_mail") as send):
            status, output, _ = self.run_cli("mail", "test")
        self.assertEqual((status, output), (0, "Test email sent.\n"))
        send.assert_called_once_with(usage.MAIL_PROVIDER_PRESETS["gmail.com"],
                                     "test@gmail.com", "secret", "test@gmail.com", lang="ja")

    @unittest.skipUnless(sys.platform == "darwin", "writes macOS preferences")
    def test_mail_detects_intervening_preferences_write_and_restores_password(self):
        self.state.write_text(json.dumps({"mail_from": "test@gmail.com"}), encoding="utf-8")
        intervening = {"mail_from": "test@gmail.com", "panel_services": ["codex"]}

        def save_password(address, password):
            if password == "new":
                self.state.write_text(json.dumps(intervening), encoding="utf-8")

        with (patch.object(usage, "_cli_check_mail_writer"),
              patch.object(sys.stdin, "isatty", return_value=True),
              patch("getpass.getpass", return_value="new"),
              patch.object(usage, "mail_get_auth_code_ex", return_value=("old", None)),
              patch.object(usage, "mail_set_auth_code", side_effect=save_password) as store):
            status, _, error = self.run_cli("mail", "configure", "--set-auth-code")
        self.assertEqual(status, 1)
        self.assertIn("Mail settings changed.", error)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), intervening)
        self.assertEqual([call.args[1] for call in store.call_args_list], ["new", "old"])

    @unittest.skipUnless(sys.platform == "win32", "Windows tray preferences")
    def test_windows_mail_config_uses_tray_keys_and_lock(self):
        from menubar.windows import single_instance_win as instance
        with patch.object(instance, "acquire_single_instance", return_value=None):
            status, _, _ = self.run_cli("mail", "configure", "--codex-status", "off")
            self.assertEqual(status, 1)
            self.assertFalse(self.state.exists())
        with (patch.object(instance, "acquire_single_instance", return_value=42),
              patch.object(instance, "release_single_instance") as release):
            status, _, error = self.run_cli("mail", "configure", "--codex-components", "codex_app")
            self.assertEqual((status, error), (0, ""))
            release.assert_called_once_with(42)
        self.assertEqual(json.loads(self.state.read_text())["mail_notify_codex_components"], ["codex_app"])

    def test_pgrep_error_is_not_treated_as_app_closed(self):
        result = subprocess.CompletedProcess([], 3, stdout=b"", stderr=b"process list unavailable")
        with (patch.object(usage.os, "getuid", return_value=1000, create=True),
              patch.object(usage.subprocess, "run", return_value=result)):
            with self.assertRaises(usage._CliMailError):
                usage._cli_check_mail_writer()

    def test_mail_writer_checks_the_packaged_macos_executable(self):
        denied = subprocess.CompletedProcess([], 0, stdout=b"42\n", stderr=b"")
        with (patch.object(usage.os, "getuid", return_value=1000, create=True),
              patch.object(usage.subprocess, "run", return_value=denied) as pgrep):
            with self.assertRaises(usage._CliMailError):
                usage._cli_check_mail_writer()
        mode, pattern = pgrep.call_args.args[0][-2:]
        self.assertEqual(mode, "-f")
        self.assertEqual(pattern, r"/Contents/MacOS/[a]i-limit([[:space:]]|$)")
