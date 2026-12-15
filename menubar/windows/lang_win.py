"""Windows 系统界面语言检测。

不用 locale 标准库：Windows"区域格式"与"显示语言"是两个独立设置，
locale.getlocale() 反映的是前者，不一定代表用户在
"设置 → 时间和语言 → 语言"里选择的界面显示语言。
GetUserPreferredUILanguages 直接取后者，更准确。

返回值是简体中文 / 繁体中文 / 英文三态："zh-Hans" / "zh-Hant" / "en"。
之前用 GetUserDefaultUILanguage() 解出 LANGID 数字再做位运算的写法，
Microsoft 官方文档已把这类语言标识符常量标记为不推荐（建议改用 locale
名称代替数字标识符），改用 GetUserPreferredUILanguages(MUI_LANGUAGE_NAME)
直接拿到「zh-Hant-TW」这类可读的语言标签，按地区码分辨简繁：
台湾/香港/澳门 → 繁体，中国大陆/新加坡 → 简体。
"""
import ctypes
from ctypes import wintypes

import ai_limit_i18n as _i18n  # 仓库根目录，调用方已放进 sys.path

_MUI_LANGUAGE_NAME = 0x8
_TRADITIONAL_REGIONS = ("tw", "hk", "mo")
_SIMPLIFIED_REGIONS = ("cn", "sg")


def _user_preferred_ui_languages() -> list[str]:
    """返回用户「设置 → 时间和语言 → 语言」里的偏好语言标签列表，最优先的排第一。"""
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
        return []

    buf = ctypes.create_unicode_buffer(buf_len.value)
    ok = kernel32.GetUserPreferredUILanguages(
        _MUI_LANGUAGE_NAME, ctypes.byref(num_langs), buf, ctypes.byref(buf_len)
    )
    if not ok:
        return []

    # 返回结果是一串首尾相接、用 \0 分隔的多重字符串（multi-string）。
    raw = buf[: buf_len.value]
    return [s for s in raw.split("\x00") if s]


def _classify_zh_tag(tag: str) -> str:
    """把「zh-Hant-TW」「zh-TW」「zh-CN」这类语言标签分成 zh-Hans / zh-Hant。"""
    lower = tag.lower()
    if "hant" in lower or "traditional" in lower:
        return "zh-Hant"
    if "hans" in lower or "simplified" in lower:
        return "zh-Hans"
    for region in _TRADITIONAL_REGIONS:
        if lower.endswith("-" + region) or lower.endswith("_" + region):
            return "zh-Hant"
    for region in _SIMPLIFIED_REGIONS:
        if lower.endswith("-" + region) or lower.endswith("_" + region):
            return "zh-Hans"
    return "zh-Hans"  # 地区码不认识时，保持改造前的默认行为（当成简体）


def detect_system_lang() -> str:
    try:
        langs = _user_preferred_ui_languages()
        if not langs:
            return "en"
        tag = langs[0]
        if tag.lower().startswith("zh"):
            return _classify_zh_tag(tag)
        # 2026-10-11 起支持 15 种语言，非中文交给共享模块归类（认不出给 en）
        return _i18n.classify_lang_tag(tag)
    except Exception:
        return "en"


def tr(lang: str, zh_hans: str, zh_hant: str, en: str, **fmt) -> str:
    """同 macOS 侧 _tr：简繁英取对应参数，其余语言查 ai_limit_i18n 译文表。"""
    return _i18n.tr(lang, zh_hans, zh_hant, en, **fmt)
