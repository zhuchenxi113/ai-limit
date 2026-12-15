"""邮件通知调度（对齐 macOS 版 ai-limit-app.py 的邮件部分）。

两类通知：服务状态异常/恢复；7 天额度"提前刷新"。发信、去重、文案都在共享的
usage.py 里（maybe_send_status_change_mail / maybe_send_early_refresh_mail），
这里只负责"什么时候调用"：跳变检测、两轮确认、待发队列重试、诊断日志。

不依赖 Qt，便于单测。所有网络 I/O 都在 daemon 线程，绝不在 UI 线程执行。
"""
import datetime
import json
import os
import pathlib
import threading

import usage

# 邮件里的服务名与 macOS 完全一致（"CodeX" 而非 "Codex"）：事件 ID 由它拼成，
# 多台设备靠 IMAP 已发送目录里的事件 ID 互相去重，标签不同就去重失效。
SERVICE_MAIL_LABELS = {"claude": "Claude Code", "codex": "CodeX"}

_SERVICES = ("claude", "codex")
_DIAGNOSTICS_RETENTION_SEC = 7 * 24 * 60 * 60
EARLY_REFRESH_MAX_ATTEMPTS = 3
_PAID_PLANS = {
    "claude": {"pro", "max", "team", "enterprise"},
    "codex": {"go", "plus", "pro", "prolite", "promax", "team", "business", "enterprise",
              "self_serve_business_prolite", "self_serve_business_usage_based"},
}
_FREE_PLANS = {"free", "free_workspace", "guest"}


def _diagnostics_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("AI_LIMIT_MAIL_DIAGNOSTICS_PATH")
                        or (pathlib.Path.home() / ".ai-limit-mail-diagnostics.jsonl"))


_diagnostics_lock = threading.Lock()


def append_diagnostic(service, event_id, outcome, error_type=None, path=None):
    """记录邮件结果以便事后排查；不写邮箱地址、授权码或原始异常文本。"""
    with _diagnostics_lock:
        try:
            target = pathlib.Path(path) if path else _diagnostics_path()
            now = datetime.datetime.now(usage.TZ_LOCAL)
            entry = {
                "ts": now.isoformat(timespec="seconds"),
                "epoch": now.timestamp(),
                "service": service,
                "event_id": event_id,
                "outcome": outcome,
            }
            if error_type:
                entry["error_type"] = error_type
            cutoff = entry["epoch"] - _DIAGNOSTICS_RETENTION_SEC
            kept = []
            try:
                for line in target.read_text(encoding="utf-8").splitlines():
                    old = json.loads(line)
                    if isinstance(old, dict) and float(old.get("epoch", 0)) >= cutoff:
                        kept.append(old)
            except (FileNotFoundError, ValueError, TypeError, json.JSONDecodeError):
                pass
            kept.append(entry)
            target.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in kept) + "\n",
                              encoding="utf-8")
        except Exception:
            pass


class MailNotifier:
    def __init__(self, state: dict, save_state, get_lang, diagnostics_path=None):
        """state: 与托盘共用的偏好字典（原地读写）；save_state: 无参可调用，落盘；
        get_lang: 返回当前界面语言，只影响邮件文案。"""
        self._state = state
        self._save = save_state
        self._get_lang = get_lang
        self._diag_path = diagnostics_path
        # 授权码只在两个时机读凭据管理器：进程启动、用户保存/测试设置。
        # 后台轮询绝不自行读取。
        self.auth_code = None
        self._last_status = {s: None for s in _SERVICES}
        self._baseline = {s: None for s in _SERVICES}
        self._candidate = {s: None for s in _SERVICES}
        self._verified_paid_profiles = {}
        self._pending_lock = threading.Lock()
        # 所有投递（状态邮件 + 提前刷新）串行：并发的两个线程会都查到"IMAP 里还没有"
        # 而各发一封，2026-09-02 在 macOS 上真实造成同一事件重复 6 封（lessons）。
        self._send_lock = threading.Lock()

    def _diag(self, service, event_id, outcome, error_type=None):
        append_diagnostic(service, event_id, outcome, error_type, path=self._diag_path)

    # ── 授权码 ──────────────────────────────────────────────────────────────

    def load_auth_code_on_startup(self):
        from_addr = (self._state.get("mail_from") or "").strip()
        if from_addr and self._state.get("mail_auth_code_saved", False):
            self.auth_code, err_type = usage.mail_get_auth_code_ex(from_addr)
            outcome = "startup_auth_code_loaded" if self.auth_code else "startup_auth_code_empty"
            self._diag("startup", "mail_auth_code_load", outcome, err_type)

    # ── 需要哪些服务的数据 ────────────────────────────────────────────────────

    def services_needing_status(self) -> set:
        return {service for service in _SERVICES
                if self._state.get(f"mail_notify_{service}")
                and self._state.get(f"mail_notify_{service}_components")}

    def services_needing_quota(self) -> set:
        paid = self._state.get("firefox_paid_profiles", {})
        return {service for service in paid
                if self._state.get(f"mail_notify_{service}_early_refresh")}

    def reset_account(self, service):
        with self._pending_lock:
            self._baseline[service] = self._candidate[service] = None
            self._verified_paid_profiles.pop(service, None)
            self._state.get("firefox_paid_profiles", {}).pop(service, None)
            self._state["mail_pending_early_refresh"] = [
                event for event in self._state.get("mail_pending_early_refresh", [])
                if event.get("service") != service
            ]

    # ── 服务状态异常/恢复 ─────────────────────────────────────────────────────

    def check_status(self, service, status_raw):
        """status_raw 为 None（未抓）或 "unknown"（抓取失败）时不更新基准——不能把
        "这次没抓到"误判成"状态变成了未知"。基准值无论开关是否打开都持续更新，这样
        用户中途打开开关时第一次跳变就能基于真实的上一个状态判断。"""
        selected = self._state.get(f"mail_notify_{service}_components") or []
        if status_raw is None or status_raw == "unknown" or not selected:
            return
        result = usage.worst_status_by_id(status_raw, selected, service)
        if result is None:
            return
        new_status, _key, component_name = result
        prev_status = self._last_status[service]
        self._last_status[service] = new_status
        if self._state.get(f"mail_notify_{service}", False) and self.auth_code:
            snapshot = dict(self._state)
            auth_code, lang = self.auth_code, self._get_lang()
            label = SERVICE_MAIL_LABELS[service]

            def _send():
                with self._send_lock:
                    usage.maybe_send_status_change_mail(
                        snapshot, label, prev_status, new_status, component_name,
                        auth_code=auth_code, lang=lang)
            threading.Thread(target=_send, daemon=True).start()

    # ── 7 天额度提前刷新 ──────────────────────────────────────────────────────

    def check_early_refresh(self, service, data):
        """原定重置时间没到，剩余额度却真的从低于满格涨回满格（见
        usage.should_notify_early_refresh）。连续两轮都命中才判定并入队，防一次
        接口抖动被误判；没确认就丢弃候选。判定只看剩余百分比，不看会漂移的
        reset_at（lessons 2026-09-08）。基准值无论开关是否打开都持续更新。"""
        profile = data.get("profile") if data else None
        plan = str(data.get("plan") or "").strip().lower() if data else ""
        paid = self._state.setdefault("firefox_paid_profiles", {})
        if profile and (plan in _FREE_PLANS or paid.get(service) not in (None, profile)):
            self.reset_account(service)
            self._save()
        if not profile or plan not in _PAID_PLANS[service]:
            with self._pending_lock:
                self._verified_paid_profiles.pop(service, None)
            self._candidate[service] = None
            return
        with self._pending_lock:
            self._verified_paid_profiles[service] = profile
            if paid.get(service) != profile:
                paid[service] = profile
                self._save()
        new_reset = data.get("7d_reset")
        new_pct = data.get("7d_left")
        if new_reset is None or new_pct is None:
            return
        baseline = self._baseline[service]
        prev_reset, prev_pct = baseline if baseline else (None, None)
        hit = usage.should_notify_early_refresh(prev_reset, prev_pct, new_reset, new_pct)
        candidate = self._candidate[service]

        if hit and candidate is None:
            self._candidate[service] = (new_reset, new_pct)
            return

        if hit and candidate is not None:
            if self._state.get(f"mail_notify_{service}_early_refresh", False):
                event_id = f"{service}:early_refresh:{new_reset}"
                with self._pending_lock:
                    pending = list(self._state.get("mail_pending_early_refresh") or [])
                    if not any(e.get("event_id") == event_id for e in pending):
                        pending.append({
                            "service": service, "event_id": event_id, "profile": profile,
                            "prev_reset": prev_reset, "prev_pct": prev_pct,
                            "new_reset": new_reset, "new_pct": new_pct,
                        })
                        # 整体替换列表而不是原地 append：主线程可能同时在序列化状态。
                        self._state["mail_pending_early_refresh"] = pending
                        self._save()
            self._candidate[service] = None
        elif candidate is not None:
            self._candidate[service] = None

        self._baseline[service] = (new_reset, new_pct)

    def kick_pending_delivery(self):
        """待发队列非空时在独立 daemon 线程投递；已有投递在跑就直接返回，
        下一轮刷新会再来。"""
        if not self._state.get("mail_pending_early_refresh"):
            return
        if not self._send_lock.acquire(blocking=False):
            return

        def _run():
            try:
                self._retry_pending()
            finally:
                self._send_lock.release()
        threading.Thread(target=_run, daemon=True).start()

    def _update_pending(self, event, mutate):
        with self._pending_lock:
            pending = [dict(e) for e in self._state.get("mail_pending_early_refresh") or []]
            for item in pending:
                if _event_key(item) == _event_key(event):
                    mutate(item)
            self._state["mail_pending_early_refresh"] = pending
            self._save()

    def _remove_pending(self, event):
        with self._pending_lock:
            self._state["mail_pending_early_refresh"] = [
                e for e in self._state.get("mail_pending_early_refresh") or []
                if _event_key(e) != _event_key(event)]
            self._save()

    def _retry_pending(self):
        """每个事件最多尝试三次（首次加最多两次重试），第三次仍失败就停止，避免
        短暂故障演变成整个周期反复连邮箱。授权码只使用进程内已加载的那份。"""
        with self._pending_lock:
            pending = [dict(e) for e in self._state.get("mail_pending_early_refresh") or []]
        for event in pending:
            service = event["service"]
            if not self._state.get(f"mail_notify_{service}_early_refresh", False):
                self._diag(service, event["event_id"], "disabled")
                self._remove_pending(event)
                continue
            if not event.get("profile"):
                self._remove_pending(event)
                continue
            if self._verified_paid_profiles.get(service) != event["profile"]:
                continue
            # 网络调用前先持久化次数，App 在 IMAP/SMTP 中被卡住或强杀后重启也不会
            # 把同一事件当成从未投递而无限重试。
            holder = {}

            def _bump(item, holder=holder):
                if self._verified_paid_profiles.get(service) == item.get("profile"):
                    item["attempts"] = int(item.get("attempts", 0)) + 1
                    holder["event"] = dict(item)
            self._update_pending(event, _bump)
            if "event" not in holder:
                continue
            event = holder["event"]
            result = usage.maybe_send_early_refresh_mail(
                self._state, SERVICE_MAIL_LABELS[service], event["prev_reset"], event["prev_pct"],
                event["new_reset"], event["new_pct"], auth_code=self.auth_code,
                lang=self._get_lang())
            outcome = result["outcome"]
            event_id = result.get("event_id", event["event_id"])
            error_type = result.get("error_type")
            if (outcome, error_type) != (event.get("last_outcome"), event.get("last_error_type")):
                self._diag(service, event_id, outcome, error_type)
            if outcome in ("sent", "already_sent", "not_early_refresh"):
                self._remove_pending(event)
            elif event["attempts"] >= EARLY_REFRESH_MAX_ATTEMPTS:
                self._diag(service, event_id, "retry_exhausted", error_type)
                self._remove_pending(event)
            else:
                def _record(item, outcome=outcome, error_type=error_type):
                    item["last_outcome"] = outcome
                    if error_type:
                        item["last_error_type"] = error_type
                    else:
                        item.pop("last_error_type", None)
                self._update_pending(event, _record)


def _event_key(event):
    return event.get("event_id"), event.get("service"), event.get("profile")
