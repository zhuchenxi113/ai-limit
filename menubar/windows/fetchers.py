"""数据抓取与格式化。从 mac 版 ai-limit-app.py 复制的纯逻辑函数
（不碰 rumps/AppKit，逻辑对两个平台完全一致）。修 bug 时两边要同步改。
"""
import datetime
import socket
from menubar.windows import firefox_accounts
import urllib.error

from usage import (
    live_claude_plan,
    live_claude_usage,
    live_codex_web_usage,
    _classify_codex_windows,
    ClaudeWebError,
    CodexWebError,
    CodexAuthError,
    TZ_LOCAL,
    epoch_to_local,
    fetch_status_components,
    worst_status_by_id,
    CLAUDE_STATUS_COMPONENTS_URL,
    CODEX_STATUS_COMPONENTS_URL,
)

import ai_limit_i18n as _i18n
from lang_win import tr as _tr
_ZH_WEEKDAYS = "一二三四五六日"
_EN_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

_STATUS_COLORS = {
    # Claude Status 官方色系：status.claude.com 的 pageColorData。必须与 mac 版
    # ai-limit-app.py 的 _STATUS_COLORS 逐项一致，否则同一状态在两平台颜色会
    # 明显偏色（如 degraded_performance 曾用 #c78d00，比官方 #FAA72A 偏暗偏棕）。
    "operational": "#76AD2A",
    "under_maintenance": "#2C84DB",
    "degraded_performance": "#FAA72A",
    "partial_outage": "#E86235",
    "major_outage": "#E04343",
    "critical": "#E04343",
    "unknown": "#B0AEA5",
    "loading": "#B0AEA5",
}


def fetch_service_status(service: str):
    """Fetch a full, current Statuspage component list for one provider."""
    url = (CLAUDE_STATUS_COMPONENTS_URL if service == "claude"
           else CODEX_STATUS_COMPONENTS_URL)
    components = fetch_status_components(url)
    return components if components is not None else "unknown"


def status_info(raw_status, selected_keys: list[str], service: str, lang: str):
    """Format the worst selected component for the Windows panel.

    selected_keys 是内部稳定 key 列表；按官方组件 ID 匹配实时状态，官方改名
    （name 变、id 不变）时仍能命中。展示名优先用本次 API 返回的官方名称。
    """
    if not selected_keys:
        return None
    if raw_status is None:
        return {
            "text": _tr(lang, "正在获取状态…", "正在獲取狀態…", "Fetching status…"),
            "status": "loading",
            "color": _STATUS_COLORS["loading"],
        }
    if raw_status == "unknown":
        return {
            "text": _tr(lang, "状态未知", "狀態未知", "Status unknown"),
            "status": "unknown",
            "color": _STATUS_COLORS["unknown"],
        }
    result = worst_status_by_id(raw_status, selected_keys, service)
    if result is None:
        return {
            "text": _tr(lang, "状态未知", "狀態未知", "Status unknown"),
            "status": "unknown",
            "color": _STATUS_COLORS["unknown"],
        }
    status, _key, component = result
    labels = {
        "operational": _tr(lang, "状态正常", "狀態正常", "Operational"),
        "under_maintenance": _tr(lang, "维护中", "維護中", "Maintenance"),
        "degraded_performance": _tr(lang, "性能下降", "性能下降", "Degraded"),
        "partial_outage": _tr(lang, "部分中断", "部分中斷", "Partial outage"),
        "major_outage": _tr(lang, "服务中断", "服務中斷", "Outage"),
        "critical": _tr(lang, "服务中断", "服務中斷", "Outage"),
    }
    return {
        "text": labels.get(status, _tr(lang, "状态未知", "狀態未知", "Status unknown")),
        "status": status,
        "component": component,
        "color": _STATUS_COLORS.get(status, _STATUS_COLORS["unknown"]),
    }


_ZH_HANT_WEEKDAYS = "一二三四五六日"  # 数字部分简繁同字，跟简体共用


def _fmt_plan(plan, lang="zh-Hans"):
    if not plan or plan == "?":
        return ""
    plan = str(plan).replace("_", " ").title()
    return _tr(lang, " 方案：{plan}", " 方案：{plan}", " Plan: {plan}", plan=plan)


def _fmt_reset_dt(dt, lang):
    today = datetime.datetime.now(TZ_LOCAL).date()
    target = dt.date()
    days = (target - today).days
    next_week = target.isocalendar()[:2] > today.isocalendar()[:2]
    if lang == "en":
        if days == 0:    wd = "today"
        elif days == 1:  wd = "tomorrow"
        elif days == 2:  wd = "2 days"
        elif next_week:  wd = f"next {_EN_WEEKDAYS[dt.weekday()]}"
        else:            wd = _EN_WEEKDAYS[dt.weekday()]
        return f"{dt:%H:%M}  {wd}"
    if lang not in ("zh-Hans", "zh-Hant"):
        # 2026-10-11 新增的语言，同 macOS 侧 _fmt_reset_dt
        day = _i18n.weekday(lang, dt.weekday())
        if days == 0:    wd = _tr(lang, "今天", "今天", "today")
        elif days == 1:  wd = _tr(lang, "明天", "明天", "tomorrow")
        elif days == 2:  wd = _tr(lang, "后天", "後天", "2 days")
        elif next_week:  wd = _tr(lang, "下周{day}", "下週{day}", "next {day}", day=day)
        else:            wd = day
        return _tr(lang, "{day} {time}", "{day} {time}", "{time}  {day}", day=wd, time=f"{dt:%H:%M}")
    if lang == "zh-Hant":
        if days == 0:    wd = "今天"
        elif days == 1:  wd = "明天"
        elif days == 2:  wd = "後天"
        elif next_week:  wd = f"下週{_ZH_HANT_WEEKDAYS[dt.weekday()]}"
        else:            wd = f"週{_ZH_HANT_WEEKDAYS[dt.weekday()]}"
    else:
        if days == 0:    wd = "今天"
        elif days == 1:  wd = "明天"
        elif days == 2:  wd = "后天"
        elif next_week:  wd = f"下周{_ZH_WEEKDAYS[dt.weekday()]}"
        else:            wd = f"周{_ZH_WEEKDAYS[dt.weekday()]}"
    if len(wd) < 3:
        wd += "　" * (3 - len(wd))
    return f"{wd} {dt:%H:%M}"


def fmt_reset_epoch(epoch, lang="zh-Hans"):
    try:
        return _fmt_reset_dt(epoch_to_local(int(epoch)), lang)
    except Exception:
        return "?"


def fmt_reset_iso(iso, lang="zh-Hans"):
    try:
        return _fmt_reset_dt(datetime.datetime.fromisoformat(iso).astimezone(TZ_LOCAL), lang)
    except Exception:
        return "?"


def _fmt_reset_7d_tip(dt, lang):
    """7d 行悬停提示：日期 + 时间点 + 剩余天数小时数（对齐 macOS）。

    行内只放「周几 时间点」（与 5h 行同），这段较长的信息放悬停提示以缩窄面板。"""
    now = datetime.datetime.now(TZ_LOCAL)
    secs = max(0, int((dt - now).total_seconds()))
    d, h = secs // 86400, (secs % 86400) // 3600
    date_s = f"{dt.month}/{dt.day} {dt:%H:%M}"
    # 文案与 macOS 同文，共用 12 种译文表里的同一条译文。
    return _tr(lang, "{date} · 剩{d}天{h}小时", "{date} · 剩{d}天{h}小時", "{date} · {d}d {h}h left",
               date=date_s, d=d, h=h)


def reset_7d_tip_epoch(epoch, lang="zh-Hans"):
    """Codex 侧 resets_at 是 epoch 秒；解析失败返回 None（不显示提示）。"""
    try:
        return _fmt_reset_7d_tip(epoch_to_local(int(epoch)), lang)
    except Exception:
        return None


def reset_7d_tip_iso(iso, lang="zh-Hans"):
    """Claude 侧 resets_at 是 ISO8601 字符串；解析失败返回 None。"""
    try:
        return _fmt_reset_7d_tip(datetime.datetime.fromisoformat(iso).astimezone(TZ_LOCAL), lang)
    except Exception:
        return None


def window_shorthand(window_minutes):
    if not window_minutes:
        return None
    hours = window_minutes / 60
    if hours < 24:
        return f"{round(hours) or 1}h"
    return f"{round(hours / 24)}d"


def fetch_claude(lang, selected_profile=None):
    try:
        key, cookies = firefox_accounts.select("claude", selected_profile) if selected_profile is not None else ("", None)
        options = {"cookies": cookies} if cookies is not None else {}
        data = live_claude_usage(browser="firefox", **options)
        source = "firefox"
        try:
            plan = live_claude_plan(browser="firefox", **options)
        except Exception:
            plan = None
        five_h = data.get("five_hour") or {}
        seven_d = data.get("seven_day") or {}
        return {
            "5h_left":  int(round(100 - float(five_h["utilization"]))) if five_h.get("utilization") is not None else None,
            "7d_left":  int(round(100 - float(seven_d["utilization"]))) if seven_d.get("utilization") is not None else None,
            "5h_reset": five_h.get("resets_at"),
            "7d_reset": seven_d.get("resets_at"),
            "plan":     plan,
            "source":   source,
            "profile": key,
        }
    except firefox_accounts.FirefoxSessionUnavailable:
        return {
            "error": _tr(lang, "请在 Firefox 登录 claude.ai", "請在 Firefox 登入 claude.ai",
                         "Sign in to claude.ai with Firefox"),
            "account_warning": True,
        }
    except ClaudeWebError as e:
        kind = getattr(e, "kind", "generic")
        raw_msg = str(e)
        account_warning = kind in ("auth", "browser_session") or "cannot read browser cookies" in raw_msg
        if kind == "cloudflare":
            msg = _tr(lang, "被拦截，打开用量页勿关", "被攔截，開啟用量頁面並保持開啟，以觸發驗證",
                      "Blocked, open Claude usage, keep open")
        elif kind == "auth":
            if e.status == 403:
                return {"error": _tr(lang, "当前未提供", "目前尚未提供", "Currently unavailable"),
                        "icon_warning": False, "quota_unavailable": True}
            msg = _tr(lang, "需在浏览器重新登录 claude.ai", "需在瀏覽器重新登入 claude.ai",
                      "Re-login at claude.ai in browser")
        elif kind == "browser_session" or "cannot read browser cookies" in raw_msg:
            msg = _tr(lang,
                "请在 Firefox 登录 claude.ai",
                "請在 Firefox 登入 claude.ai",
                "Sign in to claude.ai with Firefox")
        else:
            msg = raw_msg
            if "JSON" in msg or "DOCTYPE" in msg or "html" in msg.lower():
                msg = _tr(lang, "网络不可用或需重新登录 claude.ai", "網絡不可用或需重新登入 claude.ai",
                          "Network error or re-login at claude.ai required")
                account_warning = True
        return {"error": msg, "account_warning": account_warning}
    except (socket.timeout, TimeoutError):
        return {
            "error": _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later"),
            "icon_warning": False,
        }
    except urllib.error.URLError:
        return {
            "error": _tr(lang, "网络不可用", "網絡不可用", "Network unavailable"),
            "icon_warning": False,
        }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def fetch_codex(lang, selected_profile=None):
    try:
        key, cookies = firefox_accounts.select("codex", selected_profile) if selected_profile is not None else ("", None)
        options = {"cookies": cookies} if cookies is not None else {}
        _ts, rl = live_codex_web_usage(browser="firefox", **options)
        short_win, long_win = _classify_codex_windows(rl)
        return {
            "5h_left":  int(round(100 - short_win.get("used_percent", 0))) if short_win else None,
            "7d_left":  int(round(100 - long_win.get("used_percent", 0))) if long_win else None,
            "5h_reset": short_win.get("resets_at") if short_win else None,
            "7d_reset": long_win.get("resets_at") if long_win else None,
            "5h_label": window_shorthand(short_win.get("window_minutes")) if short_win else "5h",
            "7d_label": window_shorthand(long_win.get("window_minutes")) if long_win else "7d",
            "plan":     rl.get("plan_type") or "?",
            "source":   "firefox",
            "profile": key,
        }
    except firefox_accounts.FirefoxSessionUnavailable:
        return {
            "error": _tr(lang, "请在 Firefox 登录 chatgpt.com", "請在 Firefox 登入 chatgpt.com",
                         "Sign in to chatgpt.com with Firefox"),
            "account_warning": True,
        }
    except CodexAuthError:
        return {"error": _tr(lang,
            "无 Codex 权限（可能未订阅或需重新登录）",
            "無 Codex 權限（可能未訂閱或需重新登入）",
            "No Codex access (subscription required or re-login needed)"), "account_warning": True}
    except CodexWebError as e:
        kind = getattr(e, "kind", "generic")
        msg = str(e)
        if kind in ("browser_session", "auth") or "cannot read chatgpt.com cookies" in msg:
            msg = _tr(lang,
                "请在 Firefox 登录 chatgpt.com",
                "請在 Firefox 登入 chatgpt.com",
                "Sign in to chatgpt.com with Firefox")
            return {"error": msg, "account_warning": True}
        elif kind in ("network", "timeout") or "timed out" in msg or "urlopen" in msg:
            msg = _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later")
            return {"error": msg, "icon_warning": False}
        return {"error": msg}
    except (socket.timeout, TimeoutError):
        return {
            "error": _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later"),
            "icon_warning": False,
        }
    except urllib.error.URLError:
        return {
            "error": _tr(lang, "网络不可用", "網絡不可用", "Network unavailable"),
            "icon_warning": False,
        }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
