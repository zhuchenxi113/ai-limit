"""Windows 邮件通知调度（menubar/windows/mail_notify.py）的单元测试。

只测调度逻辑：跳变检测、两轮确认、待发队列重试、服务选择。发信本身
（usage.maybe_send_*）在 test_mail_notify.py / test_early_refresh_notify.py 覆盖，这里 mock 掉。
"""
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "menubar" / "windows"))

import mail_notify  # noqa: E402
import usage  # noqa: E402


def _components(claude_code="operational"):
    # 官方组件 ID 取自 usage.STATUS_CHANNELS，避免测试里硬编码一份会过期的 ID。
    cid = {key: cid for key, cid, _n in usage.status_channels("claude")}["claude_code"]
    return [{"id": cid, "name": "Claude Code", "status": claude_code}]


def _make(state_overrides=None):
    state = {
        "mail_from": "me@163.com", "mail_to": "", "mail_auth_code_saved": True,
        "mail_notify_claude": False, "mail_notify_codex": False,
        "mail_notify_claude_early_refresh": False, "mail_notify_codex_early_refresh": False,
        "mail_notify_claude_components": ["claude_code"],
        "mail_notify_codex_components": ["codex_app"],
        "mail_pending_early_refresh": [],
    }
    state.update(state_overrides or {})
    saves = []
    diag = pathlib.Path(tempfile.mkdtemp()) / "diag.jsonl"
    notifier = mail_notify.MailNotifier(state, lambda: saves.append(1), lambda: "zh-Hans",
                                        diagnostics_path=diag)
    return notifier, state, saves, diag


class ServicesNeedingDataTests(unittest.TestCase):
    def test_nothing_enabled_needs_nothing(self):
        notifier, *_ = _make()
        self.assertEqual(notifier.services_needing_status() | notifier.services_needing_quota(), set())

    def test_status_alert_needs_components(self):
        notifier, state, *_ = _make({"mail_notify_claude": True})
        self.assertEqual(notifier.services_needing_status(), {"claude"})
        self.assertEqual(notifier.services_needing_quota(), set())
        state["mail_notify_claude_components"] = []
        self.assertEqual(notifier.services_needing_status(), set())

    def test_early_refresh_alone_needs_that_service(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True})
        self.assertEqual(notifier.services_needing_quota(), set())
        state["firefox_paid_profiles"] = {"codex": "profile-a"}
        self.assertEqual(notifier.services_needing_quota(), {"codex"})
        self.assertEqual(notifier.services_needing_status(), set())


class StatusAlertTests(unittest.TestCase):
    def _run(self, notifier, service, raw):
        sent = []

        def fake_send(state, label, prev, new, component, auth_code=None, lang="zh-Hans"):
            sent.append((label, prev, new, component, auth_code))
        with mock.patch.object(usage, "maybe_send_status_change_mail", fake_send):
            notifier.check_status(service, raw)
            for t in threading.enumerate():
                if t is not threading.current_thread() and t.daemon and t.is_alive():
                    t.join(timeout=2)
        return sent

    def test_transition_sends_with_mac_compatible_label(self):
        notifier, *_ = _make({"mail_notify_claude": True})
        notifier.auth_code = "code"
        # 是否真的发信由 usage.maybe_send_status_change_mail 按 prev/new 判断（另有测试覆盖）；
        # 这里只验证调度层把正确的上一状态/新状态/标签交给它。
        first = self._run(notifier, "claude", _components("operational"))
        self.assertEqual(first, [("Claude Code", None, "operational", "Claude Code", "code")])
        sent = self._run(notifier, "claude", _components("major_outage"))
        # 标签必须与 macOS 一致（事件 ID 由它拼成，多设备靠它去重）。
        self.assertEqual(sent, [("Claude Code", "operational", "major_outage", "Claude Code", "code")])

    def test_unknown_or_missing_status_does_not_move_baseline(self):
        notifier, *_ = _make({"mail_notify_claude": True})
        notifier.auth_code = "code"
        self._run(notifier, "claude", _components("operational"))
        self.assertEqual(self._run(notifier, "claude", "unknown"), [])
        self.assertEqual(self._run(notifier, "claude", None), [])
        # 失败一次不能被当成状态跳变：基准仍是 operational。
        sent = self._run(notifier, "claude", _components("major_outage"))
        self.assertEqual(sent[0][1], "operational")

    def test_baseline_tracks_even_when_switch_off(self):
        notifier, state, *_ = _make()
        notifier.auth_code = "code"
        self._run(notifier, "claude", _components("operational"))
        state["mail_notify_claude"] = True   # 中途打开开关
        sent = self._run(notifier, "claude", _components("partial_outage"))
        self.assertEqual(len(sent), 1)

    def test_no_auth_code_does_not_send(self):
        notifier, *_ = _make({"mail_notify_claude": True})
        self._run(notifier, "claude", _components("operational"))
        self.assertEqual(self._run(notifier, "claude", _components("major_outage")), [])


class EarlyRefreshTests(unittest.TestCase):
    def _data(self, left, reset=2_000_000_000):
        return {"7d_left": left, "7d_reset": reset, "profile": "profile-a", "plan": "plus"}

    def test_needs_two_consecutive_hits(self):
        notifier, state, saves, _ = _make({"mail_notify_codex_early_refresh": True})
        notifier.check_early_refresh("codex", self._data(40))
        notifier.check_early_refresh("codex", self._data(100, 2_000_600_000))
        self.assertEqual(state["mail_pending_early_refresh"], [])   # 第一轮只记候选
        notifier.check_early_refresh("codex", self._data(100, 2_000_600_000))
        pending = state["mail_pending_early_refresh"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["service"], "codex")
        self.assertTrue(saves)

    def test_single_jitter_is_discarded(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True})
        notifier.check_early_refresh("codex", self._data(40))
        notifier.check_early_refresh("codex", self._data(100, 2_000_600_000))
        notifier.check_early_refresh("codex", self._data(40))   # 打回原形：噪音
        notifier.check_early_refresh("codex", self._data(40))
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_switch_off_never_queues(self):
        notifier, state, *_ = _make()
        for left, reset in ((40, 2_000_000_000), (100, 2_000_600_000), (100, 2_000_600_000)):
            notifier.check_early_refresh("codex", self._data(left, reset))
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_error_data_is_ignored(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True})
        notifier.check_early_refresh("codex", {"error": "x"})
        notifier.check_early_refresh("codex", None)
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_profile_change_cannot_complete_previous_candidate(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True})
        notifier.check_early_refresh("codex", self._data(40))
        notifier.check_early_refresh("codex", self._data(100, 2_000_600_000))
        notifier.check_early_refresh("codex", dict(self._data(100, 2_000_600_000), profile="profile-b"))
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_free_and_unknown_plans_never_queue(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True})
        for plan in ("free", "?"):
            for pct in (40, 100, 100):
                notifier.check_early_refresh("codex", dict(self._data(pct), plan=plan))
        self.assertEqual(state["mail_pending_early_refresh"], [])


class PendingDeliveryTests(unittest.TestCase):
    def _event(self, **extra):
        event = {"service": "claude", "event_id": "claude:early_refresh:1", "profile": "profile-a",
                 "prev_reset": 1, "prev_pct": 40, "new_reset": 2, "new_pct": 100}
        event.update(extra)
        return event

    def _deliver(self, notifier, outcomes):
        calls = []

        def fake(state, label, *args, **kwargs):
            calls.append(label)
            return outcomes.pop(0)
        with mock.patch.object(usage, "maybe_send_early_refresh_mail", fake):
            notifier._retry_pending()
        return calls

    def _verify_profile(self, notifier, service):
        notifier.check_early_refresh(service, {"profile": "profile-a", "plan": "pro"})

    def test_sent_removes_event_and_uses_mac_label(self):
        notifier, state, *_ = _make({"mail_notify_codex_early_refresh": True,
                                     "mail_pending_early_refresh": [self._event(service="codex")]})
        notifier.auth_code = "code"
        self._verify_profile(notifier, "codex")
        calls = self._deliver(notifier, [{"outcome": "sent", "event_id": "e"}])
        self.assertEqual(calls, ["CodeX"])
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_failure_retries_then_gives_up_after_three_attempts(self):
        notifier, state, _s, diag = _make({"mail_notify_claude_early_refresh": True,
                                           "mail_pending_early_refresh": [self._event()]})
        notifier.auth_code = "code"
        self._verify_profile(notifier, "claude")
        failed = {"outcome": "failed", "event_id": "e", "error_type": "TimeoutError"}
        self._deliver(notifier, [dict(failed)])
        self.assertEqual(state["mail_pending_early_refresh"][0]["attempts"], 1)
        self._deliver(notifier, [dict(failed)])
        self.assertEqual(state["mail_pending_early_refresh"][0]["attempts"], 2)
        self._deliver(notifier, [dict(failed)])
        self.assertEqual(state["mail_pending_early_refresh"], [])
        self.assertIn("retry_exhausted", diag.read_text(encoding="utf-8"))

    def test_disabled_switch_drops_event_without_sending(self):
        notifier, state, *_ = _make({"mail_pending_early_refresh": [self._event()]})
        calls = self._deliver(notifier, [])
        self.assertEqual(calls, [])
        self.assertEqual(state["mail_pending_early_refresh"], [])

    def test_diagnostics_never_contain_address_or_code(self):
        notifier, state, _s, diag = _make({"mail_notify_claude_early_refresh": True,
                                           "mail_pending_early_refresh": [self._event()]})
        notifier.auth_code = "SECRET-CODE"
        self._verify_profile(notifier, "claude")
        self._deliver(notifier, [{"outcome": "failed", "event_id": "e", "error_type": "OSError"}])
        text = diag.read_text(encoding="utf-8")
        self.assertNotIn("SECRET-CODE", text)
        self.assertNotIn("me@163.com", text)

    def test_kick_does_nothing_without_pending(self):
        notifier, *_ = _make()
        with mock.patch.object(threading, "Thread") as thread:
            notifier.kick_pending_delivery()
        thread.assert_not_called()

    def test_kick_skips_when_delivery_already_running(self):
        notifier, *_ = _make({"mail_pending_early_refresh": [self._event()]})
        notifier._send_lock.acquire()
        try:
            with mock.patch.object(threading, "Thread") as thread:
                notifier.kick_pending_delivery()
            thread.assert_not_called()
        finally:
            notifier._send_lock.release()


class StartupAuthCodeTests(unittest.TestCase):
    def test_loads_once_when_saved(self):
        notifier, _state, _s, diag = _make()
        with mock.patch.object(usage, "mail_get_auth_code_ex", return_value=("code", None)) as get:
            notifier.load_auth_code_on_startup()
        get.assert_called_once_with("me@163.com")
        self.assertEqual(notifier.auth_code, "code")
        self.assertIn("startup_auth_code_loaded", diag.read_text(encoding="utf-8"))

    def test_does_not_touch_credential_store_when_nothing_saved(self):
        notifier, state, *_ = _make({"mail_auth_code_saved": False})
        with mock.patch.object(usage, "mail_get_auth_code_ex") as get:
            notifier.load_auth_code_on_startup()
        get.assert_not_called()
        self.assertIsNone(notifier.auth_code)


if __name__ == "__main__":
    unittest.main()
