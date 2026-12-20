#!/usr/bin/env python3
"""
usage.py — 查看 Claude Code + CodeX 本周 token 消耗与额度状态

用法：
    python tools/usage.py
    python tools/usage.py --days 3     # 只看最近 3 天
    python tools/usage.py --all        # 看全部历史（跨周汇总）
"""
import argparse
import base64
import functools
import html
import datetime
import locale as _locale
import os
import json
import pathlib
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

import ai_limit_i18n as _i18n

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

CLAUDE_BASE = pathlib.Path.home() / ".claude" / "projects"
CODEX_BASE = pathlib.Path.home() / ".codex" / "sessions"
_CODEX_WINDOW_CACHE = pathlib.Path.home() / ".codex_window_cache"
_MENUBAR_HISTORY_PATH = pathlib.Path.home() / ".ai-limit-menubar-history.jsonl"
_MAIL_DIAGNOSTICS_PATH = pathlib.Path.home() / ".ai-limit-mail-diagnostics.jsonl"
TZ_LOCAL = datetime.datetime.now().astimezone().tzinfo
TZ_ABBR  = datetime.datetime.now().astimezone().strftime('%Z')
__version__ = "0.3.43"

# ── 外观配置（可直接修改） ────────────────────────────────────────────────────
WARN_THRESHOLD = 20    # 剩余低于此值（%）显示黄色
CRIT_THRESHOLD = 10    # 剩余低于此值（%）显示红色
COLOR_OK   = "\033[32m"   # 绿：正常（ANSI 色码，32=绿 33=黄 36=青 34=蓝）
COLOR_WARN = "\033[33m"   # 黄：偏低
COLOR_CRIT = "\033[31m"   # 红：告警
# ─────────────────────────────────────────────────────────────────────────────

if IS_WINDOWS:
    try:
        import ctypes
        _kernel32 = ctypes.windll.kernel32
        _kernel32.SetConsoleMode(_kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass
    # 中文 Windows 终端默认用 GBK（cp936）codepage，画进度条用的 Unicode 方块字符
    # （░▓ 等）在 GBK 下无法编码，不重定向输出编码会直接崩溃退出。
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

_C   = bool(sys.stdout and sys.stdout.isatty())
_DIM = "\033[2m" if _C else ""
_BOLD= "\033[1m" if _C else ""
_RST = "\033[0m" if _C else ""
_OK  = COLOR_OK   if _C else ""
_WRN = COLOR_WARN if _C else ""
_CRT = COLOR_CRIT if _C else ""

def _bc(r: float) -> str:
    return _OK if r >= WARN_THRESHOLD else (_WRN if r >= CRIT_THRESHOLD else _CRT)


@functools.lru_cache(maxsize=1)
def _chrome_ua() -> str:
    ver = "124.0.0.0"
    if IS_WINDOWS:
        # 浏览器已在运行时，Windows 上 `chrome.exe/msedge.exe --version` 不会打印版本号，
        # 而是把参数转发给已运行实例、原样打印一句本地化提示（如"正在现有浏览器会话中打开。"），
        # 且该提示是本地 ANSI codepage 编码，UTF-8 decode 会直接抛异常。
        # 改为直接读可执行文件自身的 VERSIONINFO 资源，不受运行状态影响，也不需要唤起浏览器。
        candidates = [
            p for p in (
                os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            ) if os.path.exists(p)
        ]
        for path in candidates:
            try:
                import win32api
                info = win32api.GetFileVersionInfo(path, "\\")
                ms, ls = info["FileVersionMS"], info["FileVersionLS"]
                ver = f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
                break
            except Exception:
                continue
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{ver} Safari/537.36"
        )
    candidates = (
        ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
        if IS_MACOS
        else ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]
    )
    for cmd in candidates:
        try:
            raw = subprocess.check_output(
                [cmd, "--version"], timeout=3, stderr=subprocess.DEVNULL,
            ).decode().strip()
            parts = raw.split()
            if parts:
                ver = parts[-1]
                break
        except Exception:
            continue
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{ver} Safari/537.36"
    )

def _colored_bar(remaining: float, width: int = 20) -> str:
    filled = round(remaining / 100 * width)
    return f"{_bc(remaining)}{'█'*filled}{_DIM}{'░'*(width-filled)}{_RST}"

def _bold_bar(pct: float, width: int = 20) -> str:
    filled = round(pct / 100 * width)
    return f"{_BOLD}{'█'*filled}{_RST}{_DIM}{'░'*(width-filled)}{_RST}"


REMOTE_TIMEOUT_SEC = 15
CLAUDE_WEB_TIMEOUT_SEC = 15


def _classify_lang_tag(tag: str) -> str:
    """把语言标签 / locale 字符串 / Windows 本地化显示名归到 15 种语言之一，
    规则见 ai_limit_i18n.classify_lang_tag（中文分简繁，认不出给 "en"）。"""
    return _i18n.classify_lang_tag(tag)


def _windows_ui_language_tag():
    """取 Windows「设置 → 时间和语言 → 语言」里的首选 UI 语言标签（如 "zh-Hant-TW"）。

    跟 menubar/windows/lang_win.py 用同一个 GetUserPreferredUILanguages API，
    这里单独实现一份是因为 usage.py 是独立可用的 CLI 模块，不依赖 menubar/
    目录存在。GetUserDefaultUILanguage() 解出的 LANGID 数字常量已被 Microsoft
    标记为不推荐，改用这个 API 直接拿可读语言标签。
    """
    import ctypes
    from ctypes import wintypes

    _MUI_LANGUAGE_NAME = 0x8
    kernel32 = ctypes.windll.kernel32
    kernel32.GetUserPreferredUILanguages.argtypes = (
        wintypes.DWORD,
        ctypes.POINTER(wintypes.ULONG),
        ctypes.c_wchar_p,
        ctypes.POINTER(wintypes.ULONG),
    )
    kernel32.GetUserPreferredUILanguages.restype = wintypes.BOOL

    num_langs = wintypes.ULONG(0)
    buf_len = wintypes.ULONG(0)
    kernel32.GetUserPreferredUILanguages(
        _MUI_LANGUAGE_NAME, ctypes.byref(num_langs), None, ctypes.byref(buf_len)
    )
    if buf_len.value == 0:
        return None
    buf = ctypes.create_unicode_buffer(buf_len.value)
    ok = kernel32.GetUserPreferredUILanguages(
        _MUI_LANGUAGE_NAME, ctypes.byref(num_langs), buf, ctypes.byref(buf_len)
    )
    if not ok:
        return None
    raw = buf[: buf_len.value]
    langs = [s for s in raw.split("\x00") if s]
    return langs[0] if langs else None


def _detect_lang() -> str:
    env = os.environ.get("AI_LIMIT_LANG", "")
    if env:
        return _classify_lang_tag(env)
    # Windows 的 locale.getlocale() 返回本地化显示名（如 'Chinese (Simplified)_China'），
    # 不是 POSIX 的 'zh_CN'，直接 startswith('zh') 会把中文用户漏判成英文——macOS 返回
    # 'zh_CN' 正常，所以这个坑只在 Windows 上出现。改用可靠的 UI 语言 API。
    if IS_WINDOWS:
        try:
            tag = _windows_ui_language_tag()
            if tag:
                return _classify_lang_tag(tag)
        except Exception:
            pass
    try:
        loc = (_locale.getlocale()[0] or os.environ.get("LANG", "")).lower()
        return _classify_lang_tag(loc)
    except Exception:
        return "en"


LANG = _detect_lang()


def t(zh_hans: str, zh_hant: str, en: str, **fmt) -> str:
    """按 CLI 语言取文案；简繁英以外的语言用英文原文查 ai_limit_i18n 的译文表。
    带变量的文案写模板 + 关键字参数，不写 f-string（见 ai_limit_i18n 模块说明）。"""
    return _i18n.tr(LANG, zh_hans, zh_hant, en, **fmt)


# ── 工具函数 ─────────────────────────────────────────────────────────────────

CLAUDE_USAGE_URL = "https://claude.ai/settings/usage"
CODEX_USAGE_URL = "https://chatgpt.com/settings/usage"

# Statuspage.io 官方公开只读 API，无需鉴权；components.json 是全量组件列表
# （summary.json 只含 showcase=true 的组件，OpenAI 的 CLI/App 这些不在其中）
CLAUDE_STATUS_COMPONENTS_URL = "https://status.claude.com/api/v2/components.json"
CODEX_STATUS_COMPONENTS_URL = "https://status.openai.com/api/v2/components.json"
CLAUDE_STATUS_PAGE_URL = "https://status.claude.com/"
CODEX_STATUS_PAGE_URL = "https://status.openai.com/"

# Statuspage 组件 status 取值的严重度排序，用于多选取最差
STATUS_SEVERITY = {
    "operational": 0,
    "under_maintenance": 1,
    "degraded_performance": 2,
    "partial_outage": 3,
    "major_outage": 4,
    "critical": 4,
}

# ── 状态渠道统一定义（跨平台共享单源）─────────────────────────────────────────
# 每个渠道有三层身份，各司其职，不能混用：
#   1. 内部稳定 key：写进偏好文件、保存用户勾选，永不随官方改名变化
#   2. 官方组件 ID：Statuspage components.json 里的 `id`，用于实时状态匹配；
#      官方改名（改 `name`）时 `id` 不变，所以按 ID 匹配才能在改名后继续工作
#   3. 官方名称：仅用于展示兜底和旧配置迁移（旧版本按 name 存过勾选）
# 元组顺序 = 渠道定义顺序，用于"并列取最差时保持稳定顺序"和菜单展示顺序。
# 定义在 usage.py 是因为 mac 版（ai-limit-app.py）与 Windows 版（menubar/windows/*）
# 都从这里取，避免两平台各写一份 drift。
STATUS_CHANNELS = {
    "claude": (
        # (内部 key,        官方组件 ID,     官方名称)
        ("claude_code",    "yyzkbfz2thpt", "Claude Code"),
        ("claude_web",     "rwppv331jlwc", "claude.ai"),
        ("claude_cowork",  "bpp5gb3hpjcl", "Claude Cowork"),
        ("claude_api",     "k8w3r06qmzrp", "Claude API (api.anthropic.com)"),
        ("claude_console", "0qbwn08sd68x", "Claude Console (platform.claude.com)"),
    ),
    "codex": (
        ("codex_app",    "01KMKFAMWKQ81YWSE1Z18R6VHR", "Codex in ChatGPT Desktop"),
        ("chatgpt_work", "01KX45G1SH21AX5DT93D4HMF0P", "ChatGPT Work"),
        ("codex_cli",    "01KMKFAMWKNQ84Z1766MV08ZDE", "CLI"),
        ("codex_api",    "01KMP3KP5MGE23B80K1EK4S8PV", "Codex API"),
        ("codex_vscode", "01KMP3KP5M8X0EBTVW6KN327EE", "VS Code extension"),
        ("codex_web",    "01JVCV8YSWZFRSM1G5CVP253SK", "Codex Web"),
    ),
}

# 每个服务默认勾选的内部 key。Claude 只默认勾 Claude Code；Codex 默认勾
# App / CLI / API，ChatGPT Work、Claude Cowork 存在但默认不勾。
STATUS_DEFAULT_SELECTION = {
    "claude": ("claude_code",),
    "codex": ("codex_app", "codex_cli", "codex_api"),
}

# 除官方名称外，还需兼容的历史别名 → 内部 key。旧版本 Windows/mac 曾用 "App"
# 作为 codex_app 的显示名存进偏好文件，迁移时要认得。
STATUS_LEGACY_NAME_ALIASES = {
    "claude": {},
    "codex": {
        "App": "codex_app",
    },
}


def status_channels(service: str) -> tuple:
    """返回某服务的渠道定义元组（内部 key, 官方 ID, 官方名称），按定义顺序。"""
    return STATUS_CHANNELS.get(service, ())


def status_default_selection(service: str) -> list:
    """返回某服务的默认勾选内部 key 列表（新的可变副本）。"""
    return list(STATUS_DEFAULT_SELECTION.get(service, ()))


def _status_alias_map(service: str) -> dict:
    """把该服务下所有已知写法（内部 key / 官方名称 / 历史别名）映射到内部 key。"""
    alias = {}
    for key, _cid, name in STATUS_CHANNELS.get(service, ()):
        alias[key] = key
        alias[name] = key
    alias.update(STATUS_LEGACY_NAME_ALIASES.get(service, {}))
    return alias


def normalize_status_key(service: str, value):
    """把单个存储值（旧名称、历史别名或内部 key）规范化为内部 key。
    无法识别（含 None、非字符串、未知字符串）时返回 None。纯函数。"""
    if not isinstance(value, str):
        return None
    return _status_alias_map(service).get(value)


def normalize_status_selection(service: str, values) -> list:
    """把一组勾选存储值规范化为内部 key 列表：去重、丢弃无法识别项，
    并按渠道定义顺序排列（保证并列取最差时顺序稳定）。空输入返回空列表
    （不回退默认值——空勾选是合法的"不显示状态点"意图）。纯函数。"""
    alias = _status_alias_map(service)
    seen = set()
    for value in values or []:
        key = alias.get(value) if isinstance(value, str) else None
        if key:
            seen.add(key)
    return [key for key, _cid, _name in STATUS_CHANNELS.get(service, ()) if key in seen]


def worst_status_by_id(components, selected_keys, service):
    """按官方组件 ID 匹配已选内部 key，返回其中严重度最差的一项。

    返回 (status, key, name)：
      - status: Statuspage 组件状态字符串（operational / degraded_performance …）
      - key:    命中的内部稳定 key
      - name:   本次 API 返回的官方名称（用于展示，官方改名后自动跟随）
    并列（严重度相同）时按渠道定义顺序取排在前面的。
    所有已选 key 的官方 ID 都不在 components 里（接口失败留空、或 ID 消失）时
    返回 None —— 调用方据此显示中性"未知"，绝不沿用旧状态。纯函数。"""
    channels = {key: (cid, name) for key, cid, name in STATUS_CHANNELS.get(service, ())}
    order = {key: i for i, (key, _cid, _name) in enumerate(STATUS_CHANNELS.get(service, ()))}
    by_id = {c.get("id"): c for c in (components or [])}
    matched = []
    for key in selected_keys or []:
        info = channels.get(key)
        if info is None:
            continue
        cid, fallback_name = info
        comp = by_id.get(cid)
        if comp is None:
            continue
        matched.append((key, comp.get("status", "unknown"),
                        comp.get("name") or fallback_name))
    if not matched:
        return None
    matched.sort(key=lambda m: (-STATUS_SEVERITY.get(m[1], 0), order.get(m[0], 999)))
    key, status, name = matched[0]
    return status, key, name



def ts_to_local(iso: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ_LOCAL)


def epoch_to_local(epoch: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(epoch, tz=TZ_LOCAL)


def bar(pct: float, width: int = 20) -> str:
    filled = round(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


def remaining_percent(used_pct: float) -> float:
    return max(0, min(100, 100 - used_pct))


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


def fmt_plan(plan: str) -> str:
    if not plan or plan == "?":
        return "?"
    return str(plan).replace("_", " ").title()


def fmt_timezone(dt: datetime.datetime = None) -> str:
    """Return a localized timezone label without leaking OS text in the wrong script.

    macOS 的 strftime('%Z') 本身是语言无关的 ASCII 缩写（如 "CST"），任何
    LANG 下都安全。Windows 的 strftime('%Z') 则跟随系统区域设置返回完整
    本地化名称（如"中国标准时间"）；当系统区域设置是简体（多数中文
    Windows 用户的默认状态）、而用户用 AI_LIMIT_LANG 显式切到 zh-Hant 时，
    这段 OS 文本不会跟着变繁体，会在繁体输出里混入简体字（2026-08-04
    实测复现）。所以 Windows 上 zh-Hant 改走跟 en 一样的数字 UTC 偏移，
    绕开 OS 文本；zh-Hans 和 macOS 的 OS 原生文本本身跟场景一致，继续沿用。
    """
    if LANG == "zh-Hans" or (LANG == "zh-Hant" and not IS_WINDOWS):
        return TZ_ABBR
    # en 和 2026-10-11 新增的 12 种语言同理：OS 时区文本跟随系统区域设置，
    # 不一定是用户选的语言，统一用数字偏移。
    return _utc_offset_label(dt)


def _utc_offset_label(dt: datetime.datetime = None) -> str:
    """无歧义的数字 UTC 偏移标签（如 "UTC+08:00"），跟 fmt_timezone 里 en 分支
    是同一段逻辑，抽出来单独给 mail_fmt_reset_dt() 复用——"CST" 这类三字母缩写
    在国际上不唯一（中国标准时间/美国中部时间/古巴标准时间等都叫 CST），
    邮件是会被转发、脱离原上下文阅读的产物，不能像 CLI 那样假设"读的人
    肯定在这台机器本地时区"，所以邮件里的时间不分语言，一律标数字偏移。"""
    value = dt or datetime.datetime.now(TZ_LOCAL)
    offset = value.utcoffset()
    if offset is None:
        return "UTC"
    total_minutes = round(offset.total_seconds() / 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


_MAIL_ZH_WEEKDAYS = "一二三四五六日"
_MAIL_EN_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def mail_fmt_reset_dt(dt: datetime.datetime, lang: str = "zh-Hans") -> str:
    """邮件正文专用的时间格式化：跟 fmt_dt 一样是本机（用户设备）当前所在
    时区的本地时间——不是固定 UTC+00:00，"结合用户所在地时区"这件事已经
    做到了；跟 fmt_dt/menubar 的 _fmt_reset_dt 比有两处刻意不同：

    1. 时区标签一律用数字 UTC 偏移，不看语言（原因见 _utc_offset_label）。
    2. 星期用字面星期几（周三/Wed），不用"今天/明天/后天/下周三"这类相对
       日期词。相对词以"读的人此刻的时间"为参照系，CLI 输出/托盘图标是
       实时查看，问题不大；邮件常常延迟阅读（收件箱躺几天才点开很常见），
       "明天"这种词只要读信时刻比发信时刻晚超过一天就会变成错误信息——
       字面星期几配合具体日期不会随阅读时间推移过期，7 天后的重置时间
       跟明天的重置时间显示逻辑完全一样，不需要"下周"这种特殊分支。
    3. lang 走调用方传入的通知语言参数（跟 build_early_refresh_mail 的 lang
       同源），不读模块级 LANG——原因同 _utc_offset_label：LANG 反映的是
       这台设备/进程的系统语言，可能跟用户在 App 里选的通知语言不一致。"""
    date_part = dt.strftime("%m-%d")
    time_part = dt.strftime("%H:%M")
    offset = _utc_offset_label(dt)
    if lang == "en":
        weekday = _MAIL_EN_WEEKDAYS[dt.weekday()]
        return f"{date_part} ({weekday}) {time_part} {offset}"
    if lang in ("zh-Hans", "zh-Hant"):
        zhou = "週" if lang == "zh-Hant" else "周"
        weekday = f"{zhou}{_MAIL_ZH_WEEKDAYS[dt.weekday()]}"
        return f"{date_part}（{weekday}）{time_part} {offset}"
    # 2026-10-11 新增的语言：日韩沿用全角括号，其余同英文半角括号
    weekday = _i18n.weekday(lang, dt.weekday())
    if lang in ("ja", "ko"):
        return f"{date_part}（{weekday}）{time_part} {offset}"
    return f"{date_part} ({weekday}) {time_part} {offset}"


def fmt_error(error) -> str:
    """Keep OS-localized exception text out of an explicitly English CLI."""
    text = str(error)
    if LANG in ("zh-Hans", "zh-Hant", "ja", "ko") or not re.search(r"[\u3400-\u9fff]", text):
        return text
    return re.sub(
        r"[\u3400-\u9fff][\u3400-\u9fff，。！？、；：“”‘’（）\s]*",
        "localized system error",
        text,
    )


def fmt_dt(dt: datetime.datetime) -> str:
    return f"{dt.strftime('%m-%d %H:%M')} {fmt_timezone(dt)}"


def fmt_reset_dt(dt: datetime.datetime) -> str:
    _bare_zh = ["一", "二", "三", "四", "五", "六", "日"]  # 数字部分简繁同字
    _bare_en = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    today = datetime.datetime.now(TZ_LOCAL).date()
    target = dt.date()
    days = (target - today).days
    next_week = target.isocalendar()[:2] > today.isocalendar()[:2]
    if LANG == "en":
        if days == 0:
            wd = "today   "
        elif days == 1:
            wd = "tomorrow"
        elif days == 2:
            wd = "2 days  "
        elif next_week:
            wd = f"next {_bare_en[dt.weekday()]}"
        else:
            wd = f"{_bare_en[dt.weekday()]:<8}"
    elif LANG == "zh-Hant":
        if days == 0:
            wd = "今天  "
        elif days == 1:
            wd = "明天  "
        elif days == 2:
            wd = "後天  "
        elif next_week:
            wd = f"下週{_bare_zh[dt.weekday()]}"
        else:
            wd = f"週{_bare_zh[dt.weekday()]}  "
    elif LANG == "zh-Hans":
        if days == 0:
            wd = "今天  "
        elif days == 1:
            wd = "明天  "
        elif days == 2:
            wd = "后天  "
        elif next_week:
            wd = f"下周{_bare_zh[dt.weekday()]}"
        else:
            wd = f"周{_bare_zh[dt.weekday()]}  "
    else:
        # 2026-10-11 新增的语言：相对日期词查译文表，按显示宽度补齐（同英文 8 格）
        day = _i18n.weekday(LANG, dt.weekday())
        if days == 0:
            wd = t("今天", "今天", "today")
        elif days == 1:
            wd = t("明天", "明天", "tomorrow")
        elif days == 2:
            wd = t("后天", "後天", "2 days")
        elif next_week:
            wd = t("下周{day}", "下週{day}", "next {day}", day=day)
        else:
            wd = day
        wd = pad_display(wd, 8)
    return f"{wd} {dt.strftime('%m-%d %H:%M')} {fmt_timezone(dt)}"


def display_width(text: str) -> int:
    """终端显示宽度：中日韩全角字符占 2 格，泰文等组合附加符号占 0 格。"""
    import unicodedata
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_display(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── Claude Web 额度 (--claude-web) ────────────────────────────────────────────

_DIAG_LOG = pathlib.Path.home() / ".ai-limit-error.log"

def _diag_log(tag: str, info: dict, _max_lines: int = 200) -> None:
    """把出错现场写到 ~/.ai-limit-error.log，用于事后定位误判（如把瞬时 403
    误报成"需人机验证/重新登录"）。只在异常路径调用，频率低；保留最近
    _max_lines 条；任何写失败都静默吞掉，绝不影响主流程。"""
    try:
        line = json.dumps(
            {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
             "tag": tag, **info},
            ensure_ascii=False,
        )
        old = []
        try:
            old = _DIAG_LOG.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            pass
        lines = (old + [line])[-_max_lines:]
        _DIAG_LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def _cookie_summary(cookie_header: str) -> dict:
    """从 Cookie 请求头解析出关键 cookie 是否存在（不记录值，避免泄露 session）。
    用来区分'cookie 读取竞争读到残缺态'与'服务端真 403'。"""
    try:
        names = {p.split("=", 1)[0].strip() for p in cookie_header.split(";") if "=" in p}
    except Exception:
        names = set()
    return {
        "cookie_count": len(names),
        "has_sessionKey": "sessionKey" in names,
        "has_lastActiveOrg": "lastActiveOrg" in names,
        "has_cf_clearance": "cf_clearance" in names,
    }


# ── 浏览器 cookie 读取（Claude / Codex 共用） ──────────────────────────────
# macOS 上除 Chrome、Firefox 外，再依次尝试这些 Chromium 系浏览器。
# 路径与 browser_cookie3 内部一致；库会先取钥匙串密钥再查 cookie 文件，
# 所以这里先自己确认 cookie 文件存在，没装/没用过的浏览器直接跳过，避免无谓的钥匙串授权弹框。
# 注意：Arc / Vivaldi / Opera / Opera GX 的钥匙串项名取自库，作者本机未装，未实测。
_MACOS_EXTRA_BROWSERS = (
    ("Edge", "edge", (
        "~/Library/Application Support/Microsoft Edge/Default/Cookies",
        "~/Library/Application Support/Microsoft Edge/Profile */Cookies")),
    ("Brave", "brave", (
        "~/Library/Application Support/BraveSoftware/Brave-Browser/Default/Cookies",
        "~/Library/Application Support/BraveSoftware/Brave-Browser/Profile */Cookies")),
    ("Arc", "arc", (
        "~/Library/Application Support/Arc/User Data/Default/Cookies",
        "~/Library/Application Support/Arc/User Data/Profile */Cookies")),
    ("Vivaldi", "vivaldi", (
        "~/Library/Application Support/Vivaldi/Default/Cookies",
        "~/Library/Application Support/Vivaldi/Profile */Cookies")),
    ("Opera", "opera", (
        "~/Library/Application Support/com.operasoftware.Opera/Cookies",)),
    ("Opera GX", "opera_gx", (
        "~/Library/Application Support/com.operasoftware.OperaGX/Cookies",)),
    ("Chromium", "chromium", (
        "~/Library/Application Support/Chromium/Default/Cookies",
        "~/Library/Application Support/Chromium/Profile */Cookies")),
)

# AdsPower（指纹浏览器）：每个环境一个目录，内核 SunBrowser 带 --use-mock-keychain，
# cookie 不走钥匙串，而是用 Chromium 固定的 mock 密码加密（2026-11 在 SunBrowser 153 实测可解）。
_ADSPOWER_COOKIE_GLOB = (
    "~/Library/Application Support/adspower_global/cwd_global/source/cache/*/Default/Cookies")
_CHROMIUM_MOCK_KEYCHAIN_PASSWORD = b"mock_password"


def _existing_paths(patterns) -> list:
    import glob
    found = []
    for pattern in patterns:
        found.extend(glob.glob(os.path.expanduser(pattern)))
    return found


def _cookie_file_patterns(browser_name: str) -> tuple:
    if browser_name == "Chrome":
        return ("~/Library/Application Support/Google/Chrome/Default/Cookies",
                "~/Library/Application Support/Google/Chrome/Profile */Cookies")
    if browser_name == "Firefox":
        return ("~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite",)
    if browser_name == "AdsPower":
        return (_ADSPOWER_COOKIE_GLOB,)
    for label, _attr, patterns in _MACOS_EXTRA_BROWSERS:
        if label == browser_name:
            return patterns
    return ()


def _source_activity(browser_name: str) -> float:
    """该浏览器 cookie 文件的最近修改时间（秒），读不到返回 0。
    用来判断"最近在用哪个浏览器"：浏览器运行时会持续写 cookie 库，久未打开的几周不动。
    只是代理指标（2026-11-19 本机实测：AdsPower 当天、Brave 近一个月前，与实际使用一致），不是精确的登录时间。"""
    latest = 0.0
    for path in _existing_paths(_cookie_file_patterns(browser_name)):
        try:
            latest = max(latest, os.path.getmtime(path))
        except OSError:
            pass
    return latest


# 各浏览器在 ~/Library/Application Support 下的数据目录，用来判断"装了但被系统权限拦住"。
_BROWSER_DATA_DIRS = (
    ("Chrome", "~/Library/Application Support/Google/Chrome"),
    ("Firefox", "~/Library/Application Support/Firefox"),
    ("Edge", "~/Library/Application Support/Microsoft Edge"),
    ("Brave", "~/Library/Application Support/BraveSoftware/Brave-Browser"),
    ("Arc", "~/Library/Application Support/Arc"),
    ("Vivaldi", "~/Library/Application Support/Vivaldi"),
    ("Opera", "~/Library/Application Support/com.operasoftware.Opera"),
    ("Opera GX", "~/Library/Application Support/com.operasoftware.OperaGX"),
    ("Chromium", "~/Library/Application Support/Chromium"),
    ("AdsPower", "~/Library/Application Support/adspower_global"),
)


def blocked_browsers() -> list:
    """返回"已安装、但本进程被系统权限拦住读不了数据目录"的浏览器名（仅 macOS）。
    macOS 对其他应用的数据有保护（需要「完全磁盘访问权限」）；被拦时 browser_cookie3 只会报
    "Unable to read database file"，App 就静默退回到下一个能读的浏览器，用户只会发现显示的账号不对。
    2026-11-19 实测：ad-hoc 签名的本地构建读不了 Chrome/Edge/Brave/Firefox，只有 AdsPower 能读。
    目录不存在（没装）不算被拦。只做 listdir，很便宜，可在每轮刷新里调用。"""
    if not IS_MACOS:
        return []
    blocked = []
    for name, path in _BROWSER_DATA_DIRS:
        try:
            os.listdir(os.path.expanduser(path))
        except PermissionError:
            blocked.append(name)
        except OSError:
            pass   # 没装 / 不是目录，都不算"被拦"
    return blocked


def _read_adspower_cookies(domain_name: str) -> list:
    """读取 AdsPower 环境里 domain_name 的 cookie，多个环境时取最近改过且含该域的那个。
    读不到返回空列表；解密或库出错直接抛异常，由调用方记入错误详情。"""
    import hashlib
    import sqlite3
    import tempfile
    try:
        from Cryptodome.Cipher import AES
        from Cryptodome.Util.Padding import unpad
    except ImportError:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad

    files = sorted(_existing_paths([_ADSPOWER_COOKIE_GLOB]),
                   key=lambda p: os.path.getmtime(p), reverse=True)
    key = hashlib.pbkdf2_hmac("sha1", _CHROMIUM_MOCK_KEYCHAIN_PASSWORD, b"saltysalt", 1003, 16)
    chrome_now_us = int((time.time() + 11644473600) * 1_000_000)
    for src in files:
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "Cookies")
            shutil.copyfile(src, dst)  # 浏览器可能正占用，读副本
            con = sqlite3.connect(dst)
            try:
                meta = con.execute("select value from meta where key='version'").fetchone()
                has_domain_hash = bool(meta) and int(meta[0]) >= 24  # 新版值前带 32 字节域名哈希
                rows = con.execute(
                    "select name, value, encrypted_value, expires_utc from cookies "
                    "where instr(host_key, ?) > 0", (domain_name,)).fetchall()
            finally:
                con.close()
        cookies = []
        for name, value, enc, expires in rows:
            if expires and expires < chrome_now_us:
                continue
            if enc[:3] == b"v10":
                plain = unpad(AES.new(key, AES.MODE_CBC, b" " * 16).decrypt(enc[3:]), 16)
                value = (plain[32:] if has_domain_hash else plain).decode("utf-8")
            if value:
                cookies.append((name, value))
        if cookies:
            return cookies
    return []


def _claude_logged_in(names) -> bool:
    return "sessionKey" in names


def _chatgpt_logged_in(names) -> bool:
    # next-auth 会把长 token 拆成 session-token.0 / .1 等分片
    return any(n.startswith("__Secure-next-auth.session-token") for n in names)


def _browser_loaders(browser_cookie3, browser: str = "auto") -> list:
    """按优先级返回 [(浏览器名, 读取函数)]。
    顺序：Chrome → [Edge(仅 Windows)] → Firefox → [macOS: 其他 Chromium 系 → AdsPower]。
    browser == "firefox" 时只读 Firefox（Windows 的固定路径）。"""
    if browser == "firefox":
        return [("Firefox", browser_cookie3.firefox)]
    loaders = [("Chrome", browser_cookie3.chrome), ("Firefox", browser_cookie3.firefox)]
    if IS_WINDOWS:
        loaders.insert(1, ("Edge", browser_cookie3.edge))
    if IS_MACOS:
        for label, attr, patterns in _MACOS_EXTRA_BROWSERS:
            loader = getattr(browser_cookie3, attr, None)
            if loader is not None and _existing_paths(patterns):
                loaders.append((label, loader))
        loaders.append(("AdsPower", _read_adspower_cookies))
    return loaders


def _read_cookie_pairs(loader, domain_name: str) -> list:
    jar = loader(domain_name=domain_name)
    return [(c.name, c.value) if hasattr(c, "name") else tuple(c) for c in jar]


def _load_browser_cookies(browser_cookie3, domain_name: str, browser: str = "auto",
                          logged_in=None, prefer=None, key_fn=None):
    """依次尝试各浏览器，返回 (cookies, 错误列表)。
    logged_in(cookie 名集合) 为真才算命中；只读到匿名 cookie（没登录）的浏览器会被跳过继续找，
    都没登录时返回第一组匿名 cookie，让下游照旧报"未登录"。不传则读到非空就停（旧行为）。
    prefer（仅 browser == "auto" 时生效）：用户在菜单里选定的账号，只接受 key_fn(浏览器名, cookies)
    等于它的来源；找不到就返回空，不退回别的账号（退回会悄悄显示错账号）。"""
    errs = []
    anonymous = []
    use_prefer = bool(prefer) and key_fn is not None and browser == "auto"
    loaders = _browser_loaders(browser_cookie3, browser)
    if use_prefer:
        # 同一账号可能在多个浏览器登录：优先用最近有活动的那个（稳定排序，活跃度相同则保持原顺序）。
        # 按活跃度排好后取第一个匹配的，不用读完所有浏览器。
        loaders = sorted(loaders, key=lambda nl: -_source_activity(nl[0]))
    for name, loader in loaders:
        try:
            cookies = _read_cookie_pairs(loader, domain_name)
            if not cookies:
                continue
            ok = logged_in is None or logged_in({n for n, _ in cookies})
            if use_prefer:
                if ok and key_fn(name, cookies) == prefer:
                    return cookies, errs
                continue
            if ok:
                return cookies, errs
            anonymous = anonymous or cookies
        except Exception as e:
            errs.append(f"{name}: {e}")
    return ([] if use_prefer else anonymous), errs


# ── 账号选择（菜单里"Claude / Codex 账号"子菜单用） ──────────────────────────
# 选择值：Claude 用 lastActiveOrg（同一账号在多个浏览器登录会合并成一项）；
# Codex 用浏览器名（chatgpt cookie 里没有可靠的账号标识，不额外发请求去查）。
# 空串 = 自动（按 _browser_loaders 的顺序取第一个已登录的）。
_ACCOUNT_PREF = {"claude": "", "codex": ""}


def set_account_preference(service: str, value: str) -> None:
    if service in _ACCOUNT_PREF:
        _ACCOUNT_PREF[service] = value or ""


def _claude_account_key(_browser_name: str, cookies: list) -> str:
    return dict(cookies).get("lastActiveOrg", "")


def _codex_account_key(browser_name: str, _cookies: list) -> str:
    return browser_name


def _mask_email(email: str) -> str:
    if not isinstance(email, str) or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def scan_accounts(service: str) -> list:
    """列出本机浏览器里已登录的账号，返回 [{"value", "label", "sources"}]。
    会读取所有浏览器的 cookie（macOS 上首次读某浏览器可能弹钥匙串授权框），
    并为每个账号发一次只读请求取套餐/邮箱（脱敏）做标注——只应由用户主动触发，不要放进定时刷新。"""
    import browser_cookie3
    if service == "claude":
        domain, logged_in, key_fn = ".claude.ai", _claude_logged_in, _claude_account_key
    elif service == "codex":
        domain, logged_in, key_fn = ".chatgpt.com", _chatgpt_logged_in, _codex_account_key
    else:
        return []
    groups: dict = {}
    for name, loader in _browser_loaders(browser_cookie3, "auto"):
        try:
            cookies = _read_cookie_pairs(loader, domain)
        except Exception:
            continue
        if not cookies or not logged_in({n for n, _ in cookies}):
            continue
        key = key_fn(name, cookies)
        if not key:
            continue
        group = groups.setdefault(key, {"value": key, "found": []})
        group["found"].append((name, cookies))
    accounts = []
    for group in groups.values():
        # 同账号多个浏览器：最近有活动的排前面，查套餐/邮箱也用它的登录信息（与实际刷新时选用的一致）
        found = sorted(group["found"], key=lambda nc: -_source_activity(nc[0]))
        group["sources"] = [n for n, _ in found]
        group["cookies"] = found[0][1]
        detail = ""
        try:
            if service == "claude":
                _org, headers = _claude_headers(group["cookies"], "https://claude.ai/settings/billing")
                parts = []
                # 邮箱来自 /api/bootstrap 的 account.email_address（2026-11-19 实测；/api/account 会触发
                # Cloudflare 人机验证）。失败不影响套餐标注，各取各的。
                try:
                    boot = _claude_web_get("/api/bootstrap", headers, CLAUDE_WEB_TIMEOUT_SEC)
                    parts.append(_mask_email(((boot.get("account") or {}).get("email_address"))))
                except Exception:
                    pass
                try:
                    parts.append(_claude_plan_from(_claude_web_get(
                        f"/api/organizations/{group['value']}", headers, CLAUDE_WEB_TIMEOUT_SEC)) or "")
                except Exception:
                    pass
                detail = " · ".join(x for x in parts if x)
            else:
                header = "; ".join(f"{n}={v}" for n, v in group["cookies"])
                import urllib.request
                req = urllib.request.Request("https://chatgpt.com/api/auth/session",
                                             headers=_chatgpt_headers(header))
                with urllib.request.urlopen(req, timeout=CLAUDE_WEB_TIMEOUT_SEC) as r:
                    detail = _mask_email(((json.loads(r.read()).get("user")) or {}).get("email"))
        except Exception:
            detail = ""
        label = " / ".join(group["sources"]) + (f" · {detail}" if detail else "")
        accounts.append({"value": group["value"], "label": label, "sources": group["sources"]})
    return accounts


class ClaudeWebError(Exception):
    """kind: generic | cloudflare | auth | browser_session | timeout。"""
    def __init__(self, message, kind="generic", status=None):
        super().__init__(message)
        self.kind = kind
        self.status = status


def _claude_web_context(referer: str, browser: str = "auto", account: str | None = None) -> tuple[str, dict]:
    try:
        import browser_cookie3
    except ImportError:
        raise ClaudeWebError(t(
            "未安装 browser_cookie3，请先运行: pip install browser-cookie3",
            "未安裝 browser_cookie3，請先執行：pip install browser-cookie3",
            "browser_cookie3 not installed, run: pip install browser-cookie3",
        ))

    prefer = _ACCOUNT_PREF["claude"] if account is None else account
    cookies, errs = _load_browser_cookies(browser_cookie3, ".claude.ai", browser, _claude_logged_in,
                                          prefer=prefer, key_fn=_claude_account_key)

    if not cookies and prefer and browser == "auto":
        raise ClaudeWebError(t(
            "找不到所选的 Claude 账号，请在菜单「Claude 账号」里重新选择，或在对应浏览器重新登录 claude.ai",
            "找不到所選的 Claude 帳號，請在選單「Claude 帳號」裡重新選擇，或在對應瀏覽器重新登入 claude.ai",
            "The selected Claude account was not found. Pick another in the Claude account menu, or sign in to claude.ai in that browser again",
        ), kind="browser_session")

    if not cookies:
        detail = f" ({'; '.join(errs)})" if errs else ""
        hint = t("，请先在浏览器登录 claude.ai", "，請先在瀏覽器登入 claude.ai",
                 ", please log in to claude.ai first")
        if IS_WINDOWS:
            hint += t("（Windows 上 Chrome/Edge 因新版加密保护无法读取 Cookie，请改用 Firefox 登录后重试）",
                      "（Windows 上 Chrome/Edge 因新版加密保護無法讀取 Cookie，請改用 Firefox 登入後重試）",
                      " (on Windows, Chrome/Edge cookies can't be read due to App-Bound Encryption — please log in via Firefox instead)")
        raise ClaudeWebError(t(
            "无法读取浏览器 cookie{detail}{hint}",
            "無法讀取瀏覽器 cookie{detail}{hint}",
            "cannot read browser cookies{detail}{hint}",
            detail=detail, hint=hint,
        ), kind="browser_session")

    return _claude_headers(cookies, referer)


def _claude_headers(cookies: list, referer: str) -> tuple[str, dict]:
    cookie_dict = dict(cookies)
    org_id = cookie_dict.get("lastActiveOrg", "")
    if not org_id:
        raise ClaudeWebError(t(
            "未能从 cookie 读取 org ID，请先在浏览器打开 claude.ai",
            "未能從 cookie 讀取 org ID，請先在瀏覽器開啟 claude.ai",
            "could not read org ID from cookie, please open claude.ai in your browser",
        ), kind="browser_session")

    cookie_header = "; ".join(f"{n}={v}" for n, v in cookies)
    headers = {
        "Cookie": cookie_header,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://claude.ai",
        "Referer": referer,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "User-Agent": _chrome_ua(),
    }
    return org_id, headers


def _resolve_host_with_deadline(host: str, deadline: float) -> str | None:
    """在独立线程里跑 socket.getaddrinfo，用 join(deadline) 强制限时返回 IP。

    macOS 系统 DNS 解析器（mDNSResponder）一旦对某个域名卡住陈旧的失败缓存，
    getaddrinfo 会一直挂到系统内部自己的重试超时（实测约 30 秒），完全无视
    调用方传给 urlopen 的 timeout 参数——必须用独立线程 + join(deadline) 才能
    真正限时退出，让调用方有机会切到 DoH 兜底，而不是干等半分钟
    （具体故障现象见 docs/reference/lessons.md「状态圆点灰色但浏览器访问
    状态页正常」）。超时或解析失败都返回 None；解析线程本身可能仍在后台跑，
    daemon=True 保证不会阻塞进程退出。"""
    result: dict = {}

    def _resolve():
        try:
            result["ip"] = socket.getaddrinfo(host, 443, socket.AF_INET)[0][4][0]
        except Exception:
            pass

    t = threading.Thread(target=_resolve, daemon=True)
    t.start()
    t.join(deadline)
    return result.get("ip")


def _is_ipv4_literal(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        socket.inet_aton(value)
        return True
    except OSError:
        return False


def _resolve_host_via_doh(host: str, timeout: float) -> str | None:
    """通过 Cloudflare DNS-over-HTTPS（字面量 IP 1.1.1.1，不查域名本身，避免
    鸡生蛋问题）解析出一个 A 记录 IP。用作系统解析器卡住/失败时的兜底——这条
    请求直连 IP，不经过系统 getaddrinfo，绕开陈旧失败缓存可能造成的持续失败。
    失败返回 None。"""
    import urllib.request

    req = urllib.request.Request(
        f"https://1.1.1.1/dns-query?name={host}&type=A",
        headers={"Accept": "application/dns-json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception:
        return None
    for ans in data.get("Answer", []):
        if ans.get("type") == 1 and _is_ipv4_literal(ans.get("data")):
            return ans["data"]
    return None


def _fetch_json_via_resolved_ip(url: str, host: str, ip: str, timeout: int) -> dict:
    """直接连到已经解析好的 IP 发起 HTTPS 请求，跳过 urlopen 内部会重新触发的
    系统 DNS 解析。TLS SNI 和 Host 头仍然用原域名——证书按域名校验、边缘节点
    也按域名分发内容，两者都不能传 IP。"""
    import http.client
    import ssl
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query

    ctx = ssl.create_default_context()
    sock = socket.create_connection((ip, 443), timeout=timeout)
    ssock = ctx.wrap_socket(sock, server_hostname=host)
    conn = http.client.HTTPConnection(host, timeout=timeout)
    conn.sock = ssock
    try:
        conn.request("GET", path, headers={
            "Host": host,
            "Accept": "application/json",
            "User-Agent": _chrome_ua(),
        })
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status} fetching {url}")
        return json.loads(body)
    finally:
        conn.close()


def fetch_status_components(url: str, timeout: int = 5) -> list[dict] | None:
    """拉 Statuspage components.json，返回 [{'id','name','status'}] 全量列表。

    解析域名时自带一层自愈：先用限时的系统 DNS 解析（不超过 2.5 秒），卡住或
    失败就自动切换 DNS-over-HTTPS 兜底，而不是把整台机器上系统解析器的陈旧
    失败缓存原样透传成"未知"——用户不需要手动 flush 系统 DNS 缓存也能自动
    恢复（背景见 docs/reference/lessons.md）。超时/网络错误重试一次；两轮都
    失败返回 None——调用方不能拿 None 当"维持上次的值"，必须显式展示"未知"，
    呼应额度数据不能用旧值兜底的同一条原则。"""
    from urllib.parse import urlsplit

    host = urlsplit(url).hostname
    for attempt in range(2):
        ip = _resolve_host_with_deadline(host, 2.5) or _resolve_host_via_doh(host, 3)
        if ip is None:
            if attempt == 0:
                continue
            return None
        try:
            data = _fetch_json_via_resolved_ip(url, host, ip, timeout)
            return [
                {"id": c["id"], "name": c["name"], "status": c["status"]}
                for c in data.get("components", [])
            ]
        except Exception:
            if attempt == 0:
                continue
            return None


def worst_status(components: list[dict], selected_names: list[str]) -> tuple[str, str] | None:
    """从 components 里按 selected_names 过滤，取严重度最差的一项。
    并列时按 selected_names 里的顺序取排在前面的那个。
    没有任何组件命中 selected_names 时返回 None（勾选项在接口里消失了，或列表为空）。"""
    order = {name: i for i, name in enumerate(selected_names)}
    matched = [c for c in components if c["name"] in order]
    if not matched:
        return None
    matched.sort(key=lambda c: (-STATUS_SEVERITY.get(c["status"], 0), order[c["name"]]))
    worst = matched[0]
    return worst["status"], worst["name"]


# ── 邮件通知（状态异常/恢复） ─────────────────────────────────────────────────
# 只支持预置的主流邮箱（按域名匹配 SMTP/IMAP host），不支持自定义 SMTP host——
# 自定义 host 需要额外的端口/加密方式输入项，v1 先覆盖多数用户即可。
MAIL_PROVIDER_PRESETS = {
    "gmail.com":   {"smtp_host": "smtp.gmail.com",    "smtp_port": 465, "imap_host": "imap.gmail.com",        "imap_port": 993},
    "qq.com":      {"smtp_host": "smtp.qq.com",        "smtp_port": 465, "imap_host": "imap.qq.com",           "imap_port": 993},
    "163.com":     {"smtp_host": "smtp.163.com",       "smtp_port": 465, "imap_host": "imap.163.com",          "imap_port": 993},
    "126.com":     {"smtp_host": "smtp.126.com",       "smtp_port": 465, "imap_host": "imap.126.com",          "imap_port": 993},
    "outlook.com": {"smtp_host": "smtp.office365.com", "smtp_port": 587, "imap_host": "outlook.office365.com", "imap_port": 993},
    "hotmail.com": {"smtp_host": "smtp.office365.com", "smtp_port": 587, "imap_host": "outlook.office365.com", "imap_port": 993},
    "live.com":    {"smtp_host": "smtp.office365.com", "smtp_port": 587, "imap_host": "outlook.office365.com", "imap_port": 993},
    "icloud.com":  {"smtp_host": "smtp.mail.me.com",   "smtp_port": 587, "imap_host": "imap.mail.me.com",      "imap_port": 993},
    "me.com":      {"smtp_host": "smtp.mail.me.com",   "smtp_port": 587, "imap_host": "imap.mail.me.com",      "imap_port": 993},
}

MAIL_KEYRING_SERVICE = "ai-limit-mail"

_IMAP_SENT_FOLDER_CANDIDATES = (
    "Sent", "INBOX.Sent", "Sent Items", "Sent Messages",
    "[Gmail]/Sent Mail", "已发送", "已发送邮件",
)


def detect_mail_provider(email_address: str) -> dict | None:
    """按邮箱域名匹配已知主流邮箱服务商的 SMTP/IMAP 配置。未知域名返回 None。纯函数。"""
    if not email_address or "@" not in email_address:
        return None
    domain = email_address.rsplit("@", 1)[-1].strip().lower()
    return MAIL_PROVIDER_PRESETS.get(domain)


def should_notify_status_change(prev_status: str | None, new_status: str) -> bool:
    """只在严重度真正变化时通知：冷启动（prev_status is None，还没有基准值）不发；
    同一严重度内部切换（如 major_outage ↔ critical）不发；严重度有任何变化都发——
    包括异常档之间的好转（如严重中断→部分中断，邮件仍叫"异常"），回到
    operational 才叫"恢复"（2026-10-11 账户所有者确认保留此行为）。纯函数，便于测试。"""
    if prev_status is None or prev_status == new_status:
        return False
    return STATUS_SEVERITY.get(prev_status, 0) != STATUS_SEVERITY.get(new_status, 0)


# ── 模型价格页（models.waitsugar.com）─────────────────────────────────────────
# 菜单栏「模型价格对比」入口用：抓页面每天生成的 models.json，有没看过的新模型就挂红点。
# 页面本身的规则（72 小时过期不展示、已下线整行隐藏）在这里保持一致，见 models-site/index.html。

MODELS_FEED_URL = "https://models.waitsugar.com/models.json"
MODELS_PAGE_URL = "https://models.waitsugar.com/"
MODELS_STALE_HOURS = 72   # 超过这个时长没更新视为不可用，不能拿旧数据判断"有新模型"
MODELS_NEW_DAYS = 7       # first_seen 距今不超过这个天数才算"新模型"


def fetch_models_feed(url: str = MODELS_FEED_URL, timeout: int = 6) -> dict | None:
    """拉 models.json，返回 dict；任何失败返回 None——调用方必须显式展示"不可用"，
    不能沿用上一次的数据（同额度/状态数据不用旧值兜底的原则）。

    生产路径沿用 fetch_status_components 的 DNS 自愈（系统解析卡住就走 DoH）；
    环境变量 AI_LIMIT_MODELS_FEED_OVERRIDE 仅供测试，指向本地文件/服务（file:// 或 http://）。"""
    override = os.environ.get("AI_LIMIT_MODELS_FEED_OVERRIDE")
    if override:
        import urllib.request
        try:
            with urllib.request.urlopen(override, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    from urllib.parse import urlsplit

    host = urlsplit(url).hostname
    for attempt in range(2):
        ip = _resolve_host_with_deadline(host, 2.5) or _resolve_host_via_doh(host, 3)
        if ip is None:
            if attempt == 0:
                continue
            return None
        try:
            data = _fetch_json_via_resolved_ip(url, host, ip, timeout)
            return data if isinstance(data, dict) else None
        except Exception:
            if attempt == 0:
                continue
            return None


def models_feed_usable(feed, now: "datetime.datetime | None" = None) -> bool:
    """结构有效且没过期。过期数据一律当不可用（旧的"新模型"信号只会误导）。"""
    if not isinstance(feed, dict) or not isinstance(feed.get("models"), list):
        return False
    try:
        updated = datetime.datetime.strptime(
            feed.get("updated_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (ValueError, TypeError):
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now - updated) <= datetime.timedelta(hours=MODELS_STALE_HOURS)


def models_to_announce(feed, seen_ids, now: "datetime.datetime | None" = None) -> list[dict]:
    """需要提示用户的新模型：未下线、first_seen 在 MODELS_NEW_DAYS 天内、用户没确认过。
    按 first_seen 新→旧、再按名字排序。feed 不可用时返回空列表。纯函数。"""
    if not models_feed_usable(feed, now):
        return []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    today = now.date()
    seen = set(seen_ids or [])
    out = []
    for m in feed["models"]:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or m["id"] in seen:
            continue
        shutdown = m.get("shutdown")
        if m.get("status") == "retired" or (isinstance(shutdown, str) and shutdown <= today.isoformat()):
            continue  # 已下线的和网页一样不展示，更不该提示"新"
        first = m.get("first_seen")
        try:
            age = (today - datetime.date.fromisoformat(first)).days
        except (ValueError, TypeError):
            continue  # first_seen 为空 = 首次基线批次，不算新
        if 0 <= age <= MODELS_NEW_DAYS:
            out.append(m)
    out.sort(key=lambda m: (m["first_seen"], m.get("name", "")), reverse=True)
    return out


def _mail_tr(lang: str, zh_hans: str, zh_hant: str, en: str, **fmt) -> str:
    """邮件正文的多语言选择，lang 取 App 里用户选的语言（不是 CLI 的 LANG）。
    跟 menubar/ai-limit-app.py 的 _tr() 一样委托给 ai_limit_i18n.tr。"""
    return _i18n.tr(lang, zh_hans, zh_hant, en, **fmt)


# ── 邮件 HTML 卡片 ────────────────────────────────────────────────────────
# 2026-10-11 账户所有者要求把通知邮件做成 strategy-lab（engine/email_cards.py）
# 那样的卡片。只用内联样式（QQ/163 等客户端会剥掉 <style>），纯文本 body 仍
# 作为同一封邮件里的 text/plain 备份。状态色与菜单栏 _STATUS_COLORS 同源
# （Claude Status 色系，AI_CONTEXT 约束 37：红/橙/绿只表示服务状态）；
# usage.py 不能 import ai-limit-app.py（会循环），所以这里留一份。
_MAIL_STATUS_COLORS = {
    "operational": "#76AD2A",
    "under_maintenance": "#2C84DB",
    "degraded_performance": "#FAA72A",
    "partial_outage": "#E86235",
    "major_outage": "#E04343",
    "critical": "#E04343",
}
_MAIL_STATUS_NAMES = {
    "operational": ("正常运行", "正常運作", "Operational"),
    "under_maintenance": ("维护中", "維護中", "Under maintenance"),
    "degraded_performance": ("性能下降", "效能下降", "Degraded performance"),
    "partial_outage": ("部分中断", "部分中斷", "Partial outage"),
    "major_outage": ("严重中断", "嚴重中斷", "Major outage"),
    "critical": ("严重中断", "嚴重中斷", "Major outage"),
}
_MAIL_INK, _MAIL_MUTE, _MAIL_LINE = "#1d1d1f", "#6e6e73", "#e5e5ea"
_MAIL_FONT = "-apple-system,BlinkMacSystemFont,\"PingFang SC\",\"Helvetica Neue\",sans-serif"


def _mail_card_html(*, preheader: str, context: str, title: str,
                    badge: tuple | None = None,
                    hero: tuple[str, str] | None = None,
                    rows=(), note: str = "", footnote_lines=()) -> str:
    """一张卡片：灰字 context、标题（可带状态标签）、可选大号数字、字段清单、
    灰色小字脚注。preheader 是收件箱预览摘要用的隐藏导言——纯文本邮件时
    预览只能截正文前几行（lessons 2026-09-05），HTML 下可以单独指定。
    badge 是 (文字, 颜色) 实心标签，或 (文字, 文字色, 边框色) 线框标签。"""
    e = html.escape
    badge_html = ""
    if badge:
        text, color, *outline = badge
        look = (f"color:{color};border:1px solid {outline[0]}" if outline
                else f"color:#fff;background:{color};border:1px solid {color}")
        badge_html = (f" <span style='font-size:12px;font-weight:600;{look};"
                      f"border-radius:6px;padding:2px 8px;vertical-align:middle;white-space:nowrap'>"
                      f"{e(text)}</span>")
    hero_html = ""
    if hero:
        value, caption = hero
        hero_html = (f"<div style='margin:4px 0 6px'><span style='font-size:13px;color:{_MAIL_MUTE}'>"
                     f"{e(caption)}</span><br><span style='font-size:40px;font-weight:700;"
                     f"color:{_MAIL_INK};letter-spacing:-0.5px'>{e(value)}</span></div>")
    rows_html = "".join(
        f"<tr><td style='padding:8px 12px 8px 0;color:{_MAIL_MUTE};font-size:13px;white-space:nowrap;"
        f"vertical-align:top;border-top:1px solid {_MAIL_LINE}'>{e(label)}</td>"
        f"<td style='padding:8px 0;color:{_MAIL_INK};font-size:14px;text-align:right;"
        f"border-top:1px solid {_MAIL_LINE}'>{e(value)}</td></tr>"
        for label, value in rows)
    table_html = (f"<table style='width:100%;border-collapse:collapse'>{rows_html}</table>"
                  if rows_html else "")
    note_html = (f"<div style='font-size:14px;color:{_MAIL_INK};line-height:1.6;margin:8px 0'>"
                 f"{e(note)}</div>" if note else "")
    foot_html = "".join(
        f"<div style='font-size:11px;color:{_MAIL_MUTE};overflow-wrap:anywhere;margin-top:2px'>"
        f"{e(line)}</div>" for line in footnote_lines)
    return (
        "<html><body style='margin:0;padding:0'>"
        f"<div style='display:none;max-height:0;overflow:hidden;opacity:0;font-size:1px;"
        f"line-height:1px;color:#f5f5f7'>{e(preheader)}{'&#8204;&nbsp;' * 60}</div>"
        f"<div style='background:#f5f5f7;padding:16px 12px;font-family:{_MAIL_FONT}'>"
        "<div style='max-width:560px;margin:0 auto;background:#fff;border-radius:14px;"
        "padding:18px 18px 12px'>"
        f"<div style='font-size:13px;color:{_MAIL_MUTE}'>{e(context)}</div>"
        f"<div style='margin:6px 0 8px;font-size:20px;font-weight:700;color:{_MAIL_INK};"
        f"line-height:1.35'>{e(title)}{badge_html}</div>"
        f"{hero_html}{note_html}{table_html}"
        f"<div style='margin-top:12px'>{foot_html}</div>"
        "</div></div></body></html>"
    )


def _mail_card_context(lang: str) -> str:
    sent = mail_fmt_reset_dt(epoch_to_local(time.time()), lang)
    return _mail_tr(lang, "AI Limit · 发送于 {sent}", "AI Limit · 發送於 {sent}",
                    "AI Limit · sent {sent}", sent=sent)


def build_status_change_mail(service_label: str, status: str, component_name: str,
                              lang: str = "zh-Hans"):
    """生成通知邮件的 subject/body，以及跨设备去重用的 event_id。
    event_id 里的时间桶取 10 分钟粒度：两台机器各自轮询间隔通常是分钟级，这个
    粒度足够把同一次真实状态跳变在两台机器上各自算出的 event_id 对齐成同一个
    值，又不会把相邻但独立的两次真实事件误判成一次。lang 只影响 subject/body
    文案，不影响 event_id——去重要跨设备/跨语言设置都对齐，不能因为两台机器
    UI 语言不同就算出不同的 event_id。纯函数（时间桶依赖 time.time()，但同一
    分钟内多次调用结果稳定，不影响可测性）。"""
    bucket = int(time.time() // 600)
    event_id = f"{service_label}:{status}:{bucket}"
    recovered = STATUS_SEVERITY.get(status, 0) == 0
    verb = (_mail_tr(lang, "恢复", "恢復", "recovered") if recovered
            else _mail_tr(lang, "异常", "異常", "degraded"))
    subject = _mail_tr(
        lang,
        "[AI Limit] {service_label} {component_name} {verb}：{status}",
        "[AI Limit] {service_label} {component_name} {verb}：{status}",
        "[AI Limit] {service_label} {component_name} {verb}: {status}",
        service_label=service_label, component_name=component_name, verb=verb, status=status,
    )
    body = _mail_tr(
        lang,
        "{service_label} 的 {component_name} 状态变为 {status}。\n\n本邮件由 AI Limit 菜单栏 App 自动发送。\n事件标识：{event_id}",
        "{service_label} 的 {component_name} 狀態變為 {status}。\n\n本郵件由 AI Limit 選單列 App 自動發送。\n事件標識：{event_id}",
        "{service_label}'s {component_name} status changed to {status}.\n\nThis email was sent automatically by the AI Limit menu bar app.\nEvent ID: {event_id}",
        service_label=service_label, component_name=component_name, status=status, event_id=event_id,
    )
    status_name = _mail_tr(lang, *_MAIL_STATUS_NAMES.get(status, (status, status, status)))
    labels = _mail_labels(lang)
    html_body = _mail_card_html(
        preheader=f"{component_name} · {status_name}",
        context=_mail_card_context(lang),
        # 标题只写"服务 + 异常/恢复"，具体状态放标签、组件放清单——组件名常常
        # 跟服务名相同（如 Claude Code 的 "Claude Code" 组件），拼进标题会重复。
        title=f"{service_label} {verb}",
        badge=(status_name, _MAIL_STATUS_COLORS.get(status, _MAIL_MUTE)),
        rows=[(_mail_tr(lang, "组件", "元件", "Component"), component_name)],
        footnote_lines=[labels["footer"], f"{labels['event']}{labels['colon']}{event_id}"],
    )
    return subject, body, event_id, html_body


def _mail_keyring():
    """macOS 上直接指定 Keychain 后端，不让 keyring 扫描所有已安装包的 entry_points。

    keyring 默认会遍历 sys.path 里每个 dist-info 找插件，任何一个缺 METADATA 的
    dist-info（打包时从系统 site-packages 带进来的坏 wheel-0.45.1.dist-info 就是）
    都会让它抛 TypeError，授权码被读成空。见 docs/reference/lessons.md 2026-10-04。"""
    import keyring
    if IS_MACOS:
        # 不能先 keyring.get_keyring() 判断：它自己就会触发插件扫描。set_keyring 幂等、开销可忽略。
        from keyring.backends.macOS import Keyring as _MacKeyring
        keyring.set_keyring(_MacKeyring())
    elif IS_WINDOWS:
        from keyring.backends.Windows import WinVaultKeyring
        keyring.set_keyring(WinVaultKeyring())
    return keyring


def mail_get_auth_code_ex(email_address: str) -> tuple[str | None, str | None]:
    """返回 (授权码, 异常类型名)；只记类型名，不记异常文本，避免泄露邮箱/授权码。"""
    try:
        return _mail_keyring().get_password(MAIL_KEYRING_SERVICE, email_address), None
    except Exception as exc:
        return None, type(exc).__name__


def mail_get_auth_code(email_address: str) -> str | None:
    return mail_get_auth_code_ex(email_address)[0]


def mail_set_auth_code(email_address: str, auth_code: str) -> None:
    _mail_keyring().set_password(MAIL_KEYRING_SERVICE, email_address, auth_code)


def mail_delete_auth_code(email_address: str) -> None:
    try:
        _mail_keyring().delete_password(MAIL_KEYRING_SERVICE, email_address)
    except Exception:
        pass


def _mail_call_with_deadline(conn, operation, timeout: int):
    """对已建立的 SMTP/IMAP 连接上的单个操作施加硬截止时间。

    ``socket.create_connection(timeout=...)`` 只限制建连，不能保证 login、LIST、
    SEARCH 或 SMTP DATA 不会永远等服务器响应。超时后从看门狗线程关闭同一条
    socket，使正在阻塞的调用立即出错返回；否则一个卡死的已发送目录查询会把
    菜单栏的整轮刷新永久卡住。
    """
    import socket
    import threading

    timed_out = threading.Event()

    def close_socket():
        timed_out.set()
        sock = getattr(conn, "sock", None)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    timer = threading.Timer(timeout, close_socket)
    timer.daemon = True
    timer.start()
    try:
        result = operation()
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise TimeoutError("mail server operation timed out")
    return result


def send_notification_mail(smtp_cfg: dict, from_addr: str, auth_code: str,
                            to_addr: str, subject: str, body: str, event_id: str,
                            timeout: int = 10, html_body: str | None = None) -> None:
    """通过 SMTP 发送通知邮件。auth_code 是邮箱服务商签发的"授权码"/App 专用密码，
    不是账号登录密码。465 端口走 SMTP_SSL（隐式 TLS），其余端口走 STARTTLS——
    Gmail/QQ/163/126 用前者，Outlook/iCloud 用后者，不能一律假设同一种握手方式。
    自定义头 X-AI-Limit-Event-Id 携带 event_id，供 find_recent_notification() 做
    跨设备去重查找，不依赖解析 subject 文本（本地化/emoji 都可能干扰匹配）。
    失败直接抛异常，调用方决定要不要吞掉。
    html_body 非空时发 multipart/alternative：纯文本 body 在前作备份，HTML
    卡片在后（客户端优先显示最后一个能渲染的版本）。"""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    if html_body:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["X-AI-Limit-Event-Id"] = event_id

    host, port = smtp_cfg["smtp_host"], smtp_cfg["smtp_port"]
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=timeout)
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
        _mail_call_with_deadline(smtp, smtp.starttls, timeout)
    try:
        _mail_call_with_deadline(smtp, lambda: smtp.login(from_addr, auth_code), timeout)
        _mail_call_with_deadline(smtp, lambda: smtp.send_message(msg), timeout)
    finally:
        try:
            _mail_call_with_deadline(smtp, smtp.quit, timeout)
        except Exception:
            # 原始发送异常优先；断开的连接也没有必要为了 QUIT 再卡住。
            pass


def send_test_mail(smtp_cfg: dict, from_addr: str, auth_code: str, to_addr: str,
                    timeout: int = 10, lang: str = "zh-Hans") -> None:
    """配置弹窗里"发送测试邮件"按钮用：验证账号/授权码/SMTP 是否真的能发信。
    失败直接抛异常，不吞——这是用户主动触发的诊断动作，需要看到具体错误原因
    （认证失败/连接超时/…），跟状态变化时的静默尝试（maybe_send_status_change_mail
    失败要吞，不能打断轮询）诉求相反。lang 跟其他通知邮件一样取 App 界面语言
    （2026-10-11 起；之前固定简体+英文双语）。"""
    subject = _mail_tr(lang, "[AI Limit] 测试邮件", "[AI Limit] 測試郵件", "[AI Limit] Test Email")
    ok_line = _mail_tr(
        lang,
        "如果你收到了这封邮件，说明账号、授权码和 SMTP 配置都没问题。",
        "如果你收到了這封郵件，說明帳號、授權碼和 SMTP 設定都沒問題。",
        "If you received this, your account, auth code, and SMTP settings are all correct.",
    )
    body = _mail_tr(
        lang,
        "这是一封测试邮件，用来验证 AI Limit 的邮件通知配置是否正确。\n",
        "這是一封測試郵件，用來驗證 AI Limit 的郵件通知設定是否正確。\n",
        "This is a test email to verify your AI Limit mail notification setup.\n",
    ) + ok_line
    labels = _mail_labels(lang)
    html_body = _mail_card_html(
        preheader=_mail_tr(lang, "账号、授权码和 SMTP 配置都没问题",
                           "帳號、授權碼和 SMTP 設定都沒問題", "Your mail setup works"),
        context=_mail_card_context(lang),
        title=_mail_tr(lang, "测试邮件", "測試郵件", "Test Email"),
        badge=(_mail_tr(lang, "配置正常", "設定正常", "Setup OK"), "#0A7AFF"),
        note=ok_line,
        footnote_lines=[labels["footer"]],
    )
    send_notification_mail(smtp_cfg, from_addr, auth_code, to_addr, subject, body,
                            event_id="test", timeout=timeout, html_body=html_body)


def _imap_find_sent_folder(imap_conn, timeout: int = 10):
    """优先按 IMAP SPECIAL-USE 扩展（RFC 6154）里的 \\Sent 属性精确定位已发送
    文件夹，主流邮箱服务商基本都带这个标记；找不到再退化到按常见命名遍历——
    文件夹名称因服务商/语言而异，不能硬编码一个名字了事。"""
    try:
        typ, data = _mail_call_with_deadline(imap_conn, imap_conn.list, timeout)
        if typ == "OK":
            for line in data or []:
                text = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
                if "\\Sent" in text:
                    name = text.rsplit(' "/" ', 1)[-1].strip().strip('"')
                    if name:
                        return name
    except Exception:
        pass
    for candidate in _IMAP_SENT_FOLDER_CANDIDATES:
        try:
            typ, _data = _mail_call_with_deadline(
                imap_conn, lambda candidate=candidate: imap_conn.select(candidate, readonly=True), timeout)
            if typ == "OK":
                return candidate
        except Exception:
            continue
    return None


def find_recent_notification(imap_cfg: dict, from_addr: str, auth_code: str,
                              event_id: str, timeout: int = 10) -> bool:
    """去重核心：发信前先查这个邮箱账号自己的"已发送"目录里，有没有已经发过
    同一个 event_id 的邮件——两台机器共用同一个邮箱账号，天然是免服务器的
    跨设备协调点，不需要另搭 KV/锁服务。IMAP 查询失败时保守返回 False（宁可
    偶尔重复发一封，也不要因为查询失败就永远不发）。"""
    import imaplib

    try:
        conn = imaplib.IMAP4_SSL(imap_cfg["imap_host"], imap_cfg["imap_port"], timeout=timeout)
    except Exception:
        return False
    try:
        _mail_call_with_deadline(conn, lambda: conn.login(from_addr, auth_code), timeout)
        folder = _imap_find_sent_folder(conn, timeout=timeout)
        if folder is None:
            return False
        typ, _data = _mail_call_with_deadline(
            conn, lambda: conn.select(folder, readonly=True), timeout)
        if typ != "OK":
            return False
        typ, data = _mail_call_with_deadline(
            conn, lambda: conn.search(None, f'HEADER X-AI-Limit-Event-Id "{event_id}"'), timeout)
        if typ != "OK":
            return False
        # 某些 IMAP 服务对自定义 HEADER 搜索会返回宽于条件的候选集；不能把
        # “搜索结果非空”直接当作已发送，否则会把本该投递的提醒静默去重掉。
        # 逐封读取该头并精确比对，搜索条件只用于缩小候选范围。
        message_ids = data[0].split() if data else []
        for message_id in message_ids:
            typ, payload = _mail_call_with_deadline(
                conn,
                lambda message_id=message_id: conn.fetch(
                    message_id, "(BODY.PEEK[HEADER.FIELDS (X-AI-Limit-Event-Id)])"),
                timeout)
            if typ != "OK":
                continue
            for item in payload or []:
                if not isinstance(item, tuple) or not isinstance(item[1], bytes):
                    continue
                header = item[1].decode("utf-8", errors="replace")
                for line in header.splitlines():
                    name, separator, value = line.partition(":")
                    if (separator and name.strip().lower() == "x-ai-limit-event-id"
                            and value.strip() == event_id):
                        return True
        return False
    except Exception:
        return False
    finally:
        try:
            _mail_call_with_deadline(conn, conn.logout, timeout)
        except Exception:
            pass


def maybe_send_status_change_mail(state: dict, service_label: str,
                                   prev_status, new_status: str, component_name: str,
                                   auth_code: str | None = None,
                                   lang: str = "zh-Hans") -> None:
    """后台线程调用的总入口：判断要不要发信、去重查询、发信，全部吞异常——
    状态轮询不能因为邮件功能出错而中断。是否启用由调用方按服务先判断好了
    才会调这里（菜单栏 App 的开关是 mail_notify_claude/mail_notify_codex 两个
    独立字段，这个函数只管账号配置和跳变判断，不认全局开关）。auth_code
    必须由前台用户动作（保存/测试）时预先取到；后台轮询绝不读取 Keychain，
    以免在状态异常时意外弹出系统授权框。lang 是发信这一刻的 App 界面语言
    （由调用方传入，如 self._lang()），只影响邮件文案，不影响去重判定。"""
    from_addr = (state.get("mail_from") or "").strip()
    to_addr = (state.get("mail_to") or "").strip() or from_addr
    if not from_addr or not to_addr:
        return
    if not should_notify_status_change(prev_status, new_status):
        return
    provider = detect_mail_provider(from_addr)
    if provider is None:
        return
    if not auth_code:
        return
    subject, body, event_id, html_body = build_status_change_mail(
        service_label, new_status, component_name, lang=lang)
    try:
        if find_recent_notification(provider, from_addr, auth_code, event_id):
            return
        send_notification_mail(provider, from_addr, auth_code, to_addr, subject, body, event_id,
                               html_body=html_body)
    except Exception:
        pass


_EARLY_REFRESH_FULL_THRESHOLD = 99
# 剩余额度达到这个百分比才算"跳回满格"——真实的重置/充值只会让剩余量精确
# 变成 100%（或因为重置瞬间已经产生了一点新用量而是 99%），不会停在中间值，
# 用这个阈值本身就排除了普通的接口抖动，不需要另外猜"涨了多少算异常"。

_EARLY_REFRESH_RESET_TOLERANCE_SEC = 60
# 判断"重置时间有没有变"的容差：同一个重置时间在两次轮询里可能因为时间戳
# 精度/字符串格式化产生几秒误差，不能要求完全相等。

def _reset_epoch(value) -> float | None:
    """把 resets_at 统一转成 epoch 秒再比较：Claude 侧是 ISO8601 字符串
    （如 "2026-09-03T01:00:00Z"），Codex 侧已经是 epoch 数字，两边格式不同。
    解析失败返回 None。纯函数。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def should_notify_early_refresh(prev_reset_at, prev_left_pct,
                                 new_reset_at, new_left_pct,
                                 now: float | None = None, *,
                                 service: str | None = None) -> bool:
    """原定重置时间未到，剩余额度已回升至接近满格。

    Codex 只用掉 1% 时，也可能提前恢复到 100%。要求此时重置时间同时
    后移作为佐证。额度一直为 100% 时，重置时间也可能随采样漂移。
    """
    if prev_left_pct is None or new_left_pct is None:
        return False
    if new_left_pct < _EARLY_REFRESH_FULL_THRESHOLD:
        return False
    prev_epoch = _reset_epoch(prev_reset_at)
    if prev_epoch is None:
        return False
    now = time.time() if now is None else now
    if now >= prev_epoch:
        return False
    if prev_left_pct < _EARLY_REFRESH_FULL_THRESHOLD:
        return True
    if service == "codex" and prev_left_pct == 99 and new_left_pct == 100:
        new_epoch = _reset_epoch(new_reset_at)
        return new_epoch is not None and new_epoch > prev_epoch
    return False


# 字段标签，排版格式参考 strategy-lab（engine/perpetuals/plan_report.py）
# 交易计划邮件的"超市小票"惯例：固定标签 + 两个空格 + 值，左对齐、每字段
# 单独一行。2026-09-05 账户所有者要求把这里从大段说明文字改成结构化字段——
# 理由同 plan_report.py 的注释：字段化比大段文字更容易一眼扫到关键数值。
def _mail_labels(lang: str) -> dict:
    # 英文标签不补空格对齐——冒号本身就是视觉锚点（"Service: x" / "Left: y"），
    # 补空格再接冒号反而显得怪（"Left   : "）。中文、日文用全角冒号，其余半角。
    return {
        "service": _mail_tr(lang, "服务", "服務", "Service"),
        "left": _mail_tr(lang, "剩余", "剩餘", "Left"),
        "reset": _mail_tr(lang, "重置", "重置", "Reset"),
        "colon": "：" if lang in ("zh-Hans", "zh-Hant", "ja") else ": ",
        "footer": _mail_tr(lang, "本邮件由 AI Limit 菜单栏 App 自动发送。",
                           "本郵件由 AI Limit 選單列 App 自動發送。",
                           "This email was sent automatically by the AI Limit menu bar app."),
        "event": _mail_tr(lang, "事件标识", "事件標識", "Event ID"),
    }


def _mail_field(label: str, colon: str, value: str) -> str:
    # 2026-09-05 账户所有者反馈：字段间只靠空格分隔"感觉不是很专业"。改用冒号
    # （跟正文最后"事件标识：xxx"那行本来就有的写法一致，风格统一）；没选方括号
    # `[重置]`——方括号在中文阅读习惯里更像"标签/分类"，冒号才是"字段：值"这种
    # 键值对最通行的写法，全球邮件/表单里都是这个约定，比方括号更"专业"。
    return f"{label}{colon}{value}"


def build_early_refresh_mail(service_label: str, prev_reset_at, new_reset_at, left_pct,
                              lang: str = "zh-Hans"):
    """生成"7 天额度提前刷新"通知邮件的 subject/body/event_id。

    event_id 直接用 new_reset_at 的 epoch 值当身份证——同一个重置时间只
    通知一次；不像状态变化邮件那样要按时间桶分（那边是"同一严重度随时可能
    再次跳变"，这边一个重置周期只会成立一次）。lang 只影响 subject/body 文案，
    不影响 event_id（理由同 build_status_change_mail）。

    body 走"超市小票"字段排版（见 _mail_labels）：只有服务/剩余/重置
    三个短数值字段，不带任何"建议怎么做"的解读句。2026-09-05 账户所有者
    实测发现分支间的解读语义不对称——"充满但重置时间不变"确实有时限（到点
    会正常重置，值得提示"尽快用掉"），但"提前开启新周期"根本没有时限
    （就是提前拿到一整个正常周期，说"尽快"没有依据）——两个分支复用同一套
    "给建议"的模板，写错了一次就会给出误导性建议。account owner 明确决定
    "只报信息，不做解读"：subject 已经讲清楚"发生了什么"（充满不变/新周期），
    reset 字段值本身也带（不变）/（新周期）后缀，用户看数字自己就能判断
    要不要着急，邮件不再越俎代庖替用户下结论。"""
    new_epoch = _reset_epoch(new_reset_at)
    prev_epoch = _reset_epoch(prev_reset_at)
    same_window = (
        prev_epoch is not None and new_epoch is not None
        and abs(new_epoch - prev_epoch) <= _EARLY_REFRESH_RESET_TOLERANCE_SEC
    )
    reset_str = mail_fmt_reset_dt(epoch_to_local(new_epoch), lang) if new_epoch else "?"
    event_id = f"{service_label}:early_refresh:{new_epoch or 'unknown'}"
    labels = _mail_labels(lang)

    if same_window:
        subject = _mail_tr(
            lang,
            "{service_label} 7天额度提前充满（原定重置时间不变）",
            "{service_label} 7天額度提前充滿（原定重置時間不變）",
            "{service_label} 7-day quota refilled early (reset time unchanged)",
            service_label=service_label,
        )
        # 英文用破折号而不是圆括号接状态词——reset_str 本身已经带一对圆括号
        # （星期几缩写，如"(Thu)"），英文里连续两对圆括号读着别扭，中文全角
        # 括号叠用是常见写法（"（周四）...（不变）"没有这个问题），不用改。
        reset_value = _mail_tr(lang, "{reset_str}（不变）", "{reset_str}（不變）",
                                "{reset_str} — unchanged", reset_str=reset_str)
    else:
        subject = _mail_tr(
            lang,
            "{service_label} 7天额度已提前开启新周期",
            "{service_label} 7天額度已提前開啟新週期",
            "{service_label} 7-day quota started a new cycle early",
            service_label=service_label,
        )
        reset_value = _mail_tr(lang, "{reset_str}（新周期）", "{reset_str}（新週期）",
                                "{reset_str} — new cycle", reset_str=reset_str)

    event_line = f"{labels['event']}{labels['colon']}{event_id}"
    # 不再重复一行"{service} 7天额度提前刷新"当正文标题——subject 本身已经把
    # 这句话讲完了（2026-09-05 账户所有者真机截图指出：正文第一行和邮件标题
    # 内容重复），字段区直接就是正文第一部分。分隔用空行代替分隔线（不用
    # "─"/"-"这类实际字符）：邮箱 App 收件箱列表的预览摘要普遍会把连续空白/
    # 换行折叠掉、直接跳到下一段有实际字符的内容拼接展示（真机验证过：哪怕
    # 分隔线前只隔一个空行，预览照样把分隔线当第二行显示出来）——分隔线本身
    # 是"有字符"的一行，跳不过去；纯空行则会被跳过，不占预览位置。
    lines = [
        _mail_field(labels["reset"], labels["colon"], reset_value),
        _mail_field(labels["left"], labels["colon"], f"{left_pct}%"),
        _mail_field(labels["service"], labels["colon"], service_label),
        "",
        labels["footer"],
        event_line,
    ]
    body = "\n".join(lines)
    # 卡片里"不变/新周期"放进标题旁的蓝色标签（约束 37：蓝色给信息提示，
    # 不用状态色），重置行只留时间本身，避免同一句话出现两遍。
    html_body = _mail_card_html(
        preheader=f"{labels['left']} {left_pct}% · {labels['reset']} {reset_str}",
        context=_mail_card_context(lang),
        title=_mail_tr(lang, "{service_label} 7天额度提前刷新",
                       "{service_label} 7天額度提前刷新",
                       "{service_label} 7-day quota refreshed early", service_label=service_label),
        # "新周期"实心蓝（同菜单里新模型的"新"徽章，都是"新"的意味）、
        # "重置时间不变"灰色线框（中性）——2026-10-11 账户所有者指出两者同为
        # 实心蓝没有区分度；曾提议橙框，但橙色在这里是"部分中断"的状态色。
        badge=((_mail_tr(lang, "重置时间不变", "重置時間不變", "Reset unchanged"), _MAIL_MUTE, "#c7c7cc")
               if same_window else (_mail_tr(lang, "新周期", "新週期", "New cycle"), "#0A7AFF")),
        hero=(f"{left_pct}%", labels["left"]),
        rows=[(labels["reset"], reset_str)],
        footnote_lines=[labels["footer"], event_line],
    )
    return subject, body, event_id, html_body


def maybe_send_early_refresh_mail(state: dict, service_label: str,
                                   prev_reset_at, prev_left_pct,
                                   new_reset_at, new_left_pct,
                                   auth_code: str | None = None,
                                   lang: str = "zh-Hans") -> dict:
    """后台线程调用的总入口，跟 maybe_send_status_change_mail 是同一套模式：
    判断跳变→查账号配置→查授权码→跨设备去重→发信，全部吞异常——状态轮询
    不能因为邮件功能出错而中断。是否启用（mail_notify_{service}_early_refresh）
    由调用方先判断好了才会调这里。lang 含义同 maybe_send_status_change_mail。"""
    from_addr = (state.get("mail_from") or "").strip()
    to_addr = (state.get("mail_to") or "").strip() or from_addr
    if not from_addr or not to_addr:
        return {"outcome": "missing_address"}
    if not should_notify_early_refresh(prev_reset_at, prev_left_pct, new_reset_at, new_left_pct,
                                       service=service_label.casefold()):
        return {"outcome": "not_early_refresh"}
    provider = detect_mail_provider(from_addr)
    if provider is None:
        return {"outcome": "unsupported_provider"}
    if not auth_code:
        return {"outcome": "missing_session_auth_code"}
    subject, body, event_id, html_body = build_early_refresh_mail(
        service_label, prev_reset_at, new_reset_at, new_left_pct, lang=lang)
    try:
        if find_recent_notification(provider, from_addr, auth_code, event_id):
            return {"outcome": "already_sent", "event_id": event_id}
        send_notification_mail(provider, from_addr, auth_code, to_addr, subject, body, event_id,
                               html_body=html_body)
        return {"outcome": "sent", "event_id": event_id}
    except Exception as e:
        # 后台刷新不能被邮件错误中断；调用方会记录不含秘密的失败类别并重试。
        return {"outcome": "failed", "event_id": event_id,
                "error_type": type(e).__name__}


def _claude_web_get(path: str, headers: dict, timeout: int) -> dict:
    import urllib.request
    import urllib.error

    url = f"https://claude.ai{path}"
    req = urllib.request.Request(
        url,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()[:600].decode(errors="replace")
        # Cf-Mitigated: challenge 是 Cloudflare 给拦截/挑战响应打的唯一标记，
        # 不随页面语言或 HTML 改版变化，优先以此判别；body 匹配仅作兜底。
        is_cf = bool(e.headers.get("cf-mitigated"))
        if not is_cf:
            low = raw.lower()
            is_cf = any(m in low for m in (
                "just a moment", "challenge-platform", "/cdn-cgi/", "请验证您是真人"))
        kind = "cloudflare" if is_cf else ("auth" if e.code in (401, 403) else "generic")
        # 记录现场，事后区分根因：瞬时 403 / 真 Cloudflare 挑战 / cookie 残缺
        _diag_log("claude_web_http_error", {
            "path": path,
            "code": e.code,
            "decided_kind": kind,
            "cf_mitigated": e.headers.get("cf-mitigated"),
            "cf_ray": e.headers.get("cf-ray"),
            "server": e.headers.get("server"),
            "body_head": raw[:200],
            **_cookie_summary(headers.get("Cookie", "")),
        })
        if is_cf:
            raise ClaudeWebError(t(
                "claude.ai 触发了 Cloudflare 人机验证，请在浏览器打开 claude.ai 通过验证后重试",
                "claude.ai 觸發了 Cloudflare 人機驗證，請在瀏覽器開啟 claude.ai 通過驗證後重試",
                "claude.ai is showing a Cloudflare human-verification challenge; "
                "open claude.ai in your browser, pass it, then retry",
            ), kind="cloudflare")
        if e.code in (401, 403):
            raise ClaudeWebError(t(
                "claude.ai 登录态已失效，请在浏览器重新登录",
                "claude.ai 登入狀態已失效，請在瀏覽器重新登入",
                "claude.ai session expired, please re-login in your browser",
            ), kind="auth", status=e.code)
        raise ClaudeWebError(f"HTTP {e.code}: {raw[:300]}")
    except Exception as e:
        raise ClaudeWebError(str(e))

    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise ClaudeWebError(f"非 JSON 响应: {body[:300].decode(errors='replace')}")


def live_claude_usage(timeout: int = CLAUDE_WEB_TIMEOUT_SEC,
                      browser: str = "auto", account: str | None = None, *, cookies=None) -> dict:
    """
    通过浏览器 session cookie 调用 claude.ai/api/organizations/{org}/usage。
    返回形如 {"five_hour": {...}, "seven_day": {...}} 的 dict。
    """
    referer = "https://claude.ai/settings/usage"
    org_id, headers = (_claude_headers(cookies, referer) if cookies is not None else
                       _claude_web_context(referer, browser=browser, account=account))
    return _claude_web_get(
        f"/api/organizations/{org_id}/usage",
        headers,
        timeout,
    )


def live_claude_plan(timeout: int = CLAUDE_WEB_TIMEOUT_SEC,
                     browser: str = "auto", account: str | None = None, *, cookies=None) -> str | None:
    """
    读取 Claude 活跃组织能力，映射为用户可见套餐名；没有可靠字段时返回 None。
    """
    referer = "https://claude.ai/settings/billing"
    org_id, headers = (_claude_headers(cookies, referer) if cookies is not None else
                       _claude_web_context(referer, browser=browser, account=account))
    data = _claude_web_get(
        f"/api/organizations/{org_id}",
        headers,
        timeout,
    )
    return _claude_plan_from(data)


def _claude_plan_from(data: dict) -> str | None:
    capabilities = set(data.get("capabilities") or [])
    raven_type = data.get("raven_type")
    if raven_type == "enterprise":
        return "Enterprise"
    if raven_type == "team":
        return "Team"
    if "claude_max" in capabilities:
        return "Max"
    if "claude_pro" in capabilities:
        return "Pro"
    if "raven" in capabilities:
        return "Enterprise"
    if "chat" in capabilities:
        return "Free"
    return None


# ── Claude 解析 ───────────────────────────────────────────────────────────────

def collect_claude(since: datetime.datetime):
    """
    返回 {model: {input, cache_create, cache_read, output, calls, days: set}}
    since 必须是 aware datetime (UTC)
    """
    totals: dict[str, dict] = {}
    since_ts = since.timestamp()
    for jf in sorted(CLAUDE_BASE.rglob("*.jsonl")):
        try:
            if jf.stat().st_mtime < since_ts:
                continue
            _parse_claude_file(jf, since, totals)
        except Exception:
            pass
    return totals


def _parse_claude_file(jf: pathlib.Path, since: datetime.datetime, totals: dict):
    with open(jf, errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "assistant":
                continue
            ts_raw = rec.get("timestamp", "")
            if not ts_raw:
                continue
            t = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if t < since:
                continue
            msg = rec.get("message") or {}
            usage = msg.get("usage") or {}
            model = msg.get("model", "unknown")
            totals.setdefault(model, {
                "input": 0, "cache_create": 0, "cache_read": 0,
                "output": 0, "calls": 0, "days": set(),
            })
            d = totals[model]
            d["input"] += usage.get("input_tokens", 0)
            d["cache_create"] += usage.get("cache_creation_input_tokens", 0)
            d["cache_read"] += usage.get("cache_read_input_tokens", 0)
            d["output"] += usage.get("output_tokens", 0)
            d["calls"] += 1
            d["days"].add(t.astimezone(TZ_LOCAL).date())


# ── CodeX 解析 ────────────────────────────────────────────────────────────────

class CodexRemoteError(Exception):
    pass


def live_codex_rate_limits(timeout: int = REMOTE_TIMEOUT_SEC):
    """
    通过 Codex CLI 自带 app-server 实时读取账户额度。

    返回 (timestamp, normalized_rate_limits_dict)。
    失败时抛 CodexRemoteError，由调用方回退到本地 jsonl 快照。
    """
    if not shutil.which("codex"):
        raise CodexRemoteError("codex command not found")

    try:
        port = find_free_local_port()
        proc = subprocess.Popen(
            ["codex", "app-server", "--listen", f"ws://127.0.0.1:{port}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except OSError as e:
        raise CodexRemoteError(str(e)) from e
    try:
        _wait_codex_app_server(proc, port, timeout)
        result = _read_codex_rate_limits_ws(port, timeout)
        rl = result.get("rateLimits") or {}
        if not rl:
            raise CodexRemoteError("empty rate limits response")
        return datetime.datetime.now(datetime.timezone.utc), _normalize_remote_rate_limits(rl)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def _wait_codex_app_server(proc: subprocess.Popen, port: int, timeout: int):
    deadline = time.monotonic() + timeout
    line_q: "queue.Queue[str]" = queue.Queue()
    lines: list[str] = []

    def _pump_stdout():
        if not proc.stdout:
            return
        for line in iter(proc.stdout.readline, ""):
            line_q.put(line)

    threading.Thread(target=_pump_stdout, daemon=True).start()

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CodexRemoteError("app-server exited: " + "".join(lines[-3:]).strip())
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            pass
        try:
            lines.append(line_q.get_nowait())
        except queue.Empty:
            pass
        time.sleep(0.1)
    raise CodexRemoteError("app-server start timed out")


def _normalize_remote_rate_limits(rl: dict) -> dict:
    def win(w):
        if not w:
            return None
        return {
            "used_percent": w.get("usedPercent", 0),
            "window_minutes": w.get("windowDurationMins"),
            "resets_at": w.get("resetsAt"),
        }

    return {
        "limit_id": rl.get("limitId"),
        "limit_name": rl.get("limitName"),
        "primary": win(rl.get("primary")),
        "secondary": win(rl.get("secondary")),
        "credits": rl.get("credits"),
        "plan_type": rl.get("planType"),
        "rate_limit_reached_type": rl.get("rateLimitReachedType"),
    }


def _read_codex_rate_limits_ws(port: int, timeout: int) -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        _ws_handshake(s, port)
        _ws_send_json(s, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "ai-limit", "title": "ai-limit", "version": "0"},
                "capabilities": {"experimentalApi": True, "requestAttestation": False},
            },
        })
        _ws_send_json(s, {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "account/rateLimits/read",
            "params": None,
        })

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            s.settimeout(max(0.1, deadline - time.monotonic()))
            msg = _ws_recv_json(s)
            if msg.get("id") == 2:
                if "error" in msg:
                    raise CodexRemoteError(str(msg["error"]))
                return msg.get("result") or {}
        raise CodexRemoteError("rate limit response timed out")


def _ws_handshake(s: socket.socket, port: int):
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET / HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    s.sendall(req.encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            break
        resp += chunk
    if b" 101 " not in resp.split(b"\r\n", 1)[0]:
        raise CodexRemoteError("websocket handshake failed")


def _ws_send_json(s: socket.socket, obj: dict):
    payload = json.dumps(obj, separators=(",", ":")).encode()
    key = os.urandom(4)
    n = len(payload)
    if n < 126:
        hdr = bytes([0x81, 0x80 | n])
    elif n < 65536:
        hdr = bytes([0x81, 0x80 | 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", n)
    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    s.sendall(hdr + key + masked)


def _ws_recv_json(s: socket.socket) -> dict:
    opcode, payload = _ws_recv_frame(s)
    if opcode == 8:
        raise CodexRemoteError("websocket closed")
    if opcode != 1:
        return {}
    return json.loads(payload.decode("utf-8"))


def _ws_recv_frame(s: socket.socket):
    h = _recv_exact(s, 2)
    b1, b2 = h
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", _recv_exact(s, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _recv_exact(s, 8))[0]
    key = _recv_exact(s, 4) if (b2 & 0x80) else b""
    payload = _recv_exact(s, n) if n else b""
    if key:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return b1 & 0x0F, payload


def _recv_exact(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise CodexRemoteError("unexpected EOF")
        data += chunk
    return data


class CodexWebError(Exception):
    """kind: generic | browser_session | auth | network | timeout。"""
    def __init__(self, message, kind="generic"):
        super().__init__(message)
        self.kind = kind


class CodexAuthError(CodexWebError):
    """401 / 403：未登录 ChatGPT 或无 Codex 权限（可能未订阅）。
    捕获后应直接跳过所有 fallback，app-server 也会因同样原因失败。"""
    pass


def _load_chatgpt_cookies(browser: str = "auto", account: str | None = None):
    try:
        import browser_cookie3
    except ImportError:
        raise CodexWebError(t(
            "未安装 browser_cookie3，请先运行: pip install browser-cookie3",
            "未安裝 browser_cookie3，請先執行：pip install browser-cookie3",
            "browser_cookie3 not installed, run: pip install browser-cookie3",
        ))
    prefer = _ACCOUNT_PREF["codex"] if account is None else account
    cookies, errs = _load_browser_cookies(browser_cookie3, ".chatgpt.com", browser, _chatgpt_logged_in,
                                          prefer=prefer, key_fn=_codex_account_key)
    if cookies:
        return cookies
    if prefer and browser == "auto":
        raise CodexWebError(t(
            "找不到所选的 Codex 账号，请在菜单「Codex 账号」里重新选择，或在对应浏览器重新登录 chatgpt.com",
            "找不到所選的 Codex 帳號，請在選單「Codex 帳號」裡重新選擇，或在對應瀏覽器重新登入 chatgpt.com",
            "The selected Codex account was not found. Pick another in the Codex account menu, or sign in to chatgpt.com in that browser again",
        ), kind="browser_session")
    detail = f" ({'; '.join(errs)})" if errs else ""
    hint = t("，请先在浏览器登录 chatgpt.com", "，請先在瀏覽器登入 chatgpt.com",
             ", please log in to chatgpt.com in your browser")
    if IS_WINDOWS:
        hint += t("（Windows 上 Chrome/Edge 因新版加密保护无法读取 Cookie，请改用 Firefox 登录后重试）",
                  "（Windows 上 Chrome/Edge 因新版加密保護無法讀取 Cookie，請改用 Firefox 登入後重試）",
                  " (on Windows, Chrome/Edge cookies can't be read due to App-Bound Encryption — please log in via Firefox instead)")
    raise CodexWebError(t(
        "无法读取 chatgpt.com cookie{detail}{hint}",
        "無法讀取 chatgpt.com cookie{detail}{hint}",
        "cannot read chatgpt.com cookies{detail}{hint}",
        detail=detail, hint=hint,
    ), kind="browser_session")


def _chatgpt_headers(cookie_header: str, *, referer: str = "https://chatgpt.com/codex/cloud/settings/analytics", bearer: str = None) -> dict:
    # 包含 Sec-Fetch-* / Accept-Language / Referer，避免 Cloudflare 反爬 403
    h = {
        "Cookie": cookie_header,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": _chrome_ua(),
        "Referer": referer,
        "Origin": "https://chatgpt.com",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    if bearer:
        h["Authorization"] = f"Bearer {bearer}"
    return h


def _get_chatgpt_access_token(cookie_header: str, timeout: int) -> str:
    import urllib.request
    import urllib.error
    req = urllib.request.Request(
        "https://chatgpt.com/api/auth/session",
        headers=_chatgpt_headers(cookie_header),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise CodexWebError(f"session HTTP {e.code}")
    except (TimeoutError, socket.timeout) as e:
        raise CodexWebError(f"session: {e}", kind="timeout")
    except Exception as e:
        raise CodexWebError(f"session: {e}", kind="network")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise CodexWebError("session: non-JSON response")
    token = data.get("accessToken")
    if not token:
        raise CodexWebError(t(
            "请先在浏览器登录 chatgpt.com",
            "請先在瀏覽器登入 chatgpt.com",
            "please log in to chatgpt.com in your browser",
        ), kind="auth")
    return token


def _normalize_web_rate_limits(data: dict) -> dict:
    rl = data.get("rate_limit") or {}

    def win(w):
        if not w:
            return None
        wsec = w.get("limit_window_seconds")
        return {
            "used_percent": w.get("used_percent", 0),
            "window_minutes": wsec // 60 if wsec else None,
            "resets_at": w.get("reset_at"),
        }

    plan = data.get("plan_type")
    return {
        "limit_id": None,
        "limit_name": None,
        "primary": win(rl.get("primary_window")),
        "secondary": win(rl.get("secondary_window")),
        "credits": data.get("credits"),
        "plan_type": plan,
        "rate_limit_reached_type": (rl or {}).get("rate_limit_reached_type"),
    }


def live_codex_web_usage(timeout: int = CLAUDE_WEB_TIMEOUT_SEC, browser: str = "auto", account: str | None = None, *, cookies=None):
    """
    通过浏览器 cookie 读取 chatgpt.com 的 Codex usage 接口。

    返回 (timestamp, normalized_rate_limits_dict)。

    与 app-server 不同，此端点为只读分析接口，不会触发新的 5 小时窗口；
    且数据覆盖 Cloud + CLI 真实合并用量。失败抛 CodexWebError。
    """
    import urllib.request
    import urllib.error
    if cookies is None:
        cookies = _load_chatgpt_cookies(browser=browser, account=account)
    cookie_header = "; ".join(f"{n}={v}" for n, v in cookies)
    token = _get_chatgpt_access_token(cookie_header, timeout)
    req = urllib.request.Request(
        "https://chatgpt.com/backend-api/codex/usage",
        headers=_chatgpt_headers(cookie_header, bearer=token),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise CodexAuthError(
                t(
                    "HTTP {code}：未登录 ChatGPT 或无 Codex 权限（可能未订阅，或需重新登录）",
                    "HTTP {code}：未登入 ChatGPT 或無 Codex 權限（可能未訂閱，或需重新登入）",
                    "HTTP {code}: not signed in to ChatGPT or no Codex access (subscription may be required)",
                    code=e.code,
                )
            )
        raise CodexWebError(f"HTTP {e.code}")
    except (TimeoutError, socket.timeout) as e:
        raise CodexWebError(str(e), kind="timeout")
    except Exception as e:
        raise CodexWebError(str(e), kind="network")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise CodexWebError("non-JSON response")
    return datetime.datetime.now(datetime.timezone.utc), _normalize_web_rate_limits(data)


def _load_window_cache():
    """读取上次 live 查询缓存的窗口到期时间（Unix 秒），失败返回 None"""
    try:
        return float(_CODEX_WINDOW_CACHE.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return None


def _save_window_cache(resets_at_unix):
    """缓存最新的窗口到期时间"""
    try:
        _CODEX_WINDOW_CACHE.write_text(str(resets_at_unix))
    except OSError:
        pass


def _prompt_app_server_confirm() -> bool:
    """交互式询问是否允许 app-server 查询触发新的 5h 窗口。

    仅在 TTY 环境调用；返回 True 表示用户同意继续。
    """
    msg = t(
        "Web 查询失败，且当前窗口未激活。\n"
        "继续调用 app-server 会触发新的 Codex 5 小时冷却窗口。\n"
        "确认继续？[y/N]: ",
        "Web 查詢失敗，且目前窗口未啟用。\n"
        "繼續呼叫 app-server 會觸發新的 Codex 5 小時冷卻窗口。\n"
        "確認繼續？[y/N]: ",
        "Web fetch failed and no active window cached.\n"
        "Calling app-server will trigger a new Codex 5-hour cooldown.\n"
        "Continue? [y/N]: ",
    )
    try:
        ans = input(msg).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans in ("y", "yes")


def current_codex_rate_limits():
    """返回 (timestamp, rate_limits_dict, source_label, fallback_reason)

    数据源优先级：
      1. chatgpt.com web 接口（只读，不触发窗口；覆盖 Cloud + CLI 合并用量）
      2. app-server live（条件守卫：cached_expiry > now 时安全直调；
         否则在 TTY 下二次询问，非 TTY 直接跳过，避免误触发新 5h 窗口）
      3. 本地快照（~/.codex/sessions/）
    """
    reasons = []
    selected_account = _ACCOUNT_PREF["codex"]

    # 1. web 优先：不触发窗口，安全
    try:
        ts, rl = live_codex_web_usage()
        resets_at = (rl.get("primary") or {}).get("resets_at")
        if resets_at and not selected_account:
            _save_window_cache(float(resets_at))
        return ts, rl, "web", None
    except CodexAuthError as e:
        # 认证/权限错误：app-server 也会因同样原因失败，直接跳过所有 fallback
        return None, None, "no_access", str(e)
    except CodexWebError as e:
        reasons.append(f"web: {e}")
    except Exception as e:
        reasons.append(f"web: {e.__class__.__name__}: {e}")

    if selected_account:
        # The local CLI session and its cached window are not tied to this browser account.
        return None, None, "selected_account", reasons[0]

    # 2. app-server：仅在安全条件下调用
    cached_expiry = _load_window_cache()
    now_unix = datetime.datetime.now(datetime.timezone.utc).timestamp()
    window_active = cached_expiry is not None and cached_expiry > now_unix

    if window_active:
        allow_app_server = True
    elif sys.stdin.isatty() and sys.stdout.isatty():
        allow_app_server = _prompt_app_server_confirm()
        if not allow_app_server:
            reasons.append("app-server: user_declined")
    else:
        allow_app_server = False
        reasons.append("app-server: non_tty_skip")

    if allow_app_server:
        try:
            ts, rl = live_codex_rate_limits()
            resets_at = (rl.get("primary") or {}).get("resets_at")
            if resets_at:
                _save_window_cache(float(resets_at))
            return ts, rl, "live", None
        except (CodexRemoteError, OSError, subprocess.SubprocessError) as e:
            reasons.append(f"app-server: {e or e.__class__.__name__}")
        except Exception as e:
            reasons.append(f"app-server: {e.__class__.__name__}: {e}")

    # 3. 本地快照兜底
    ts, rl = latest_codex_rate_limits()
    return ts, rl, "snapshot", " → ".join(reasons) if reasons else None


def latest_codex_rate_limits():
    """返回 (timestamp, rate_limits_dict) 或 (None, None)"""
    latest_ts = None
    latest_rl = None
    for jf in sorted(CODEX_BASE.rglob("*.jsonl")):
        try:
            ts, rl = _scan_codex_file(jf)
        except Exception:
            continue
        if rl and (latest_ts is None or ts > latest_ts):
            latest_ts = ts
            latest_rl = rl
    return latest_ts, latest_rl


def _scan_codex_file(jf: pathlib.Path):
    best_ts = None
    best_rl = None
    with open(jf, errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "event_msg":
                continue
            payload = rec.get("payload") or {}
            if payload.get("type") != "token_count":
                continue
            rl = payload.get("rate_limits")
            if not rl:
                continue
            ts = datetime.datetime.fromisoformat(
                rec["timestamp"].replace("Z", "+00:00")
            )
            if best_ts is None or ts > best_ts:
                best_ts = ts
                best_rl = rl
    return best_ts, best_rl


def collect_codex_tokens(since: datetime.datetime):
    """返回 {date: {input, output, calls}} 按日汇总"""
    by_day: dict = {}
    for jf in sorted(CODEX_BASE.rglob("*.jsonl")):
        try:
            _parse_codex_file(jf, since, by_day)
        except Exception:
            pass
    return by_day


def _parse_codex_file(jf: pathlib.Path, since: datetime.datetime, by_day: dict):
    session_last: dict[str, dict] = {}  # turn_id → last token_count
    with open(jf, errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "event_msg":
                continue
            payload = rec.get("payload") or {}
            if payload.get("type") != "token_count":
                continue
            ts = datetime.datetime.fromisoformat(
                rec["timestamp"].replace("Z", "+00:00")
            )
            if ts < since:
                continue
            info = payload.get("info") or {}
            last_usage = info.get("last_token_usage") or {}
            day = ts.astimezone(TZ_LOCAL).date()
            by_day.setdefault(day, {"input": 0, "output": 0, "calls": 0})
            by_day[day]["input"] += last_usage.get("input_tokens", 0)
            by_day[day]["output"] += last_usage.get("output_tokens", 0)
            by_day[day]["calls"] += 1


# ── 渲染 ─────────────────────────────────────────────────────────────────────

SEP = "─" * 52


def render_claude(totals: dict, since: datetime.datetime, days_count: int,
                  web_data: dict = None, web_error: str = None, detail: bool = False,
                  *, show_without_logs: bool = False):
    title = "Claude Code"
    print(f"\n{_DIM}{SEP}{_RST}")
    print(f"{_BOLD}{title.center(52)}{_RST}")
    print()
    since_local = since.astimezone(TZ_LOCAL)
    print(f"  {_DIM}{t('统计自', '統計自', 'Since')}: {fmt_dt(since_local)}  ({t('近 {days_count} 天', '近 {days_count} 天', 'last {days_count} days', days_count=days_count)}){_RST}")

    if not totals:
        print(t("  （该时间段无记录）", "  （該時間段無記錄）", "  (no records in this period)"))
        if not show_without_logs:
            return

    active = {m: d for m, d in totals.items() if m != "<synthetic>"}
    grand_out = sum(d["output"] for d in active.values())
    grand_in_net = sum(d["input"] + d["cache_create"] for d in active.values())
    show_ratio = len(active) > 1 and grand_out > 0

    if detail:
        for model in sorted(active.keys()):
            d = active[model]
            total_in = d["input"] + d["cache_create"] + d["cache_read"]
            cache_pct = d["cache_read"] / total_in * 100 if total_in else 0
            if show_ratio:
                pct = d["output"] / grand_out * 100
                pct_s = '<1%' if pct < 1 else f'{pct:.0f}%'
                ratio_str = t("  (占总输出 {pct_s})", "  (佔總輸出 {pct_s})", "  ({pct_s} of total output)", pct_s=pct_s)
            else:
                ratio_str = ""
            print(f"  {model}")
            print(f"    {t('调用次数', '調用次數', 'Calls')}: {d['calls']:,}")
            print(f"    {t('输入合计', '輸入合計', 'Input')}: {fmt_tokens(total_in):>8}  ({t('缓存命中 {cache_pct:.0f}%', '快取命中 {cache_pct:.0f}%', 'cache hit {cache_pct:.0f}%', cache_pct=cache_pct)})")
            print(f"    {t('输出合计', '輸出合計', 'Output')}: {fmt_tokens(d['output']):>8}{ratio_str}")
            actual_days = len(d["days"])
            if actual_days > 0:
                rate = d["output"] / actual_days
                print(f"    {t('日均输出', '日均輸出', 'Daily avg')}: {fmt_tokens(int(rate)):>8}  ({t('共 {actual_days} 天有记录', '共 {actual_days} 天有記錄', '{actual_days} days recorded', actual_days=actual_days)})")
            print()

    print(f"  {t('总输出', '總輸出', 'Total output')}: {_BOLD}{fmt_tokens(grand_out)}{_RST}  |  {t('净输入(非缓存)', '淨輸入(非快取)', 'Net input (non-cache)')}: {_BOLD}{fmt_tokens(grand_in_net)}{_RST}")
    if detail and show_ratio:
        print(f"\n  {_BOLD}{t('输出占比', '輸出佔比', 'Output share')}{_RST}")
        name_w = max(len(m.replace("claude-", "")) for m in active)
        for m in sorted(active.keys(), key=lambda x: active[x]["output"], reverse=True):
            pct = active[m]["output"] / grand_out * 100
            pct_str = "<1%" if pct < 1 else f"{pct:.0f}%"
            short = m.replace("claude-", "")
            print(f"  {short:<{name_w}}  {_bold_bar(pct)}  {pct_str}")
    if web_data is not None:
        five_h = web_data.get("five_hour") or {}
        seven_d = web_data.get("seven_day") or {}
        if five_h or seven_d:
            print(f"\n  {_BOLD}{t('实时额度', '實時額度', 'Live quota')}{_RST}  {_DIM}{t('(与 --days 统计范围无关)', '(與 --days 統計範圍無關)', '(independent of --days range)')}{_RST}")
            print(f"  {_DIM}{t('数据来源', '資料來源', 'Source')}: claude.ai usage API  ({t('浏览器登录态', '瀏覽器登入狀態', 'browser session')}){_RST}")
            print()
            for win_key, label, win in [
                ("5h", t("5小时滚动窗", "5小時滾動窗", "5-hour window"), five_h),
                ("7d", t("7天滚动窗  ", "7天滾動窗  ", "7-day window "), seven_d),
            ]:
                if not win:
                    continue
                used = float(win.get("utilization", 0))
                remaining = remaining_percent(used)
                r_str = f"{_bc(remaining)}{_BOLD}{remaining:.0f}%{_RST}"
                print(f"  {label}  {_colored_bar(remaining)}  {t('剩余 {r_str}  {_DIM}(已用 {used:.0f}%){_RST}', '剩餘 {r_str}  {_DIM}(已用 {used:.0f}%){_RST}', 'left {r_str}  {_DIM}(used {used:.0f}%){_RST}', r_str=r_str, _DIM=_DIM, used=used, _RST=_RST)}")
                resets_at = win.get("resets_at")
                reset_dt = None
                if resets_at:
                    try:
                        reset_dt = datetime.datetime.fromisoformat(resets_at).astimezone(TZ_LOCAL)
                        print(f"  {_DIM}{t('重置时间', '重置時間', 'Resets at')}: {fmt_reset_dt(reset_dt)}{_RST}")
                    except Exception:
                        pass
                printed_estimate = False
                if win_key == "7d" and used and reset_dt:
                    window_min = 7 * 24 * 60
                    elapsed = (datetime.timedelta(minutes=window_min)
                               - (reset_dt - datetime.datetime.now(TZ_LOCAL)))
                    if elapsed.total_seconds() > 0:
                        rate = used / (elapsed.total_seconds() / 3600)
                        if rate > 0:
                            hours_left = remaining / rate
                            print(f"\n  📊 {_DIM}{t('按当前速率 ({rate:.1f}%/小时)，剩余 {remaining:.0f}% 约可用', '按目前速率 ({rate:.1f}%/小時)，剩餘 {remaining:.0f}% 約可用', 'At current rate ({rate:.1f}%/hr), {remaining:.0f}% left ≈', rate=rate, remaining=remaining)}{_RST} {_BOLD}{hours_left:.0f} {t('小时', '小時', 'hrs')}{_RST}")
                            printed_estimate = True
                if not printed_estimate:
                    print()
        else:
            print(f"\n  {t('claude.ai usage 原始响应', 'claude.ai usage 原始回應', 'claude.ai usage raw response')}: {json.dumps(web_data, ensure_ascii=False)[:400]}")
            print(f"  →  {CLAUDE_USAGE_URL}  ({t('Cmd+双击打开', 'Cmd+雙擊開啟', 'Cmd+double-click to open')})")
    elif web_error:
        print(f"\n  {t('实时额度  (与 --days 统计范围无关)', '實時額度  (與 --days 統計範圍無關)', 'Live quota  (independent of --days range)')}")
        print(f"  ⚠️  {t('读取失败', '讀取失敗', 'Failed to fetch')}: {fmt_error(web_error)}")
        print(f"  →  {CLAUDE_USAGE_URL}  ({t('Cmd+双击打开', 'Cmd+雙擊開啟', 'Cmd+double-click to open')})")
    else:
        print(f"\n  ⚠️  {t('Claude 周额度百分比本地不可得', 'Claude 週額度百分比本地不可得', 'Claude quota unavailable locally')}  →  {CLAUDE_USAGE_URL}  ({t('Cmd+双击打开', 'Cmd+雙擊開啟', 'Cmd+double-click to open')})")


def _rolling_window_label(window_minutes):
    """按窗口实际分钟数生成"N 小时滚动窗"/"N 天滚动窗"文案。

    不能假设 Codex 固定是 5h+7d 两档：2026-07-13 起 OpenAI 后端把 5 小时窗口
    并入了周窗口，primary_window 的 limit_window_seconds 变成了 604800（7 天），
    但字段位置仍叫 primary——必须按实际时长算标签，不能按字段名硬编码。
    """
    if not window_minutes:
        return t("额度窗口  ", "額度窗口  ", "quota window ")
    hours = window_minutes / 60
    if hours < 24:
        n = round(hours) or 1
        return t("{n}小时滚动窗", "{n}小時滾動窗", "{n}-hour window", n=n)
    days = round(hours / 24)
    return t("{days}天滚动窗  ", "{days}天滾動窗  ", "{days}-day window ", days=days)


def _classify_codex_windows(rl):
    """把 primary/secondary 两个 JSON 字段位置的窗口，按实际时长分成
    "短窗口档"（约 5 小时一档）和"长窗口档"（约 7 天/更长一档），返回 (short, long)。

    不能假设字段位置固定对应哪个时长：2026-07-13 OpenAI 临时移除 Codex 的 5 小时
    限额后，唯一剩下的窗口出现在 primary_window 字段，但实际时长是 7 天——必须按
    window_minutes 分类，不能按 JSON 字段名。官方说明是"temporarily"，5 小时档
    随时可能恢复，所以两档都要固定展示（缺数据显示 "?"），不能因为这次没数据就把
    整行隐藏掉，否则每次 OpenAI 开关这个限额，菜单栏布局就跟着忽隐忽现。
    """
    short = long = None
    for w in (rl.get("primary"), rl.get("secondary")):
        if not w:
            continue
        mins = w.get("window_minutes")
        if not mins:
            continue
        if mins <= 360:   # ≤6 小时归"短窗口"档
            short = w
        else:
            long = w
    return short, long


def _print_codex_window_row(label, window, *, source, data_age_min, now_local, missing_note):
    """打印一档 Codex 额度窗口；window=None 时打印占位行（标签 + "?"）而不是
    直接跳过——见 _classify_codex_windows 的 docstring，缺数据可能只是临时的。"""
    if window is None:
        print(f"  {label}  {_colored_bar(0)}  {t('剩余 ?  {_DIM}({missing_note}){_RST}', '剩餘 ?  {_DIM}({missing_note}){_RST}', 'left ?  {_DIM}({missing_note}){_RST}', _DIM=_DIM, missing_note=missing_note, _RST=_RST)}")
        return False
    pct = window.get("used_percent", 0)
    remaining = remaining_percent(pct)
    reset = epoch_to_local(window["resets_at"]) if window.get("resets_at") else None
    win_min = window.get("window_minutes") or 300
    stale = source == "snapshot" and data_age_min > win_min
    if stale:
        if reset and now_local >= reset:
            full_str = f"{_OK}{_BOLD}100%{_RST}"
            print(f"  {label}  {_colored_bar(100)}  {t('剩余 {full_str}  {_DIM}(推断：CLI 无新记录，可能漏检 Cloud){_RST}', '剩餘 {full_str}  {_DIM}(推斷：CLI 無新記錄，可能漏檢 Cloud){_RST}', 'left {full_str}  {_DIM}(inferred: no new CLI usage; Cloud may be missed){_RST}', full_str=full_str, _DIM=_DIM, _RST=_RST)}")
            print(f"  {_DIM}{t('重置时间', '重置時間', 'Reset at')}: {fmt_reset_dt(reset)}{_RST}")
        elif reset:
            print(f"  {label}  {_DIM}{t('快照已过期，预计 {reset_text} 后恢复', '快照已過期，預計 {reset_text} 後恢復', 'snapshot expired, expected reset at {reset_text}', reset_text=fmt_reset_dt(reset))}{_RST}")
        else:
            age_h = data_age_min / 60
            print(f"  {label}  {_DIM}{t('快照已过期 ({age_h:.0f}h 前)', '快照已過期 ({age_h:.0f}h 前)', 'snapshot expired ({age_h:.0f}h ago)', age_h=age_h)}{_RST}  →  {CODEX_USAGE_URL}")
    else:
        r_str = f"{_bc(remaining)}{_BOLD}{remaining:.0f}%{_RST}"
        print(f"  {label}  {_colored_bar(remaining)}  {t('剩余 {r_str}  {_DIM}(已用 {pct:.0f}%){_RST}', '剩餘 {r_str}  {_DIM}(已用 {pct:.0f}%){_RST}', 'left {r_str}  {_DIM}(used {pct:.0f}%){_RST}', r_str=r_str, _DIM=_DIM, pct=pct, _RST=_RST)}")
        if reset:
            print(f"  {_DIM}{t('重置时间', '重置時間', 'Resets at')}: {fmt_reset_dt(reset)}{_RST}")
    return stale


def render_codex(since: datetime.datetime) -> bool:
    title = "CodeX (OpenAI GPT-5)"
    print(f"\n{_DIM}{SEP}{_RST}")
    print(f"{_BOLD}{title.center(52)}{_RST}")
    print()

    ts, rl, source, fallback_reason = current_codex_rate_limits()
    if not rl:
        if source == "no_access":
            print(f"  {_WRN}{t('未检测到 Codex 权限', '未偵測到 Codex 權限', 'No Codex access detected')}{_RST}")
            print(f"  {_DIM}{fallback_reason}{_RST}")
        else:
            if fallback_reason:
                print(f"  {t('实时读取失败', '實時讀取失敗', 'Live fetch failed')}: {fmt_error(fallback_reason)}")
            print(t("  （未找到 CodeX 数据）", "  （未找到 CodeX 資料）", "  (no CodeX data found)"))
        return False

    now_local = datetime.datetime.now(TZ_LOCAL)
    ts_local = ts.astimezone(TZ_LOCAL)

    source_labels = {
        "live": t("实时", "實時", "live"),
        "web": t("实时(网页)", "實時(網頁)", "live (web)"),
        "snapshot": t("本地快照", "本地快照", "snapshot"),
    }
    source_details = {
        "live": "codex app-server WebSocket",
        "web": t("chatgpt.com usage API  (浏览器登录态)", "chatgpt.com usage API  (瀏覽器登入狀態)",
                 "chatgpt.com usage API  (browser session)"),
        "snapshot": t("本地快照", "本地快照", "local snapshot") + " (~/.codex/sessions/)",
    }
    print(f"  {_DIM}{t('数据时间', '資料時間', 'Data time')}: {fmt_dt(ts_local)}  ({source_labels[source]}){_RST}")
    print(f"  {_DIM}{t('数据来源', '資料來源', 'Source')}: {source_details[source]}{_RST}")
    if fallback_reason and source == "snapshot":
        print(f"  {t('实时读取失败', '實時讀取失敗', 'Live fetch failed')}: {fmt_error(fallback_reason)}")
    plan = rl.get("plan_type") or "?"
    print(f"  {t('套餐', '套餐', 'Plan')}: {_BOLD}{fmt_plan(plan)}{_RST}")
    print()

    data_age_min = (now_local - ts_local).total_seconds() / 60

    # 按实际 window_minutes 把窗口分到"短档"（约 5 小时）/"长档"（约 7 天）；
    # 两档都固定打印，缺数据显示 "?"（见 _classify_codex_windows 的 why）。
    short_win, long_win = _classify_codex_windows(rl)

    short_label = _rolling_window_label(short_win["window_minutes"]) if short_win else t("5小时滚动窗", "5小時滾動窗", "5-hour window")
    _print_codex_window_row(
        short_label, short_win,
        source=source, data_age_min=data_age_min, now_local=now_local,
        missing_note=t("OpenAI 当前临时移除该档限额，预计后续恢复",
                       "OpenAI 目前暫時移除該檔限額，預計後續恢復",
                       "OpenAI has temporarily removed this tier, expected to return"),
    )
    print()

    long_label = _rolling_window_label(long_win["window_minutes"]) if long_win else t("7天滚动窗  ", "7天滾動窗  ", "7-day window ")
    _print_codex_window_row(
        long_label, long_win,
        source=source, data_age_min=data_age_min, now_local=now_local,
        missing_note=t("本次未返回该档数据", "本次未返回該檔資料", "not returned this time"),
    )
    w_pct = long_win.get("used_percent", 0) if long_win else None
    w_reset = epoch_to_local(long_win["resets_at"]) if long_win and long_win.get("resets_at") else None
    w_min = (long_win.get("window_minutes") if long_win else None) or 10080

    # remaining quota estimate
    if long_win is not None and w_pct and w_reset:
        remaining_pct = 100 - w_pct
        elapsed_since_reset = (
            datetime.timedelta(minutes=w_min)
            - (w_reset - datetime.datetime.now(TZ_LOCAL))
        )
        if elapsed_since_reset.total_seconds() > 0:
            rate_per_hour = w_pct / (elapsed_since_reset.total_seconds() / 3600)
            if rate_per_hour > 0:
                hours_left = remaining_pct / rate_per_hour
                print(f"\n  📊 {_DIM}{t('按当前速率 ({rate_per_hour:.1f}%/小时)，剩余 {remaining_pct:.0f}% 约可用', '按目前速率 ({rate_per_hour:.1f}%/小時)，剩餘 {remaining_pct:.0f}% 約可用', 'At current rate ({rate_per_hour:.1f}%/hr), {remaining_pct:.0f}% left ≈', rate_per_hour=rate_per_hour, remaining_pct=remaining_pct)}{_RST} {_BOLD}{hours_left:.0f} {t('小时', '小時', 'hrs')}{_RST}")
    return True


def render_summary():
    print(f"\n{_DIM}{SEP}{_RST}\n")


def _fmt_history_service(data: dict | None) -> str:
    if not data:
        return "-"
    if "error" in data:
        return f"⚠️ {data.get('error')}"
    h5 = data.get("5h_left")
    d7 = data.get("7d_left")
    h5_reset = data.get("5h_reset")
    d7_reset = data.get("7d_reset")
    parts = []
    if h5 is not None:
        reset = f" ↻ {_fmt_history_reset(h5_reset)}" if h5_reset else ""
        parts.append(f"5h {h5}%{reset}")
    if d7 is not None:
        reset = f" ↻ {_fmt_history_reset(d7_reset)}" if d7_reset else ""
        parts.append(f"7d {d7}%{reset}")
    return " | ".join(parts) if parts else "-"


def _fmt_history_reset(value) -> str:
    if value is None:
        return "?"
    try:
        if isinstance(value, (int, float)):
            dt = epoch_to_local(int(value))
        elif isinstance(value, str) and value.isdigit():
            dt = epoch_to_local(int(value))
        else:
            dt = datetime.datetime.fromisoformat(str(value)).astimezone(TZ_LOCAL)
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return "?"


def render_menubar_history(minutes: int = 120):
    cutoff = datetime.datetime.now(TZ_LOCAL).timestamp() - minutes * 60
    rows = []
    try:
        for line in _MENUBAR_HISTORY_PATH.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if float(rec.get("epoch", 0)) >= cutoff:
                rows.append(rec)
    except FileNotFoundError:
        print(t(
            "未找到菜单栏历史：{_MENUBAR_HISTORY_PATH}",
            "未找到選單列歷史記錄：{_MENUBAR_HISTORY_PATH}",
            "Menubar history not found: {_MENUBAR_HISTORY_PATH}",
            _MENUBAR_HISTORY_PATH=_MENUBAR_HISTORY_PATH,
        ))
        return

    if not rows:
        print(t("最近没有菜单栏历史采样。", "最近沒有選單列歷史記錄。", "No recent menubar history samples."))
        return

    print(f"\n{_BOLD}{t('菜单栏历史采样', '選單列歷史記錄', 'Menubar history')}{_RST}")
    print(f"{_DIM}{_MENUBAR_HISTORY_PATH}{_RST}")
    print()
    for rec in rows:
        ts = rec.get("ts", "?")
        try:
            ts = datetime.datetime.fromisoformat(str(ts)).astimezone(TZ_LOCAL).strftime("%m-%d %H:%M:%S")
        except Exception:
            pass
        claude = _fmt_history_service(rec.get("claude"))
        codex = _fmt_history_service(rec.get("codex"))
        print(f"{ts}  Claude: {claude}  |  CodeX: {codex}")
    print()


# ── 主入口 ────────────────────────────────────────────────────────────────────

def _cli_error(message):
    print(message, file=sys.stderr)
    return 1


def _cli_accounts(args):
    try:
        accounts = scan_accounts(args.service)
    except ImportError:
        return _cli_error(t("未安装 browser_cookie3，请先运行: pip install browser-cookie3",
                            "未安裝 browser_cookie3，請先執行：pip install browser-cookie3",
                            "browser_cookie3 not installed, run: pip install browser-cookie3"))
    for account in accounts:
        print(f"{account['value']}\t{account['label']}")
    if not accounts:
        print(t("未找到已登录的账号。", "找不到已登入的帳號。", "No signed-in accounts found."))
    return 0


def _cli_models(args):
    feed = fetch_models_feed()
    if not models_feed_usable(feed):
        return _cli_error(t("最新模型价格暂不可用。", "最新模型價格暫不可用。",
                            "Latest model prices unavailable."))
    query = args.query.casefold()
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    matches = []
    for model in feed["models"]:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        if args.vendor and model.get("vendor") != args.vendor:
            continue
        shutdown = model.get("shutdown")
        if model.get("status") == "retired" or (isinstance(shutdown, str) and shutdown and shutdown <= today):
            continue
        if not args.all_models and model.get("verified") not in ("official", "mismatch"):
            continue
        name = str(model.get("name") or model["id"])
        if query in model["id"].casefold() or query in name.casefold():
            matches.append(model)
    if not matches:
        print(t("没有匹配的模型。", "沒有符合的模型。", "No matching models."))
        return 0
    unit = t("美元 / 百万词元", "美元 / 百萬詞元", "USD per million tokens")
    print(f"{feed['updated_at']} · {unit}")
    print("ID\t" + t("输入合计", "輸入合計", "Input") + "\t" +
          t("输出合计", "輸出合計", "Output") + "\t" +
          t("缓存读取", "快取讀取", "Cache read") + "\t" +
          t("数据来源", "資料來源", "Source"))
    for model in sorted(matches, key=lambda item: item["id"]):
        prices = ("—" if model.get(field) is None else str(model[field])
                  for field in ("input", "output", "cache_read"))
        print("\t".join((model["id"], *prices, model.get("verified") or "—")))
    return 0


_CLI_MAIL_SWITCHES = {
    "claude_status": "mail_notify_claude",
    "codex_status": "mail_notify_codex",
    "claude_early_refresh": "mail_notify_claude_early_refresh",
    "codex_early_refresh": "mail_notify_codex_early_refresh",
}

_CLI_MAIL_COMPONENTS = {
    service: {key: ("App" if key == "codex_app" else name)
              for key, _, name in status_channels(service)
              if key not in ("claude_cowork", "chatgpt_work")}
    for service in ("claude", "codex")
}


class _CliMailError(Exception):
    """A translated error message safe to display in the terminal."""


def _cli_mail_state_path():
    return pathlib.Path(os.environ.get("AI_LIMIT_STATE_PATH") or
                        pathlib.Path.home() / ".ai-limit-menubar.json").resolve()


def _cli_read_mail_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("invalid preferences")
    return state


def _cli_check_mail_writer():
    # The installed menu bar process saves its in-memory preferences as a whole.
    patterns = (
        ("-f", r"/Contents/MacOS/[a]i-limit([[:space:]]|$)"),
        ("-x", "AI Limit"),
        ("-f", r"[a]i-limit-app\.py([[:space:]]|$)"),
    )
    for mode, pattern in patterns:
        result = subprocess.run(["/usr/bin/pgrep", "-U", str(os.getuid()), mode, pattern],
                                capture_output=True, timeout=5)
        if result.returncode == 0:
            raise _CliMailError(t("请先退出 AI Limit，再修改邮件设置。",
                                  "請先結束 AI Limit，再修改郵件設定。",
                                  "Quit AI Limit before changing mail settings."))
        if result.returncode != 1 or result.stderr:
            raise _CliMailError(t("无法确认 AI Limit 是否在运行。", "無法確認 AI Limit 是否在執行。",
                                  "Could not check whether AI Limit is running."))


def _cli_mail_address(address):
    return isinstance(address, str) and re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", address)


def _cli_mail_provider(address):
    if not _cli_mail_address(address):
        raise _CliMailError(t("邮箱地址无效。", "郵箱地址無效。", "Invalid email address."))
    provider = detect_mail_provider(address)
    if provider is None:
        raise _CliMailError(t("暂不支持该邮箱", "暫不支援該郵箱", "Unsupported email provider"))
    return provider


def _cli_mail_components(state, service):
    # Match the existing macOS preferences, which still store display names.
    selection = state.get(f"mail_notify_{service}_components")
    if not isinstance(selection, list):
        selection = state.get(f"{service}_status_components")
    if not isinstance(selection, list):
        return status_default_selection(service)
    if IS_WINDOWS:
        return normalize_status_selection(service, selection)
    return [key for key, name in _CLI_MAIL_COMPONENTS[service].items() if name in selection]


def _cli_mail_auth_code(sender):
    code, error = mail_get_auth_code_ex(sender)
    if error:
        raise _CliMailError(t("无法读取钥匙串。", "無法讀取鑰匙圈。", "Could not read Keychain.") +
                            f" ({error})")
    return code


def _cli_save_mail_state(path, original, state, sender, new_code, old_code):
    import tempfile

    # Stage the JSON before touching Keychain. Never write either password to disk.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as staged:
        temporary = pathlib.Path(staged.name)
        try:
            json.dump(state, staged, ensure_ascii=False, indent=2)
            staged.write("\n")
            staged.close()
            if not IS_WINDOWS:
                _cli_check_mail_writer()
            if new_code:
                mail_set_auth_code(sender, new_code)
            try:
                if not IS_WINDOWS:
                    _cli_check_mail_writer()
                if _cli_read_mail_state(path) != original:
                    raise _CliMailError(t("邮件设置已变化，请重试。", "郵件設定已變更，請重試。",
                                          "Mail settings changed. Try again."))
                os.replace(temporary, path)
            except Exception:
                if new_code and old_code:
                    mail_set_auth_code(sender, old_code)
                elif new_code:
                    mail_delete_auth_code(sender)
                raise
        finally:
            temporary.unlink(missing_ok=True)


def _cli_configure_mail(path, args):
    if not IS_WINDOWS:
        _cli_check_mail_writer()
        return _cli_edit_mail(path, args)
    from menubar.windows.single_instance_win import acquire_single_instance, release_single_instance
    handle = acquire_single_instance()
    if not handle:
        raise _CliMailError(t("请先退出 AI Limit，再修改邮件设置。",
                              "請先結束 AI Limit，再修改郵件設定。",
                              "Quit AI Limit before changing mail settings."))
    try:
        return _cli_edit_mail(path, args)
    finally:
        release_single_instance(handle)


def _cli_edit_mail(path, args):
    import getpass

    updates = {key: getattr(args, option) == "on" for option, key in _CLI_MAIL_SWITCHES.items()
               if getattr(args, option) is not None}
    for service, components in _CLI_MAIL_COMPONENTS.items():
        values = getattr(args, f"{service}_components")
        if values is not None:
            updates[f"mail_notify_{service}_components"] = [
                key if IS_WINDOWS else name for key, name in components.items() if key in values]
    if args.sender is not None:
        updates["mail_from"] = args.sender.strip()
        _cli_mail_provider(updates["mail_from"])
    if args.recipient is not None:
        updates["mail_to"] = args.recipient.strip()
        if updates["mail_to"] and not _cli_mail_address(updates["mail_to"]):
            raise _CliMailError(t("邮箱地址无效。", "郵箱地址無效。", "Invalid email address."))
    new_code = None
    if args.set_auth_code:
        if not sys.stdin.isatty():
            raise _CliMailError(t("请在交互式终端输入邮箱授权码。",
                                  "請在互動式終端機輸入郵箱授權碼。",
                                  "Enter the mail app password in an interactive terminal."))
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            new_code = getpass.getpass(t("邮箱授权码", "郵箱授權碼", "Mail app password") + ": ").strip()
        if not new_code:
            raise _CliMailError(t("缺少授权码", "缺少授權碼", "Auth code required"))
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        if not IS_WINDOWS:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        original = _cli_read_mail_state(path)
        old_sender = original.get("mail_from", "")
        state = {**original, **updates}
        sender = state.get("mail_from", "")
        enabled = any(state.get(key) is True for key in _CLI_MAIL_SWITCHES.values())
        if enabled or new_code:
            _cli_mail_provider(sender)
        for service, name in (("claude", "Claude Code"), ("codex", "CodeX")):
            if state.get(f"mail_notify_{service}") is True and not _cli_mail_components(state, service):
                raise _CliMailError(t("请至少为 {names} 选择一个邮件监控的状态组件。",
                                      "請至少為 {names} 選擇一個郵件監控的狀態元件。",
                                      "Select at least one status component to notify for {names}.", names=name))
        old_code = _cli_mail_auth_code(sender) if enabled or new_code else None
        if enabled and not (new_code or old_code):
            raise _CliMailError(t("缺少授权码", "缺少授權碼", "Auth code required"))
        if new_code or old_code:
            state["mail_auth_code_saved"] = True
        elif sender != old_sender:
            state["mail_auth_code_saved"] = False
        _cli_save_mail_state(path, original, state, sender, new_code, old_code)
    print(t("邮件设置已保存。请打开 AI Limit 继续监控。",
            "郵件設定已儲存。請開啟 AI Limit 繼續監控。",
            "Mail settings saved. Open AI Limit to resume monitoring."))
    return 0


def _cli_mail(args):
    if not (IS_MACOS or IS_WINDOWS):
        return _cli_error(t("邮件命令需要 macOS 或 Windows。", "郵件指令需要 macOS 或 Windows。",
                            "Mail commands require macOS or Windows."))
    try:
        path = _cli_mail_state_path()
        if args.action == "configure":
            return _cli_configure_mail(path, args)
        state = _cli_read_mail_state(path)
        sender = state.get("mail_from", "")
        recipient = state.get("mail_to") or sender
        if args.action == "show":
            keys = ("mail_from", "mail_to", "mail_auth_code_saved", *_CLI_MAIL_SWITCHES.values())
            display = {key: state.get(key, "" if key in ("mail_from", "mail_to") else False)
                       for key in keys}
            display.update({f"mail_notify_{service}_components": _cli_mail_components(state, service)
                            for service in _CLI_MAIL_COMPONENTS})
            print(json.dumps(display, ensure_ascii=False, indent=2))
            return 0
        provider = _cli_mail_provider(sender)
        if not _cli_mail_address(recipient):
            raise _CliMailError(t("邮箱地址无效。", "郵箱地址無效。", "Invalid email address."))
        code = _cli_mail_auth_code(sender)
        if not code:
            raise _CliMailError(t("缺少授权码", "缺少授權碼", "Auth code required"))
        language = state.get("lang", "auto")
        send_test_mail(provider, sender, code, recipient, lang=LANG if language == "auto"
                       else _i18n.classify_lang_tag(language))
        print(t("测试邮件已发送。", "測試郵件已傳送。", "Test email sent."))
        return 0
    except (EOFError, KeyboardInterrupt):
        return 130
    except _CliMailError as exc:
        return _cli_error(str(exc))
    except Exception as exc:
        # SMTP/Keychain errors may contain addresses, credentials, or server responses.
        return _cli_error(t("配置失败", "配置失敗", "Configuration failed") + f" ({type(exc).__name__})")


def main():
    parser = argparse.ArgumentParser(
        description=t("查看 Claude / CodeX 本周消耗", "查看 Claude / CodeX 本週消耗",
                       "Show Claude / CodeX token usage and quota"),
    )
    parser.add_argument("--days", type=int, default=7,
                        help=t("统计最近 N 天（默认 7）", "統計最近 N 天（預設 7）", "show last N days (default: 7)"))
    parser.add_argument("--all", action="store_true",
                        help=t("统计全部历史（忽略 --days）", "統計全部歷史（忽略 --days）", "show all history (overrides --days)"))
    parser.add_argument("--detail", action="store_true",
                        help=t("展示每个模型的详细 token 统计", "展示每個模型的詳細 token 統計", "show per-model token breakdown"))
    parser.add_argument("--history", action="store_true",
                        help=t("展示菜单栏最近 2 小时额度采样", "展示選單列最近 2 小時額度記錄",
                               "show menubar quota samples from the last 2 hours"))
    parser.add_argument("--claude-account", metavar="ID")
    parser.add_argument("--codex-account", metavar="BROWSER")
    commands = parser.add_subparsers(dest="command")
    accounts = commands.add_parser(
        "accounts", help=t("检测已登录的账号", "偵測已登入的帳號", "Scan signed-in accounts"))
    accounts.add_argument("service", choices=("claude", "codex"))
    models = commands.add_parser(
        "models", help=t("模型价格对比", "模型價格對比", "Model pricing"))
    models.add_argument("query", nargs="?", default="")
    models.add_argument("--vendor", choices=("anthropic", "openai"))
    models.add_argument("--all-models", action="store_true")
    mail = commands.add_parser(
        "mail", help=t("邮件通知", "郵件通知", "Mail Notification"))
    mail_actions = mail.add_subparsers(dest="action", required=True)
    mail_actions.add_parser("show")
    configure = mail_actions.add_parser("configure")
    configure.add_argument("--from", dest="sender", metavar="EMAIL")
    configure.add_argument("--to", dest="recipient", metavar="EMAIL")
    configure.add_argument("--set-auth-code", action="store_true")
    for option in _CLI_MAIL_SWITCHES:
        configure.add_argument("--" + option.replace("_", "-"), choices=("on", "off"))
    for service, components in _CLI_MAIL_COMPONENTS.items():
        configure.add_argument(f"--{service}-components", nargs="*", choices=tuple(components))
    mail_actions.add_parser(
        "test", help=t("发送测试邮件", "傳送測試郵件", "Send Test Email"))
    args = parser.parse_args()

    if args.command == "mail" and args.action == "configure":
        if not (args.sender is not None or args.recipient is not None or args.set_auth_code
                or any(getattr(args, f"{service}_components") is not None
                       for service in _CLI_MAIL_COMPONENTS)
                or any(getattr(args, option) is not None for option in _CLI_MAIL_SWITCHES)):
            configure.print_help(sys.stderr)
            return 2
    if args.command:
        return {"accounts": _cli_accounts, "models": _cli_models, "mail": _cli_mail}[args.command](args)
    if args.history:
        render_menubar_history()
        return

    set_account_preference("claude", args.claude_account or "")
    set_account_preference("codex", args.codex_account or "")
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    if args.all:
        since = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        days_count = (now_utc - since).days
    else:
        since = now_utc - datetime.timedelta(days=args.days)
        days_count = args.days

    now_local = datetime.datetime.now(TZ_LOCAL)
    wd_now = _i18n.weekday(LANG, now_local.weekday())
    print(f"\n{_DIM}{t('查询时间', '查詢時間', 'Queried at')}: {wd_now} {now_local.strftime('%m-%d %H:%M')} {fmt_timezone(now_local)}{_RST}")

    claude_totals = collect_claude(since)

    web_data, web_error = None, None
    try:
        web_data = live_claude_usage()
    except ClaudeWebError as e:
        web_error = str(e)

    render_claude(claude_totals, since, days_count, web_data=web_data, web_error=web_error,
                  detail=args.detail, show_without_logs=bool(args.claude_account))
    codex_available = render_codex(since)
    render_summary()
    if args.claude_account and not web_data:
        return 1
    if args.codex_account and not codex_available:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
