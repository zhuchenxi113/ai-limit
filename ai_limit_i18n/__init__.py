"""AI Limit 多语言：CLI（usage.py）、macOS 菜单栏、Windows 托盘、通知邮件共用。

核心只有简体 / 繁体 / 英文三语（文案就写在各调用点的参数里）。2026-10-11
新增的 12 种语言各占 locales/ 下一个文件（本地语言名 NAME、星期 WEEKDAYS、
译文表 STRINGS），**彼此独立、可单独剥离**：删掉某个文件，该语言就从语言
菜单和系统语言识别里消失（退回英文），其余代码不用动。

调用点仍写 `tr(lang, 简体, 繁体, 英文)`：简繁英直接取对应参数，其余语言以
**英文原文为键**查 STRINGS，查不到退回英文。带变量的文案写模板 + 关键字参数，
不写 f-string（插值后英文键每次不同，查不到表）：
`tr(lang, "剩余 {pct}%", "剩餘 {pct}%", "{pct}% left", pct=x)`。
tests/test_i18n_catalog.py 用 AST 扫描所有调用点，保证没有 f-string、每种
语言都有译文、译文里的 {占位符} 与英文一致。
"""

from __future__ import annotations

import importlib

BASE_LANGS = ("zh-Hans", "zh-Hant", "en")
# 可选语言：菜单显示顺序同 CalcPro。打包时 py2app 的 packages / PyInstaller 的
# hiddenimports 需包含 ai_limit_i18n.locales（见 menubar/setup.py、*.spec）。
OPTIONAL_LANGS = ("ja", "ko", "de", "fr", "es", "it", "pt", "ru", "vi", "th", "id", "ms")

NATIVE_NAMES = {"zh-Hans": "简体中文", "zh-Hant": "繁體中文", "en": "English"}
WEEKDAYS = {
    "zh-Hans": ("周一", "周二", "周三", "周四", "周五", "周六", "周日"),
    "zh-Hant": ("週一", "週二", "週三", "週四", "週五", "週六", "週日"),
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
}
CATALOGS: dict[str, dict[str, str]] = {}

for _code in OPTIONAL_LANGS:
    try:
        _mod = importlib.import_module(f"{__name__}.locales.{_code}")
    except ImportError:
        continue  # 该语言已被剥离
    NATIVE_NAMES[_code] = _mod.NAME
    WEEKDAYS[_code] = _mod.WEEKDAYS
    CATALOGS[_code] = _mod.STRINGS

LANGS = BASE_LANGS + tuple(c for c in OPTIONAL_LANGS if c in CATALOGS)

_ZH_TRADITIONAL_REGIONS = ("tw", "hk", "mo")
# 语言标签前缀 → 本项目语言代码。"in" 是印尼语的旧 ISO 代码（Java/旧系统仍会给）。
_PREFIXES = {"ja": "ja", "ko": "ko", "de": "de", "fr": "fr", "es": "es", "it": "it",
             "pt": "pt", "ru": "ru", "vi": "vi", "th": "th", "id": "id", "in": "id",
             "ms": "ms", "en": "en"}
# Windows locale.getlocale() 可能返回英文显示名（如 "Japanese_Japan"）。
_DISPLAY_NAMES = {"japanese": "ja", "korean": "ko", "german": "de", "french": "fr",
                  "spanish": "es", "italian": "it", "portuguese": "pt", "russian": "ru",
                  "vietnamese": "vi", "thai": "th", "indonesian": "id", "malay": "ms"}


def classify_lang_tag(tag: str) -> str:
    """把 BCP-47 标签 / POSIX locale / Windows 显示名归到 LANGS 之一，认不出给 "en"。

    中文按脚本/地区分简繁（"zh-Hant"、"zh_TW.UTF-8"、"Chinese (Traditional)_Taiwan"
    都真实出现过），地区码分不清时当简体——保持三语时代的默认行为。"""
    lower = (tag or "").strip().lower()
    if lower.startswith("zh") or "chinese" in lower:
        if "hant" in lower or "traditional" in lower:
            return "zh-Hant"
        if "hans" in lower or "simplified" in lower:
            return "zh-Hans"
        for region in _ZH_TRADITIONAL_REGIONS:
            if region in lower:
                return "zh-Hant"
        return "zh-Hans"
    head = lower.replace("_", "-").split("-", 1)[0].split(".", 1)[0]
    code = _PREFIXES.get(head)
    if code is None:
        code = next((c for name, c in _DISPLAY_NAMES.items() if lower.startswith(name)), "en")
    return code if code in LANGS else "en"


def tr(lang: str, zh_hans: str, zh_hant: str, en: str, **fmt) -> str:
    if lang == "zh-Hant":
        text = zh_hant
    elif lang == "zh-Hans":
        text = zh_hans
    elif lang == "en":
        text = en
    else:
        text = CATALOGS.get(lang, {}).get(en, en)
    return text.format(**fmt) if fmt else text


def weekday(lang: str, index: int) -> str:
    """index: datetime.weekday()（周一=0）。"""
    return WEEKDAYS.get(lang, WEEKDAYS["en"])[index]
