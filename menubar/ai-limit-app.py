#!/usr/bin/env python3
"""ai-limit 菜单栏 App（rumps 版）

独立 macOS App，不依赖 SwiftBar，有自己的图标和进程。
py2app 打包：cd menubar && python3 setup.py py2app
"""
import sys

# py2app 把部分包解包在已签名资源目录里。避免运行时在包内重写 .pyc。
if getattr(sys, "frozen", False):
    sys.dont_write_bytecode = True

import datetime
import json
import os
import pathlib
import plistlib
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import webbrowser

import objc
import rumps
import AppKit
from PyObjCTools import AppHelper

_REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

import ai_limit_i18n as _i18n
from usage import (
    __version__,
    collect_claude,
    collect_codex_tokens,
    live_claude_plan,
    live_claude_usage,
    live_codex_web_usage,
    blocked_browsers,
    scan_accounts,
    set_account_preference,
    _classify_codex_windows,
    ClaudeWebError,
    CodexWebError,
    CodexAuthError,
    TZ_LOCAL,
    epoch_to_local,
    fetch_status_components,
    fetch_models_feed,
    models_to_announce,
    MODELS_PAGE_URL,
    worst_status,
    CLAUDE_STATUS_COMPONENTS_URL,
    CODEX_STATUS_COMPONENTS_URL,
    CLAUDE_STATUS_PAGE_URL,
    CODEX_STATUS_PAGE_URL,
    detect_mail_provider,
    mail_get_auth_code,
    mail_get_auth_code_ex,
    mail_set_auth_code,
    mail_delete_auth_code,
    maybe_send_status_change_mail,
    should_notify_early_refresh,
    maybe_send_early_refresh_mail,
    send_test_mail,
)


_TRADITIONAL_REGIONS = ("tw", "hk", "mo")
_SIMPLIFIED_REGIONS = ("cn", "sg")

def _classify_zh_tag(tag: str) -> str:
    """把 NSLocale 返回的「zh-Hant-TW」「zh-TW」「zh-CN」这类语言标签分成
    zh-Hans / zh-Hant，镜像 Windows 侧 lang_win.py 的 _classify_zh_tag。"""
    lower = tag.lower()
    if "hant" in lower:
        return "zh-Hant"
    if "hans" in lower:
        return "zh-Hans"
    for region in _TRADITIONAL_REGIONS:
        if lower.endswith("-" + region) or lower.endswith("_" + region):
            return "zh-Hant"
    for region in _SIMPLIFIED_REGIONS:
        if lower.endswith("-" + region) or lower.endswith("_" + region):
            return "zh-Hans"
    return "zh-Hans"  # 地区码不认识时，保持改造前的默认行为（当成简体）

def _preferred_languages() -> list:
    """薄封装 AppKit.NSLocale.preferredLanguages()，唯一目的是让测试能
    mock.patch 这个普通 Python 函数——PyObjC 桥接类不支持 mock.patch.object
    直接打桩/还原（退出时 delattr 会报 AttributeError），必须隔一层。"""
    return AppKit.NSLocale.preferredLanguages()

def _detect_system_lang() -> str:
    """GUI App 走 Cocoa 偏好语言（NSLocale），不依赖 POSIX LANG/locale——
    py2app 打包后由 Launch Services 启动，POSIX locale 环境变量通常不反映
    「系统设置 → 语言与地区」里用户的实际选择。返回简体/繁体/英文三态。"""
    try:
        langs = _preferred_languages()
        if langs and str(langs[0]).lower().startswith("zh"):
            return _classify_zh_tag(str(langs[0]))
        if langs:
            # 2026-10-11 起支持 15 种语言，非中文标签交给共享模块归类（认不出给 en）
            return _i18n.classify_lang_tag(str(langs[0]))
    except Exception:
        pass
    return "en"


_SYSTEM_LANG = _detect_system_lang()

# ── 常量 ─────────────────────────────────────────────────────────────────────

# 仅测试用：指向 /tmp 下的临时文件，跑真机验证（切语言、改设置……）时不会
# 碰到用户真实的偏好/缓存/历史文件。不设置这三个环境变量时行为和以前完全
# 一样，跟 _RELEASE_FEED_OVERRIDE／AI_LIMIT_AUTOTEST_SKIP_CONFIRM 是同一个
# "仅测试用环境变量覆盖真实路径"的模式，源起 2026-08-04 一次真机测试把用户
# 真实状态文件里的服务状态勾选清空的事故——当时靠"备份原文件→改→测完再
# 恢复"这套手法测试，一旦用户在恢复点之后又手动碰了同一个真实运行中的
# App，中间的改动就会被悄悄丢失，测试者完全不知情。
_STATE_PATH   = pathlib.Path(os.environ.get("AI_LIMIT_STATE_PATH")
                              or (pathlib.Path.home() / ".ai-limit-menubar.json"))
_CACHE_PATH   = pathlib.Path(os.environ.get("AI_LIMIT_CACHE_PATH")
                              or (pathlib.Path.home() / ".ai-limit-menubar-cache.json"))
_HISTORY_PATH = pathlib.Path(os.environ.get("AI_LIMIT_HISTORY_PATH")
                              or (pathlib.Path.home() / ".ai-limit-menubar-history.jsonl"))
_MAIL_DIAGNOSTICS_PATH = pathlib.Path(os.environ.get("AI_LIMIT_MAIL_DIAGNOSTICS_PATH")
                                      or (pathlib.Path.home() / ".ai-limit-mail-diagnostics.jsonl"))
_CACHE_TTL    = 55
_HISTORY_RETENTION_SEC = 2 * 60 * 60
_MAIL_DIAGNOSTICS_RETENTION_SEC = 7 * 24 * 60 * 60
_MAIL_EARLY_REFRESH_MAX_ATTEMPTS = 3
_REFRESH_SEC  = 60               # 兜底默认（= 1 分钟）
_REFRESH_MINS = (1, 2, 3, 4, 5)  # 用户可选的刷新频率（分钟）
_DISPLAY_MODES = ("5h", "7d")
_BAR_STYLES    = ("both", "number", "battery")  # 菜单栏样式：数字+电池 / 仅数字 / 仅电池
_PANEL_THEMES = ("auto", "light", "dark")
_LANGS         = ("zh", *_i18n.LANGS, "auto")
# 一律写 "zh-Hans"/"zh-Hant"，读到旧的 "zh" 由 _lang() 自己迁移成 "zh-Hans"，
# 这里只负责别把它当非法值丢掉（镜像 Windows 侧 state.py 的处理）。
_SERVICES      = ("claude", "codex")
_MENU_MIN_WIDTH = 290
_EARLY_REFRESH_PAID_PLANS = {
    "claude": frozenset(("pro", "max", "team", "enterprise")),
    "codex": frozenset((
        "go", "plus", "pro", "prolite", "promax", "team", "business", "enterprise",
        "self_serve_business_prolite", "self_serve_business_usage_based",
        "ent26", "enterprise_cbp_automation", "enterprise_cbp_usage_based",
        "education", "edu", "edu_plus", "edu_pro",
    )),
}
_EARLY_REFRESH_FREE_PLANS = frozenset(("free", "free_workspace", "guest"))


def _early_refresh_paid_plan(service, plan):
    if isinstance(plan, str):
        code = plan.strip().lower()
        if code in _EARLY_REFRESH_PAID_PLANS[service]:
            return True
        if code in _EARLY_REFRESH_FREE_PLANS:
            return False
    return None

# 服务状态监控：可勾选的组件（Statuspage 官方组件名，原样用于抓取匹配）。
# Claude Code / App+CLI+Codex API 是默认勾选——覆盖 ai-limit 本身采集用量数据的入口；
# 其余是开源用户可能用到但本工具不采集其用量的周边接口，默认不勾，避免开箱误报。
_CLAUDE_STATUS_ALL = [
    "Claude Code",
    "claude.ai",
    "Claude API (api.anthropic.com)",
    "Claude Console (platform.claude.com)",
]
_CLAUDE_STATUS_DEFAULT = ["Claude Code"]
_CODEX_STATUS_ALL = ["App", "CLI", "Codex API", "VS Code extension", "Codex Web"]
_CODEX_STATUS_DEFAULT = ["App", "CLI", "Codex API"]

_STATUS_COLORS = {
    # Claude Status 官方色系：status.claude.com 的 pageColorData。
    "operational": "#76AD2A",
    "under_maintenance": "#2C84DB",
    "degraded_performance": "#FAA72A",
    "partial_outage": "#E86235",
    "major_outage": "#E04343",
    "critical": "#E04343",
    "unknown": "#B0AEA5",
}
# 模型价格入口的「新」徽章底色：蓝色（Apple 系"新/未读"的惯用色）。绝不能用红/橙/绿——
# 这三个颜色在本 App 里已经是"服务状态"的语言，红色圆点会被读成"出问题了"（用户反馈过）。
_NEW_BADGE_COLOR = "#0A7AFF"
# 父行状态圆点靠右贴的固定坐标（attributed string 右对齐 tab stop 用，
# 单位 pt，从菜单项内容左边距算起）。不随 base_text 长度变化，也不会像
# 多个左 tab 那样把菜单撑宽——菜单固定最小宽度 290pt（_MENU_MIN_WIDTH）。
# 222 是实测值，安全区间很窄：量过 "Claude Code 方案：Pro" 在菜单字体下的
# 自然宽度约 141pt，这个值必须比它大（右对齐 tab 的 location 若小于当前
# 文字已到达的位置，NSTextTab 不生效，状态文字直接消失，不是报错，肉眼
# 只会看到"状态"两个字不见了）；同时又不能比 290 大太多，撑宽整个菜单
# （之前设 230 时实测撑宽了 5pt）。改这个值前用真机截图量两头，别只凭感觉调。
_STATUS_RIGHT_TAB_X = 222
# 子菜单勾选行的显示文案：只有 "claude.ai" 需要覆盖——它是域名，本来就该
# 全小写（不是拼错），但跟同一列表里 "Claude Code"/"Claude API" 这些 Title
# Case 并排时显得很突兀，这里只换显示文案，匹配抓取数据仍用原始 API 组件名。
_STATUS_CHECKBOX_LABEL = {
    "claude.ai": ("Claude 网页版 (claude.ai)", "Claude 網頁版 (claude.ai)", "Claude Web (claude.ai)"),
}
_ZH_WEEKDAYS   = "一二三四五六日"
_EN_WEEKDAYS   = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_EN_RESET_PAD  = 8
_PROJECT_URL   = "https://github.com/zhuchenxi113/ai-limit"
_AUTHOR_URL_ZH = "https://gitee.com/zhuchenxi113"
_AUTHOR_URL_EN = "https://github.com/zhuchenxi113"
_RELEASES_API_URL  = "https://api.github.com/repos/zhuchenxi113/ai-limit/releases?per_page=10"
_RELEASES_PAGE_URL = _PROJECT_URL + "/releases"
# Gitee 国内可直连，作为 GitHub 连不上时（常见于未配代理的用户）的兜底。
# 注意：Gitee 官方 /releases/latest 接口实测有 bug，返回的不是真正最新版
# （曾返回 v0.3.10 而实际最新是 v0.3.11）；改用列表按创建时间倒序取第一条才准确。
# per_page=10（不是 1）是因为要在列表里往前找第一条真正带 macOS 资产的
# Release——单平台先发布期间，最新一条可能只有 Windows 资产（2026-08-04）。
_GITEE_RELEASES_API_URL  = "https://gitee.com/api/v5/repos/zhuchenxi113/ai-limit/releases?per_page=10&direction=desc"
_GITEE_RELEASES_PAGE_URL = "https://gitee.com/zhuchenxi113/ai-limit/releases"
# 一键更新：只测试用，指向本地 file:// JSON，覆盖 GitHub/Gitee 两个真实源，
# 用于 Stage 3 端到端联调（不依赖真实公开 Release）。生产环境不设置这个变量。
_RELEASE_FEED_OVERRIDE = os.environ.get("AI_LIMIT_RELEASE_FEED_OVERRIDE")
# v0.3.26 起正式资产名为 ai-limit-macos-<version>.dmg。正则保留较宽的
# ai-limit-*.dmg 兼容范围，使旧 Release 仍可用于测试和手动回退。
# Gitee 会混入自动生成的源码包，必须按 .dmg 文件名过滤。
_DMG_ASSET_RE = re.compile(r"^ai-limit-.*\.dmg$")
_UPDATE_FAILED_MARKER = pathlib.Path.home() / ".ai-limit-update-failed.json"
_UPDATER_SCRIPT_NAME = "ai-limit-updater.sh"
_LAUNCH_AGENT_LABEL = "com.zhuchenxi.ai-limit"
_LAUNCH_AGENT_PLIST = pathlib.Path.home() / "Library/LaunchAgents" / f"{_LAUNCH_AGENT_LABEL}.plist"
_APP_EXECUTABLE     = pathlib.Path("/Applications/AI Limit.app/Contents/MacOS/ai-limit")

# ── 工具函数 ─────────────────────────────────────────────────────────────────

def _login_item_enabled():
    return _LAUNCH_AGENT_PLIST.exists()

def _set_login_item(enabled: bool):
    if enabled:
        _LAUNCH_AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
        _LAUNCH_AGENT_PLIST.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{_LAUNCH_AGENT_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{_APP_EXECUTABLE}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>
</dict>
</plist>
""",
            encoding="utf-8",
        )
    else:
        try:
            _LAUNCH_AGENT_PLIST.unlink()
        except FileNotFoundError:
            pass

def _tr(lang, zh_hans, zh_hant, en, **fmt):
    """简繁英直接取对应参数，其余语言用英文原文查 ai_limit_i18n 的译文表；
    带变量写模板 + 关键字参数，不写 f-string。"""
    return _i18n.tr(lang, zh_hans, zh_hant, en, **fmt)

def _version_tuple(v: str):
    # 容忍预发布后缀（如 0.3.13-dev / 0.3.13-rc1）：每段只取前导数字，无数字记 0，
    # 避免 int("13-dev") 抛 ValueError 导致「检查更新」静默不弹窗。
    out = []
    for p in v.lstrip("v").split("."):
        m = re.match(r"\d+", p)
        out.append(int(m.group()) if m else 0)
    return tuple(out)

def _show_alert(title, message, ok, cancel=None) -> bool:
    """rumps.alert() 包的是 AppKit 已废弃的 NSAlert 便捷构造器
    （alertWithMessageText_defaultButton_alternateButton_otherButton_informativeTextWithFormat_），
    在当前 macOS 版本下静默不弹窗、直接返回——实测确认（见 lessons）。
    这里改用现代 NSAlert API（alloc/init + setMessageText_ + addButtonWithTitle_）自己拼，可正常显示。
    返回是否点了第一个按钮（ok）。"""
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_(title)
    alert.setInformativeText_(message)
    alert.addButtonWithTitle_(ok)
    if cancel:
        alert.addButtonWithTitle_(cancel)
    return alert.runModal() == AppKit.NSAlertFirstButtonReturn


_GUARD_SCRIPT = pathlib.Path("/Library/Application Support/ai-guard/ai_guard.py")
_GUARD_PLIST = pathlib.Path("/Library/LaunchDaemons/local.ai-guard.plist")
_GUARD_SOCKET = pathlib.Path("/var/run/ai-limit-guard.sock")
_GUARD_COMMAND = ("/usr/bin/python3", "-I", "-X", "utf8")
_GUARD_GROUPS = {
    "Anthropic": "Claude / Anthropic",
    "Cloudflare": "OpenAI · Grok · Perplexity · Microsoft Copilot",
    "Google": "Gemini",
    "GitHub": "GitHub Copilot",
}


def _guard_command():
    # A privileged request must never execute an agent's PATH entry or a
    # user-editable copy. Check the fixed system path and all parent directories.
    for path in (_GUARD_SCRIPT, *_GUARD_SCRIPT.parents):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError(str(path))
    if not _GUARD_SCRIPT.is_file():
        raise PermissionError(str(_GUARD_SCRIPT))
    return (*_GUARD_COMMAND, str(_GUARD_SCRIPT))


def _guard_list_output():
    return subprocess.check_output((*_guard_command(), "list"), encoding="utf-8", timeout=5)


def _guard_list():
    output = _guard_list_output()
    groups = {
        name: state == "开"
        for name, state in re.findall(r"^\s+(\w+)\s+(开|关)\s+\d+\s+段", output, re.M)
    }
    if groups.keys() != _GUARD_GROUPS.keys():
        raise ValueError("Unexpected ai-guard groups")
    return groups


def _guard_running_with_coverage():
    try:
        output = _guard_list_output()
        if not re.search(r"^暂停:\s*否$", output, re.M):
            return False
        coverage = re.search(r"^当前生效:(\d+) 段 IPv4 \+ (\d+) 段 IPv6$", output, re.M)
        if coverage is None or not any(int(count) for count in coverage.groups()):
            return False
        service = subprocess.check_output(
            ["/bin/launchctl", "print", "system/local.ai-guard"], encoding="utf-8",
            stderr=subprocess.DEVNULL, timeout=5,
        )
        return bool(re.search(r"^\s+state = running$", service, re.M))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _guard_recent_usage():
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
    claude = collect_claude(since)
    codex = collect_codex_tokens(since)
    return {
        group for group, used in (
            ("Anthropic", any(model not in ("<synthetic>", "unknown")
                              and any(row[k] for k in ("input", "output", "cache_create", "cache_read"))
                              for model, row in claude.items())),
            ("Cloudflare", any(row["input"] or row["output"] for row in codex.values())),
        ) if used
    }


def _guard_admin(changes):
    command = _guard_command()
    # Narrow the shell input to fixed arguments, regardless of menu text.
    if changes.keys() - _GUARD_GROUPS.keys():
        raise ValueError("Unknown ai-guard group")
    updates = [shlex.join((*command, "enable" if enabled else "disable", group))
               for group, enabled in changes.items()]
    shell = " && ".join([*updates, shlex.join((*command, "status"))])
    output = _guard_admin_script(shell)
    if output is None:
        return None
    status = output.split("--- 后台与规则", 1)[-1].split("--- 最近日志", 1)[0]
    return ("pf: 已启用" in status and
            bool(re.search(
                r"^block return out(?: log(?: \([^\n]+\))?)? quick on .+ to <ai_v[46](?::\d+)?>$",
                status, re.M,
            )))


def _has_managed_guard():
    try:
        service = _GUARD_PLIST.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(service.st_mode) or service.st_uid != 0 or service.st_mode & 0o022:
        raise PermissionError(str(_GUARD_PLIST))
    with _GUARD_PLIST.open("rb") as f:
        if "AiLimit" not in plistlib.load(f).get("Sockets", {}):
            return False
    _guard_command()
    info = _GUARD_SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(str(_GUARD_SOCKET))
    return True


class _GuardSession:
    def __init__(self):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(20)
        self.responses = self.socket.makefile("rb")
        try:
            self.socket.connect(str(_GUARD_SOCKET))
            self.socket.sendall(b"start\n")
            self._expect("started")
        except (OSError, ValueError, RuntimeError):
            self.close()
            raise

    def _expect(self, key):
        line = self.responses.readline(4096)
        if not line:
            raise RuntimeError("ai-guard closed its connection")
        message = json.loads(line)
        if key not in message:
            raise RuntimeError(message.get("error", "Unexpected ai-guard response"))
        return message[key]

    def change(self, changes):
        self.socket.sendall(json.dumps(changes).encode() + b"\n")
        return self._expect("verified")

    def stop(self):
        self.socket.shutdown(socket.SHUT_WR)
        if self._expect("stopped") is not True:
            raise RuntimeError("ai-guard did not confirm cleanup")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            service = subprocess.run(
                ["/bin/launchctl", "print", "system/local.ai-guard"], capture_output=True,
                encoding="utf-8", timeout=5,
            )
            if service.returncode == 0 and not re.search(r"^\s+pid = \d+$", service.stdout, re.M):
                return
            time.sleep(0.1)
        raise RuntimeError("ai-guard is still running")

    def close(self):
        self.responses.close()
        self.socket.close()


def _guard_admin_script(shell):
    result = subprocess.run(
        ["/usr/bin/osascript", "-e",
         "on run argv\nreturn do shell script (item 1 of argv) with administrator privileges\nend run",
         shell],
        capture_output=True, encoding="utf-8", timeout=120,
    )
    if result.returncode:
        if "(-128)" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def _guard_component_bundle():
    resources = pathlib.Path(__file__).resolve().parent
    if resources.name == "Resources" and (resources / "ai_guard.py").is_file():
        return resources.parent.parent
    return None


def _install_guard_component(bundle):
    # Verify the publisher and resource seal on a private root-owned copy
    # before executing the embedded component with administrator privileges.
    requirement = ('identifier "com.zhuchenxi.ai-limit" and anchor apple generic '
                   'and certificate leaf[subject.OU] = "2X45KP4T7H" '
                   'and certificate leaf[field.1.2.840.113635.100.6.1.13] exists')
    return _guard_admin_script(f"""
set -eu
stage=$(/usr/bin/mktemp -d /private/tmp/ai-limit-guard-install.XXXXXX)
trap '/bin/rm -rf "$stage"' EXIT
/usr/bin/ditto {shlex.quote(str(bundle))} "$stage/AI Limit.app"
/usr/bin/codesign --verify --strict -R {shlex.quote("=" + requirement)} "$stage/AI Limit.app"
{shlex.join(_GUARD_COMMAND)} "$stage/AI Limit.app/Contents/Resources/ai_guard.py" install-app {os.getuid()}
""")

# 模块可能在同一进程里被重复 exec_module（见 tests/test_macos_state_path_override.py
# 和 tests/test_macos_updater.py 的 _load_app_with_env——用不同环境变量反复重新
# 加载这份文件来测试路径覆盖逻辑）。PyObjC 生成的 NSObject 子类在 Objective-C
# runtime 里是进程级全局单例注册，同名类被第二次 class 语句执行到时会直接抛
# objc.error（"is overriding existing Objective-C class"）。查到已注册的类就直接
# 复用，不重复定义——保证这个文件可以被安全地重复加载。
try:
    _MailSettingsHandler = objc.lookUpClass("_MailSettingsHandler")
except Exception:
    class _MailSettingsHandler(AppKit.NSObject):
        """邮件通知设置面板（自定义 NSPanel）的按钮 target——保存/取消/测试三个
        动作都在这里处理。必须是模块级 NSObject 子类——PyObjC 生成的
        Objective-C 类在 runtime 里是全局单例注册的，不能每次开面板都动态定义
        一个新类（重名会报错），所以类定义一次，每次打开面板时只创建它的实例。

        save 相关的用户输入在 onSave_ 里读出来存进 self.result，用
        NSApp.stopModal() 结束 runModalForWindow_ 的阻塞；调用方从
        handler.result 取值（None 表示取消）。"""

        def setup_(self, ctx):
            self.ctx = ctx
            self.result = None

        def onSave_(self, _sender):
            c = self.ctx
            from_addr = str(c["from"].stringValue()).strip()
            auth_code = str(c["code"].stringValue()).strip()
            if auth_code == c.get("saved_code_marker"):
                auth_code = ""
            to_addr = str(c["to"].stringValue()).strip() or from_addr
            settings = {}
            for service, controls in c["service_controls"].items():
                settings[service] = {
                    "enabled": controls["enabled"].state() != 0,
                    "early_refresh": controls["early_refresh"].state() != 0,
                    # 按官方组件原始顺序保存，而不是按 UI 自底向上创建控件的顺序。
                    "components": [name for name in controls["names"]
                                   if controls["components"][name].state() != 0],
                }
            self.result = (from_addr, auth_code, to_addr, settings)
            AppKit.NSApp.stopModal()

        def onCancel_(self, _sender):
            self.result = None
            AppKit.NSApp.stopModal()

        def windowShouldClose_(self, _sender):
            """红色关闭按钮点了等价于点"取消"——统一走 onCancel_，保证一定会
            调 stopModal，不会让 runModalForWindow_ 卡在那儿出不来。"""
            self.onCancel_(None)
            return True

        def testClicked_(self, _sender):
            """点击不结束 modal（不调 stopModal）——弹窗留在原地，方便改完参数
            直接再点一次重试，不用重新打开整个设置页。"""
            c = self.ctx
            lang = c["lang"]
            from_addr = str(c["from"].stringValue()).strip()
            typed_code = str(c["code"].stringValue()).strip()
            if typed_code == c.get("saved_code_marker"):
                typed_code = ""
            auth_code = typed_code or (mail_get_auth_code(from_addr) or "")
            to_addr = str(c["to"].stringValue()).strip() or from_addr
            if not from_addr or "@" not in from_addr:
                _show_alert(
                    _tr(lang, "测试失败", "測試失敗", "Test failed"),
                    _tr(lang, "邮箱地址无效。", "郵箱地址無效。", "Invalid email address."),
                    ok=_tr(lang, "好", "好", "OK"))
                return
            provider = detect_mail_provider(from_addr)
            if provider is None:
                _show_alert(
                    _tr(lang, "暂不支持该邮箱", "暫不支援該郵箱", "Unsupported email provider"),
                    _tr(lang,
                        "目前只支持 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                        "目前只支援 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                        "Currently only Gmail / QQ / 163 / 126 / Outlook / iCloud are supported."),
                    ok=_tr(lang, "好", "好", "OK"))
                return
            if not auth_code:
                _show_alert(
                    _tr(lang, "缺少授权码", "缺少授權碼", "Auth code required"),
                    _tr(lang, "请先填写授权码再测试。", "請先填寫授權碼再測試。", "Enter an auth code before testing."),
                    ok=_tr(lang, "好", "好", "OK"))
                return
            try:
                send_test_mail(provider, from_addr, auth_code, to_addr, lang=lang)
            except Exception as e:
                _show_alert(
                    _tr(lang, "测试失败", "測試失敗", "Test failed"),
                    _tr(lang, "发送出错：{e}", "傳送出錯：{e}", "Send failed: {e}", e=e),
                    ok=_tr(lang, "好", "好", "OK"))
                return
            _show_alert(
                _tr(lang, "测试成功", "測試成功", "Test succeeded"),
                _tr(lang,
                    "已发送到 {to_addr}，请检查收件箱（含垃圾邮件夹）。",
                    "已寄送到 {to_addr}，請檢查收件匣（含垃圾郵件夾）。",
                    "Sent to {to_addr} — check your inbox (and spam folder).", to_addr=to_addr),
                ok=_tr(lang, "好", "好", "OK"))


try:
    _TabFieldDelegate = objc.lookUpClass("_TabFieldDelegate")
except Exception:
    class _TabFieldDelegate(AppKit.NSObject):
        """输入框之间的 Tab/Shift-Tab 手动接管。

        NSWindow 默认的 nextKeyView/selectNextKeyView_ 机制真机验证完全不
        工作：诊断发现当前 firstResponder（编辑文本框时实际是内部的
        field editor，一个 NSTextView）自己的 nextKeyView 恒为 None——
        AppKit 没有把它同步到被编辑的 NSTextField 自己设置的
        nextKeyView，导致 selectNextKeyView_ 从这个 firstResponder 出发
        找不到下一个视图，Tab 键和程序化调用都没有任何效果。没有查到任何
        公开文档记录过这个行为，只确认了现象、没确认根因，所以放弃修
        AppKit 内部机制，改用这里更底层但完全在自己控制之下的方案——
        NSTextView 会把 Tab 键解释成 insertTab:/insertBacktab: 这两个
        编辑命令，交给它的 delegate（也就是 NSTextField.delegate）通过
        control:textView:doCommandBySelector: 询问要不要自己处理；接管这
        一步，手动 makeFirstResponder_ 切到 chain 里的下一个/上一个字段，
        返回 True 表示"我处理了，不用走你默认的（失效的）逻辑"。"""

        def setChain_(self, chain):
            self.chain = chain

        def setMaskedSecret_withMarker_(self, field, marker):
            """给授权码框设置“已保存”的掩码值。

            掩码只用于表达 Keychain 里已有值，绝不能被当成真实密码提交；
            用户一进入字段就清掉，下一次输入自然成为新的授权码。"""
            self.masked_secret_field = field
            self.masked_secret_marker = marker

        def controlTextDidBeginEditing_(self, notification):
            field = notification.object()
            if (field == getattr(self, "masked_secret_field", None)
                    and field.stringValue() == getattr(self, "masked_secret_marker", None)):
                field.setStringValue_("")

        def control_textView_doCommandBySelector_(self, control, _text_view, selector):
            # PyObjC 既可能把 ObjC 的 SEL 转成字符串，也可能传 objc.selector
            # 对象；后者直接和 "insertTab:" 比较恒为 False，会让真机按下的
            # Tab 被错误地交回失效的 AppKit 默认链。先取 selector 原始字节并
            # 统一解码，两个路径都能可靠识别。
            selector = getattr(selector, "selector", selector)
            if isinstance(selector, bytes):
                selector = selector.decode("ascii")
            if selector not in ("insertTab:", "insertBacktab:"):
                return False
            chain = self.chain
            try:
                idx = chain.index(control)
            except ValueError:
                return False
            step = 1 if selector == "insertTab:" else -1
            nxt = chain[(idx + step) % len(chain)]
            control.window().makeFirstResponder_(nxt)
            return True


_edit_menu_ready = False

def _ensure_edit_menu():
    """LSUIElement=True 的后台 App 没有常规菜单栏，也就没有系统给
    Cmd+A/C/V/X 这些标准编辑快捷键提供分发路径的"编辑"菜单——这些快捷键
    本质上是靠菜单项的 keyEquivalent 触发第一响应者的
    selectAll:/copy:/paste:/cut:，没有菜单项就没有绑定，文本框虽然是标准
    NSTextField，Cmd+A/Cmd+V 却按了没反应（真机验证时用户实测发现的问题，
    之前只用脚本直接改值验证过，没真正按过键盘）。给 NSApp 挂一个带这些
    标准 action 的编辑菜单就行——LSUIElement App 的 mainMenu 不会在屏幕
    顶部显示为可见菜单栏，但它的 keyEquivalent 分发依然生效。

    第一版拿"mainMenu() 是否为 None"判断"要不要跳过"，真机验证发现这个
    判断本身就是错的：这个进程（rumps/PyObjC 运行时）启动时已经自带了一个
    空壳 mainMenu（只有一个空标题的 App 菜单项，没有 Edit 子菜单），从来
    就不是 None，导致 _ensure_edit_menu 一直提前 return，Edit 菜单从没被
    真正加上去。改成用模块级标志位记录"我们自己有没有加过"，且往已有的
    mainMenu 上追加，不整个替换掉——不确定它原来那个空壳菜单项是否有别的
    用途，追加比替换更安全。"""
    global _edit_menu_ready
    if _edit_menu_ready:
        return
    main_menu = AppKit.NSApp.mainMenu()
    if main_menu is None:
        main_menu = AppKit.NSMenu.alloc().init()
        main_menu.addItem_(AppKit.NSMenuItem.alloc().init())  # 占位的 App 菜单项
        AppKit.NSApp.setMainMenu_(main_menu)
    edit_item = AppKit.NSMenuItem.alloc().init()
    edit_menu = AppKit.NSMenu.alloc().initWithTitle_("Edit")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Undo", "undo:", "z")
    redo_item = edit_menu.addItemWithTitle_action_keyEquivalent_("Redo", "redo:", "Z")
    redo_item.setKeyEquivalentModifierMask_(
        AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagShift)
    edit_menu.addItem_(AppKit.NSMenuItem.separatorItem())
    edit_menu.addItemWithTitle_action_keyEquivalent_("Cut", "cut:", "x")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Copy", "copy:", "c")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Paste", "paste:", "v")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Select All", "selectAll:", "a")
    edit_item.setSubmenu_(edit_menu)
    main_menu.addItem_(edit_item)
    _edit_menu_ready = True


def _show_mail_settings_dialog(lang, current_from, current_to, auth_code_saved, mail_settings):
    """邮件通知设置页：账号 / 授权码 / 收件地址 / 启用开关 / 测试按钮全部在
    同一个页面里——原来拆成"菜单里的开关行 + 另一个配置弹窗"两处操作，被
    明确指出是多余的拆分（"点进去一个页面就行了"），这里收敛成一个入口。

    用自定义 NSPanel，不用 NSAlert——NSAlert 的图标/标题占位区域是私有实现
    细节：两轮真机验证都证明"清空/隐藏"这块区域的效果不稳定（同一份代码
    前后两次渲染结果不一致，怀疑是内部视图树的懒加载时序问题），公开 API
    没有任何文档承诺过这块行为，不能作为可靠修复的基础。NSPanel 的每一个
    像素都是自己摆的，图标居中、间距大小全部确定性可控，不依赖任何 AppKit
    私有结构。窗口带标准关闭按钮（styleMask 有 Closable）——通过
    windowShouldClose_ 代理方法保证点击时也会走 stopModal，不会卡在
    runModalForWindow_ 里出不来。

    三个输入框之间的 Tab/Shift-Tab 由 _TabFieldDelegate 手动接管，不用
    AppKit 默认的 nextKeyView/selectNextKeyView_ 机制——真机验证发现那套
    机制在这个窗口里完全不工作（细节见 _TabFieldDelegate 的类文档）。
    Cmd+A/C/V/X 这些标准编辑快捷键靠 _ensure_edit_menu() 补的编辑菜单才
    有效——见那个函数的说明，这个 App 没有常规菜单栏，天生没有这些快捷键
    的分发路径。

    沿用 _show_alert 同一条教训——不用 rumps.Window，这个项目至今没有一处
    用过它，rumps 的弹窗封装（rumps.alert）已经证实在当前 macOS 上会静默
    失效，不能假设 rumps.Window 没有同样的问题（见 lessons）。

    一个页面配置两个服务：邮箱/授权码/收件地址是全局共用，Claude Code 与
    CodeX 分别有自己的通知开关和组件多选。返回
    (from_addr, auth_code, to_addr, settings)；components 和菜单栏状态圆点的
    勾选完全独立。auth_code 留空表示"不改授权码，沿用已存的那份"；用户点
    取消返回 None。"""
    _ensure_edit_menu()
    width, pad_side, pad_top, pad_bottom, gap = 340, 20, 16, 16, 10
    content_w = width - 2 * pad_side
    field_h, icon_size, desc_h = 24, 52, 46
    checkbox_h, test_button_h, button_row_h = 18, 26, 32
    component_title_h = 18
    component_area_h = {
        # +2 = "启用邮件通知（异常/恢复）" + "7天额度提前刷新提醒" 两个开关行
        "claude": component_title_h + checkbox_h * (len(_CLAUDE_STATUS_ALL) + 2),
        "codex": component_title_h + checkbox_h * (len(_CODEX_STATUS_ALL) + 2),
    }
    # 自底向上：按钮行/测试按钮/CodeX 通知组/Claude 通知组/3个输入框/
    # 说明文字/图标。所有高度由同一批常量计算，改一处两边自动同步，不会
    # 出现"算出来的高度"和"实际摆出来的高度"对不上的问题。
    content_h = (pad_top + pad_bottom + button_row_h + test_button_h + checkbox_h
                 + component_area_h["claude"] + component_area_h["codex"]
                 + field_h * 3 + desc_h + icon_size + gap * 9)

    panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        AppKit.NSMakeRect(0, 0, width, content_h),
        AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable,
        AppKit.NSBackingStoreBuffered, False)
    panel.setTitle_(_tr(lang, "邮件通知", "郵件通知", "Mail Notification"))
    panel.center()
    content = panel.contentView()

    def _field(y, placeholder, value="", secure=False):
        cls = AppKit.NSSecureTextField if secure else AppKit.NSTextField
        f = cls.alloc().initWithFrame_(AppKit.NSMakeRect(pad_side, y, content_w, field_h))
        f.setPlaceholderString_(placeholder)
        f.setFont_(AppKit.NSFont.systemFontOfSize_(13))
        f.setBezeled_(True)
        f.setBezelStyle_(AppKit.NSTextFieldRoundedBezel)
        if value:
            f.setStringValue_(value)
        content.addSubview_(f)
        return f

    def _label(y, h, text, align=AppKit.NSTextAlignmentCenter):
        lbl = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect(pad_side, y, content_w, h))
        lbl.setStringValue_(text)
        lbl.setEditable_(False)
        lbl.setBordered_(False)
        lbl.setDrawsBackground_(False)
        lbl.setFont_(AppKit.NSFont.systemFontOfSize_(12))
        lbl.setTextColor_(AppKit.NSColor.secondaryLabelColor())
        lbl.setAlignment_(align)
        lbl.cell().setWraps_(True)
        content.addSubview_(lbl)
        return lbl

    # 自底向上摆——y 是 AppKit 坐标系（0 在窗口内容区底部）。
    y = pad_bottom
    save_w, cancel_w, btn_gap = 88, 88, 12
    save_x = pad_side + content_w - save_w
    cancel_x = save_x - btn_gap - cancel_w
    cancel_btn = AppKit.NSButton.alloc().initWithFrame_(
        AppKit.NSMakeRect(cancel_x, y, cancel_w, button_row_h))
    cancel_btn.setTitle_(_tr(lang, "取消", "取消", "Cancel"))
    cancel_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
    cancel_btn.setKeyEquivalent_("\033")
    content.addSubview_(cancel_btn)
    save_btn = AppKit.NSButton.alloc().initWithFrame_(
        AppKit.NSMakeRect(save_x, y, save_w, button_row_h))
    save_btn.setTitle_(_tr(lang, "保存", "儲存", "Save"))
    save_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
    save_btn.setKeyEquivalent_("\r")
    content.addSubview_(save_btn)
    y += button_row_h + gap

    test_button = AppKit.NSButton.alloc().initWithFrame_(
        AppKit.NSMakeRect(pad_side, y, content_w, test_button_h))
    test_button.setTitle_(_tr(lang, "发送测试邮件", "傳送測試郵件", "Send Test Email"))
    test_button.setBezelStyle_(AppKit.NSBezelStyleRounded)
    content.addSubview_(test_button)
    y += test_button_h + gap

    def _service_group(y, service, title, names):
        """从下向上布局，视觉顺序则是标题→开关→组件列表。

        组件按 names 的反序创建，最终从窗口顶部看仍是官方给出的自然顺序，
        避免先前“标题落在勾选项下方”的反向坐标系布局错误。"""
        current = mail_settings[service]
        buttons = {}
        for name in reversed(names):
            button = AppKit.NSButton.alloc().initWithFrame_(
                AppKit.NSMakeRect(pad_side, y, content_w, checkbox_h))
            button.setButtonType_(AppKit.NSButtonTypeSwitch)
            button.setTitle_(name)
            button.setState_(1 if name in current["components"] else 0)
            content.addSubview_(button)
            buttons[name] = button
            y += checkbox_h
        enabled = AppKit.NSButton.alloc().initWithFrame_(
            AppKit.NSMakeRect(pad_side, y, content_w, checkbox_h))
        enabled.setButtonType_(AppKit.NSButtonTypeSwitch)
        enabled.setTitle_(_tr(
            lang, "启用邮件通知（异常/恢复）", "啟用郵件通知（異常/恢復）",
            "Enable mail notification (outage/recovery)"))
        enabled.setState_(1 if current["enabled"] else 0)
        content.addSubview_(enabled)
        y += checkbox_h
        early_refresh = AppKit.NSButton.alloc().initWithFrame_(
            AppKit.NSMakeRect(pad_side, y, content_w, checkbox_h))
        early_refresh.setButtonType_(AppKit.NSButtonTypeSwitch)
        early_refresh.setTitle_(_tr(
            lang, "7天额度提前刷新提醒", "7天額度提前刷新提醒",
            "7-day quota early refresh alert"))
        early_refresh.setState_(1 if current.get("early_refresh") else 0)
        content.addSubview_(early_refresh)
        y += checkbox_h
        _label(y, component_title_h, title, AppKit.NSTextAlignmentLeft)
        y += component_title_h
        return y, {"enabled": enabled, "early_refresh": early_refresh,
                   "components": buttons, "names": names}

    # 因为 AppKit 坐标原点在底部，先摆视觉上较低的 CodeX 组，再摆 Claude 组。
    y, codex_controls = _service_group(
        y, "codex", _tr(lang, "CodeX 邮件监控的状态组件（至少选一项）",
                         "CodeX 郵件監控的狀態元件（至少選一項）",
                         "CodeX status components to notify for (select at least one)"),
        _CODEX_STATUS_ALL)
    y += gap
    y, claude_controls = _service_group(
        y, "claude", _tr(lang, "Claude Code 邮件监控的状态组件（至少选一项）",
                          "Claude Code 郵件監控的狀態元件（至少選一項）",
                          "Claude Code status components to notify for (select at least one)"),
        _CLAUDE_STATUS_ALL)
    y += gap

    to_field = _field(y, _tr(
        lang, "收件邮箱（留空=发给自己）", "收件郵箱（留空=寄給自己）", "Recipient mailbox (blank = yourself)"),
        current_to)
    y += field_h + gap
    # 不在打开设置页时读取 Keychain：macOS 会因此弹出“解锁钥匙串”授权框，
    # 用户只是查看/修改配置时不该被打断。state 只存“是否已保存”的布尔标记，
    # 不存密码本身；真正读取 Keychain 仍只发生在用户点测试或保存时。
    saved_code_marker = "••••••••" if auth_code_saved else None
    code_field = _field(y, _tr(
        lang, "授权码（留空=沿用已保存的）", "授權碼（留空=沿用已儲存的）", "Auth code (blank = keep saved)"),
        saved_code_marker or "", secure=True)
    y += field_h + gap
    from_field = _field(y, _tr(lang, "发件邮箱", "寄件郵箱", "Sender mailbox"), current_from)
    y += field_h + gap

    _label(y, desc_h, _tr(
        lang,
        "填写你自己的发件邮箱和授权码（不是登录密码）。目前仅支持 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
        "填寫你自己的寄件郵箱和授權碼（不是登入密碼）。目前僅支援 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
        "Enter your own sender mailbox and auth code (not your login password). "
        "Only Gmail / QQ / 163 / 126 / Outlook / iCloud are supported.",
    ))
    y += desc_h + gap

    icon_view = AppKit.NSImageView.alloc().initWithFrame_(
        AppKit.NSMakeRect((width - icon_size) / 2, y, icon_size, icon_size))
    icon_view.setImage_(AppKit.NSApp.applicationIconImage())
    content.addSubview_(icon_view)

    # 三个输入框之间的 Tab/Shift-Tab 手动接管——NSWindow 默认的
    # selectNextKeyView_ 机制真机验证完全不工作（field editor 自己的
    # nextKeyView 恒为 None，AppKit 没有把它同步到 owner 字段设置的
    # nextKeyView，没查到任何公开文档记录过这个行为）。改成拦截
    # insertTab:/insertBacktab: 命令手动切焦点，不依赖 AppKit 内部机制。
    tab_delegate = _TabFieldDelegate.alloc().init()
    tab_delegate.setChain_([from_field, code_field, to_field])
    if saved_code_marker:
        tab_delegate.setMaskedSecret_withMarker_(code_field, saved_code_marker)
    from_field.setDelegate_(tab_delegate)
    code_field.setDelegate_(tab_delegate)
    to_field.setDelegate_(tab_delegate)

    handler = _MailSettingsHandler.alloc().init()
    handler.setup_({"lang": lang, "from": from_field, "code": code_field,
                     "to": to_field,
                     "saved_code_marker": saved_code_marker,
                     "service_controls": {"claude": claude_controls, "codex": codex_controls}})
    test_button.setTarget_(handler)
    test_button.setAction_("testClicked:")
    save_btn.setTarget_(handler)
    save_btn.setAction_("onSave:")
    cancel_btn.setTarget_(handler)
    cancel_btn.setAction_("onCancel:")
    panel.setDelegate_(handler)

    panel.setInitialFirstResponder_(from_field)
    AppKit.NSApp.activateIgnoringOtherApps_(True)
    panel.makeKeyAndOrderFront_(None)
    AppKit.NSApp.runModalForWindow_(panel)
    panel.orderOut_(None)
    return handler.result

def _pick_dmg_asset(assets):
    """从 Release assets[] 里挑出 ai-limit-*.dmg。Gitee 会混入自动生成的
    源码包（v0.3.19.zip/.tar.gz），必须按文件名过滤，不能直接取 assets[0]。
    找不到返回 (None, None)（防御性：某次发版忘了传 DMG 资产）。"""
    for a in assets or []:
        name = a.get("name", "")
        if _DMG_ASSET_RE.match(name):
            return a.get("browser_download_url"), name
    return None, None

def _pick_release_with_dmg_asset(releases):
    """从新到旧扫描 Release 列表，返回第一条带 macOS DMG 资产的版本。

    单平台先发布期间，最新一条 Release 可能只有 Windows 资产；直接取最新
    tag 会让 mac 端错误地提示"有更新"却找不到能下载的 DMG。跳过
    draft/prerelease，保持跟旧版直接调用 releases/latest 时的隐式过滤行为
    一致（详见 docs/reference/lessons.md 2026-08-04 条目）。
    """
    for release in releases or []:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = release.get("tag_name", "").lstrip("v")
        asset_url, asset_name = _pick_dmg_asset(release.get("assets"))
        if asset_url:
            return tag, asset_url, asset_name
    return None, None, None

def _fetch_latest_release_info(timeout=6) -> dict:
    """后台线程调用：查最新 Release tag + DMG 资产下载链接。优先 GitHub；连不上
    （常见于未配代理的用户，GitHub 在国内常被墙）时退到 Gitee（国内可直连）。
    不抛异常，两边都失败才返回 {"error": True}。"""
    import urllib.request

    def _get_json(url):
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "ai-limit-menubar"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def _result_from_releases(releases, source):
        tag, asset_url, asset_name = _pick_release_with_dmg_asset(releases)
        if tag is None:
            return {"error": True}
        return {"latest": tag, "source": source, "asset_url": asset_url, "asset_name": asset_name}

    # 仅测试用：指向本地 file://JSON，覆盖 GitHub/Gitee 两个真实源，用于离线
    # 端到端联调（Stage 3），不发布真实公开 Release 也能走通全流程。
    if _RELEASE_FEED_OVERRIDE:
        try:
            data = _get_json(_RELEASE_FEED_OVERRIDE)
            return _result_from_releases([data], "github")
        except Exception:
            return {"error": True}

    try:
        data = _get_json(_RELEASES_API_URL)
        result = _result_from_releases(data, "github")
        if not result.get("error"):
            return result
    except Exception:
        pass

    try:
        data = _get_json(_GITEE_RELEASES_API_URL)
        result = _result_from_releases(data, "gitee")
        if not result.get("error"):
            return result
    except Exception:
        pass

    return {"error": True}

# ── 一键更新：下载 + 签名公证校验 ────────────────────────────────────────────
# 这两个函数故意设计成不依赖 self，可以脱离整个 rumps App 独立测试
# （见私仓 docs/adr/0004-in-app-auto-update.md 的 Stage 1 测试策略）。

class _UpdateFailed(Exception):
    """下载/校验任一步失败时抛出，被上层统一捕获归一化成
    {"ok": False, "reason": ..., "detail": ...} 结果。"""
    def __init__(self, reason, detail):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")

_MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024  # 硬上限，防止响应异常导致无限写入

def _download_release_dmg(url, dest_dir, timeout=30, total_timeout=600):
    """下载 Release DMG 到 dest_dir/update.dmg。分块读取，Content-Length 存在时
    核对字节数一致，全部写完才 os.replace 原子改名——中断产物（.part）不会被
    误认成下载完成。磁盘空间检查基于 dest_dir 所在卷：标准单卷 Mac 上 tmp 目录
    和 /Applications 是同一个 APFS 容器，检查 dest_dir 足够，不需要分别查两处。"""
    import urllib.request

    dest_dir = pathlib.Path(dest_dir)
    part_path = dest_dir / "update.dmg.part"
    final_path = dest_dir / "update.dmg"

    req = urllib.request.Request(url, headers={"User-Agent": "ai-limit-menubar"})
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except Exception as e:
        raise _UpdateFailed("download_failed", f"无法连接下载地址：{e}") from e

    with resp:
        declared_size = resp.headers.get("Content-Length")
        declared_size = int(declared_size) if declared_size and declared_size.isdigit() else None

        if declared_size:
            need = declared_size * 3
            free = shutil.disk_usage(dest_dir).free
            if free < need:
                raise _UpdateFailed(
                    "insufficient_disk_space",
                    f"磁盘空间不足：需要约 {need // (1024 * 1024)} MB，"
                    f"剩余 {free // (1024 * 1024)} MB",
                )

        start = time.monotonic()
        written = 0
        try:
            with open(part_path, "wb") as f:
                while True:
                    if time.monotonic() - start > total_timeout:
                        raise _UpdateFailed("timeout", "下载耗时过长")
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > _MAX_DOWNLOAD_BYTES:
                        raise _UpdateFailed("download_failed", "下载内容超出预期大小上限")
                    f.write(chunk)
        except _UpdateFailed:
            raise
        except Exception as e:
            raise _UpdateFailed("download_failed", str(e)) from e

    if written == 0:
        raise _UpdateFailed("download_failed", "下载内容为空")
    if declared_size is not None and written != declared_size:
        raise _UpdateFailed(
            "download_failed",
            f"下载字节数不符：期望 {declared_size}，实际 {written}",
        )

    os.replace(part_path, final_path)
    return final_path

def _detach_dmg(mnt_dir, attempts=3):
    for _ in range(attempts):
        proc = subprocess.run(
            ["hdiutil", "detach", str(mnt_dir), "-quiet"],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0:
            return
        time.sleep(1)
    subprocess.run(["hdiutil", "detach", str(mnt_dir), "-quiet", "-force"],
                    capture_output=True, text=True, timeout=30)

def _verify_dmg(dmg_path, expected_version, dest_dir):
    """签名公证三连校验（与 RUNBOOK.md 发版校验同一套标准，不发明新标准）+
    版本号交叉核对。全部通过后把 .app 复制出挂载点（detach 后挂载点内容不再
    可用），返回校验通过的本地 .app 路径。任一步失败抛 _UpdateFailed。"""
    dmg_path = pathlib.Path(dmg_path)
    dest_dir = pathlib.Path(dest_dir)

    proc = subprocess.run(
        ["xcrun", "stapler", "validate", str(dmg_path)],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0 or "The validate action worked!" not in proc.stdout:
        raise _UpdateFailed("stapler_failed", (proc.stdout + proc.stderr).strip()[:500])

    # spctl 的判定输出在 stderr，不是 stdout——实测确认，不能只看 stdout。
    proc = subprocess.run(
        ["spctl", "--assess", "--type", "install", "--verbose", str(dmg_path)],
        capture_output=True, text=True, timeout=30,
    )
    if (proc.returncode != 0
            or "accepted" not in proc.stderr
            or "Notarized Developer ID" not in proc.stderr):
        raise _UpdateFailed("spctl_failed", (proc.stdout + proc.stderr).strip()[:500])

    mnt_dir = dest_dir / "mnt"
    mnt_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["hdiutil", "attach", str(dmg_path), "-mountpoint", str(mnt_dir),
         "-nobrowse", "-readonly", "-quiet"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise _UpdateFailed("mount_failed", (proc.stdout + proc.stderr).strip()[:500])

    try:
        apps = list(mnt_dir.glob("*.app"))  # 不硬编码 "AI Limit.app"，对未来改名更健壮
        if len(apps) != 1:
            raise _UpdateFailed(
                "app_not_found",
                f"挂载点里找到 {len(apps)} 个 .app，期望恰好 1 个",
            )
        mounted_app = apps[0]

        # 只检查签名（Authority=Developer ID Application），不要求内部 .app 自己
        # 也带 "Notarization Ticket=stapled"——标准 sign-and-notarize.sh 流程只
        # staple 外层 DMG，不单独 staple 里面的 .app（实测确认：正常构建的 DMG
        # 挂载后 codesign -dv 内部 .app 没有这一行，只有历史事故修复时额外手工
        # staple 过的那份特殊 DMG 才有）。公证/notarized 这件事已经由上面 DMG
        # 级别的 stapler validate + spctl --assess 判定过，这里不重复要求。
        proc = subprocess.run(
            ["codesign", "-dv", "--verbose=2", str(mounted_app)],
            capture_output=True, text=True, timeout=30,
        )
        combined = proc.stdout + proc.stderr
        if proc.returncode != 0 or "Authority=Developer ID Application" not in combined:
            raise _UpdateFailed("codesign_failed", combined.strip()[:500])

        # 版本号交叉核对：防止资产链接指向错误/过期的包（超出 RUNBOOK 三连，
        # 呼应"额度数据失败不能沿用旧值"同一条原则——不能假装校验通过）。
        proc = subprocess.run(
            ["plutil", "-extract", "CFBundleShortVersionString", "raw",
             str(mounted_app / "Contents/Info.plist")],
            capture_output=True, text=True, timeout=10,
        )
        actual_version = proc.stdout.strip()
        if proc.returncode != 0 or actual_version != expected_version:
            raise _UpdateFailed(
                "version_mismatch",
                f"DMG 内版本号 {actual_version!r} 与预期 {expected_version!r} 不符",
            )

        verified_dir = dest_dir / "verified"
        verified_dir.mkdir(parents=True, exist_ok=True)
        target = verified_dir / mounted_app.name
        shutil.copytree(mounted_app, target, symlinks=True)  # symlinks=True 等价 cp -R
        return target
    finally:
        _detach_dmg(mnt_dir)

def _native_bar(pct, width=4):
    filled = round(max(0, min(100, pct)) / 100 * width)
    return "▰" * filled + "▱" * (width - filled)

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
        # 2026-10-11 新增的语言：相对日期词查译文表；"时间 + 日期"的先后也交给
        # 译文模板（日韩习惯日期在前）。
        day = _i18n.weekday(lang, dt.weekday())
        if days == 0:    wd = _tr(lang, "今天", "今天", "today")
        elif days == 1:  wd = _tr(lang, "明天", "明天", "tomorrow")
        elif days == 2:  wd = _tr(lang, "后天", "後天", "2 days")
        elif next_week:  wd = _tr(lang, "下周{day}", "下週{day}", "next {day}", day=day)
        else:            wd = day
        return _tr(lang, "{day} {time}", "{day} {time}", "{time}  {day}", day=wd, time=f"{dt:%H:%M}")
    # "后/周" vs "後/週"：其余相对日期用字（今天/明天/星期几缩写）简繁同形，
    # 只有这两个字有差异（docs/reference/i18n-glossary-zh-hant.md 已核实）。
    hou, zhou = ("後", "週") if lang == "zh-Hant" else ("后", "周")
    if days == 0:    wd = "今天"
    elif days == 1:  wd = "明天"
    elif days == 2:  wd = f"{hou}天"
    elif next_week:  wd = f"下{zhou}{_ZH_WEEKDAYS[dt.weekday()]}"
    else:            wd = f"{zhou}{_ZH_WEEKDAYS[dt.weekday()]}"
    if len(wd) < 3:
        wd += "　" * (3 - len(wd))
    return f"{wd} {dt:%H:%M}"

def _fmt_reset_epoch(epoch, lang="zh-Hans"):
    try:
        return _fmt_reset_dt(epoch_to_local(int(epoch)), lang)
    except Exception:
        return "?"

def _fmt_reset_iso(iso, lang="zh-Hans"):
    try:
        return _fmt_reset_dt(datetime.datetime.fromisoformat(iso).astimezone(TZ_LOCAL), lang)
    except Exception:
        return "?"

def _fmt_reset_7d_tip(dt, lang):
    """7d 行悬停提示：日期 + 时间点 + 剩余天数小时数。行内只放「周几 时间点」（同 5h 行），
    这段较长的信息放悬停提示以缩窄面板；提示首次出现要等约 1 秒，已知且接受
    （见 docs/reference/lessons.md 2026-10-01 条目）。"""
    now = datetime.datetime.now(TZ_LOCAL)
    secs = max(0, int((dt - now).total_seconds()))
    d, h = secs // 86400, (secs % 86400) // 3600
    date_s = f"{dt.month}/{dt.day} {dt:%H:%M}"
    return _tr(lang, "{date} · 剩{d}天{h}小时", "{date} · 剩{d}天{h}小時", "{date} · {d}d {h}h left",
               date=date_s, d=d, h=h)

def _reset_7d_pair(epoch=None, iso=None, lang="zh-Hans"):
    """返回 (行内文字, 悬停提示)；解析失败 ("?", None)。"""
    try:
        dt = (epoch_to_local(int(epoch)) if iso is None
              else datetime.datetime.fromisoformat(iso).astimezone(TZ_LOCAL))
        return _fmt_reset_dt(dt, lang), _fmt_reset_7d_tip(dt, lang)
    except Exception:
        return "?", None

def _window_shorthand(window_minutes):
    """按窗口实际分钟数生成 "5h"/"7d" 这类短标签，不假设 Codex 固定是 5h+7d 两档。

    2026-07-13 起 OpenAI 后端把 Codex 的 5 小时窗口并入了周窗口——primary_window
    的 limit_window_seconds 变成 604800（7 天），但字段位置仍叫 primary。之前这里
    直接硬编码"primary=5h/secondary=7d"，导致周额度被贴上"5h"标签显示。
    """
    if not window_minutes:
        return None
    hours = window_minutes / 60
    if hours < 24:
        return f"{round(hours) or 1}h"
    return f"{round(hours / 24)}d"

# ── 状态 / 缓存 ──────────────────────────────────────────────────────────────

def _load_state():
    # lang: "auto"（默认）= 跟随系统，每次启动按 NSLocale 实时判定；
    # "zh"/"en" = 用户在菜单里显式选过，永久优先于系统语言。
    state = {"global": "5h", "lang": "auto",
             "bar_services": list(_SERVICES),    # 菜单栏图标显示哪些（不允许全空）
             "panel_services": list(_SERVICES),  # 详情面板显示哪些（允许全空）
             "panel_theme": "auto",
             "bar_style": "both",                # 菜单栏样式：both/number/battery
             "refresh_min": 1,
             "claude_status_components": list(_CLAUDE_STATUS_DEFAULT),  # 允许全空=不显示状态点
             "codex_status_components": list(_CODEX_STATUS_DEFAULT),
             # 邮件通知按服务分别开关，默认都关闭：需要用户先配置邮箱才有意义
             "mail_notify_claude": False, "mail_notify_codex": False,
             # 7 天额度提前刷新提醒，与上面的"异常/恢复"状态通知独立开关
             "mail_notify_claude_early_refresh": False,
             "mail_notify_codex_early_refresh": False,
             "early_refresh_paid_accounts": {},
             # 已确认但尚未成功投递的提前刷新提醒；绝不保存授权码。
             "mail_pending_early_refresh": [],
             # 邮件通知的组件范围与菜单栏状态圆点分离。旧配置没有这一项时以
             # 原来的默认状态组件补齐，保持已启用用户的通知范围不变。
             "mail_notify_claude_components": list(_CLAUDE_STATUS_DEFAULT),
             "mail_notify_codex_components": list(_CODEX_STATUS_DEFAULT),
             # 只表示 Keychain 里是否曾成功写入授权码，不含任何秘密内容；用来
             # 在打开设置页时显示圆点而不触发 Keychain 的解锁提示。
             "mail_auth_code_saved": False,
             # 模型价格入口：用户点开过（=已看过）的新模型 id，红点只对没看过的挂。上限 200 条。
             "models_seen": [], "guard_pinned": False,
             # 账号选择："" = 自动（按浏览器顺序取第一个已登录的）；非空 = 用户在菜单里选定的账号
             # （Claude 存 org ID，Codex 存浏览器名）。label 只用于重启后菜单标题显示，不参与匹配。
             "claude_account": "", "claude_account_label": "",
             "codex_account": "", "codex_account_label": "",
             "mail_from": "", "mail_to": ""}  # 授权码不存这里，存 Keychain（见 usage.mail_*）
    try:
        raw = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if raw.get("global") in _DISPLAY_MODES:
                state["global"] = raw["global"]
            if raw.get("lang") in _LANGS:
                state["lang"] = raw["lang"]
            # 迁移：旧版本只有单一 services 字段，同时充当菜单栏与面板
            legacy = None
            if isinstance(raw.get("services"), list):
                legacy = [s for s in raw["services"] if s in _SERVICES]
            # bar_services 不允许全空：空则忽略，回退到旧 services 或默认
            if isinstance(raw.get("bar_services"), list):
                f = [s for s in raw["bar_services"] if s in _SERVICES]
                if f:
                    state["bar_services"] = f
            elif legacy:
                state["bar_services"] = legacy
            # panel_services 允许全空（用户可只看菜单栏）
            if isinstance(raw.get("panel_services"), list):
                state["panel_services"] = [s for s in raw["panel_services"] if s in _SERVICES]
            elif legacy is not None:
                state["panel_services"] = legacy
            if raw.get("bar_style") in _BAR_STYLES:
                state["bar_style"] = raw["bar_style"]
            if raw.get("panel_theme") in _PANEL_THEMES:
                state["panel_theme"] = raw["panel_theme"]
            if raw.get("refresh_min") in _REFRESH_MINS:
                state["refresh_min"] = raw["refresh_min"]
            if isinstance(raw.get("claude_status_components"), list):
                state["claude_status_components"] = [
                    c for c in raw["claude_status_components"] if c in _CLAUDE_STATUS_ALL]
            if isinstance(raw.get("codex_status_components"), list):
                state["codex_status_components"] = [
                    c for c in raw["codex_status_components"] if c in _CODEX_STATUS_ALL]
            if isinstance(raw.get("mail_notify_claude"), bool):
                state["mail_notify_claude"] = raw["mail_notify_claude"]
            if isinstance(raw.get("mail_notify_codex"), bool):
                state["mail_notify_codex"] = raw["mail_notify_codex"]
            if isinstance(raw.get("mail_notify_claude_early_refresh"), bool):
                state["mail_notify_claude_early_refresh"] = raw["mail_notify_claude_early_refresh"]
            if isinstance(raw.get("mail_notify_codex_early_refresh"), bool):
                state["mail_notify_codex_early_refresh"] = raw["mail_notify_codex_early_refresh"]
            paid_accounts = raw.get("early_refresh_paid_accounts")
            if isinstance(paid_accounts, dict):
                state["early_refresh_paid_accounts"] = {
                    service: paid_accounts[service] for service in _SERVICES
                    if isinstance(paid_accounts.get(service), str)
                }
            if isinstance(raw.get("mail_pending_early_refresh"), list):
                state["mail_pending_early_refresh"] = [
                    event for event in raw["mail_pending_early_refresh"]
                    if isinstance(event, dict)
                    and event.get("service") in _SERVICES
                    and event.get("prev_reset") is not None
                    and event.get("new_reset") is not None
                    and isinstance(event.get("prev_pct"), (int, float))
                    and isinstance(event.get("new_pct"), (int, float))
                ]
            if isinstance(raw.get("mail_notify_claude_components"), list):
                state["mail_notify_claude_components"] = [
                    c for c in raw["mail_notify_claude_components"] if c in _CLAUDE_STATUS_ALL]
            if isinstance(raw.get("mail_notify_codex_components"), list):
                state["mail_notify_codex_components"] = [
                    c for c in raw["mail_notify_codex_components"] if c in _CODEX_STATUS_ALL]
            else:
                # 老版本的邮件通知直接复用状态圆点组件；迁移时拷贝用户当时的
                # 实际选择，不能退回静态默认值后悄悄扩大/缩小通知范围。
                state["mail_notify_codex_components"] = list(state["codex_status_components"])
            if not isinstance(raw.get("mail_notify_claude_components"), list):
                state["mail_notify_claude_components"] = list(state["claude_status_components"])
            if isinstance(raw.get("models_seen"), list):
                state["models_seen"] = [x for x in raw["models_seen"] if isinstance(x, str)][-200:]
            if isinstance(raw.get("guard_pinned"), bool):
                state["guard_pinned"] = raw["guard_pinned"]
            for _k in ("claude_account", "claude_account_label", "codex_account", "codex_account_label"):
                if isinstance(raw.get(_k), str):
                    state[_k] = raw[_k]
            if isinstance(raw.get("mail_from"), str):
                state["mail_from"] = raw["mail_from"]
            if isinstance(raw.get("mail_to"), str):
                state["mail_to"] = raw["mail_to"]
            if isinstance(raw.get("mail_auth_code_saved"), bool):
                state["mail_auth_code_saved"] = raw["mail_auth_code_saved"]
    except Exception:
        pass
    return state

def _save_state(state):
    try:
        _STATE_PATH.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass

def _load_cache():
    try:
        raw = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        age = datetime.datetime.now().timestamp() - float(raw.get("cached_at", 0))
        if age <= _CACHE_TTL:
            return raw.get("claude"), raw.get("codex")
    except Exception:
        pass
    return None, None

def _save_cache(claude, codex):
    try:
        _CACHE_PATH.write_text(
            json.dumps({
                "cached_at": datetime.datetime.now().timestamp(),
                "claude": claude,
                "codex": codex,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass

def _history_snapshot(data):
    if data is None:
        return None
    if isinstance(data, dict) and "error" in data:
        return {"error": str(data.get("error", ""))[:200]}
    if not isinstance(data, dict):
        return None
    return {
        "5h_left": data.get("5h_left"),
        "7d_left": data.get("7d_left"),
        "5h_reset": data.get("5h_reset"),
        "7d_reset": data.get("7d_reset"),
        "plan": data.get("plan"),
    }

def _append_history(claude, codex):
    """保留最近 2 小时菜单栏刷新结果，用于事后解释额度跳变。

    只写归一化后的百分比/重置时间/错误文本，不记录 cookie、组织 ID、原始响应
    或请求头。
    """
    try:
        now = datetime.datetime.now(TZ_LOCAL)
        entry = {
            "ts": now.isoformat(timespec="seconds"),
            "epoch": now.timestamp(),
        }
        if claude is not None:
            entry["claude"] = _history_snapshot(claude)
        if codex is not None:
            entry["codex"] = _history_snapshot(codex)
        if "claude" not in entry and "codex" not in entry:
            return

        cutoff = entry["epoch"] - _HISTORY_RETENTION_SEC
        kept = []
        try:
            for line in _HISTORY_PATH.read_text(encoding="utf-8").splitlines():
                try:
                    old = json.loads(line)
                except Exception:
                    continue
                if float(old.get("epoch", 0)) >= cutoff:
                    kept.append(old)
        except FileNotFoundError:
            pass
        kept.append(entry)
        _HISTORY_PATH.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in kept) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass


_mail_diagnostics_lock = threading.Lock()


def _append_mail_diagnostic(service, event_id, outcome, error_type=None):
    """记录邮件结果以便事后排查；不写邮箱地址、授权码或原始异常文本。

    读-改-写不是原子操作，_refresh_in_progress 已经防止了 _async_refresh
    本身并发重入，这里再加一把锁是给"startup"等其他调用点兜底，避免两次
    写入互相覆盖导致诊断记录静默丢失（2026-09-02 真实发生过，见 lessons.md）。
    """
    with _mail_diagnostics_lock:
        _append_mail_diagnostic_unlocked(service, event_id, outcome, error_type)


def _append_mail_diagnostic_unlocked(service, event_id, outcome, error_type=None):
    try:
        now = datetime.datetime.now(TZ_LOCAL)
        entry = {
            "ts": now.isoformat(timespec="seconds"),
            "epoch": now.timestamp(),
            "service": service,
            "event_id": event_id,
            "outcome": outcome,
        }
        if error_type:
            entry["error_type"] = error_type
        cutoff = entry["epoch"] - _MAIL_DIAGNOSTICS_RETENTION_SEC
        kept = []
        try:
            for line in _MAIL_DIAGNOSTICS_PATH.read_text(encoding="utf-8").splitlines():
                old = json.loads(line)
                if isinstance(old, dict) and float(old.get("epoch", 0)) >= cutoff:
                    kept.append(old)
        except (FileNotFoundError, ValueError, TypeError, json.JSONDecodeError):
            pass
        kept.append(entry)
        _MAIL_DIAGNOSTICS_PATH.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in kept) + "\n",
            encoding="utf-8")
    except Exception:
        # 诊断写入失败不能影响额度刷新或邮件重试。
        pass

# ── 数据获取 ─────────────────────────────────────────────────────────────────

def _fetch_claude(lang):
    import socket, urllib.error
    try:
        data = live_claude_usage()
        five_h = data.get("five_hour") or {}
        seven_d = data.get("seven_day") or {}
        try:
            plan = live_claude_plan()
        except Exception:
            plan = None
        return {
            "5h_left":  int(round(100 - float(five_h.get("utilization", 0)))),
            "7d_left":  int(round(100 - float(seven_d.get("utilization", 0)))),
            "5h_reset": five_h.get("resets_at"),
            "7d_reset": seven_d.get("resets_at"),
            "plan":     plan,
        }
    except ClaudeWebError as e:
        kind = getattr(e, "kind", "generic")
        if kind == "cloudflare":
            msg = _tr(lang, "被拦截，打开用量页勿关", "請開啟用量頁面並保持開啟，以觸發驗證", "Blocked, open Claude usage, keep open")
        elif kind == "auth":
            msg = _tr(lang, "需在浏览器重新登录 claude.ai", "需在瀏覽器重新登入 claude.ai", "Re-login at claude.ai in browser")
        else:
            msg = str(e)
            if "JSON" in msg or "DOCTYPE" in msg or "html" in msg.lower():
                msg = _tr(lang, "网络不可用或需重新登录 claude.ai", "網絡不可用或需重新登入 claude.ai", "Network error or re-login at claude.ai required")
        return {"error": msg}
    except (socket.timeout, TimeoutError):
        return {"error": _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later")}
    except urllib.error.URLError:
        return {"error": _tr(lang, "网络不可用", "網絡不可用", "Network unavailable")}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}

def _fetch_codex(lang):
    import socket, urllib.error
    try:
        _ts, rl = live_codex_web_usage()
        # 按窗口实际时长分类（≤6h 归"短档"，其余归"长档"），不按 primary/secondary
        # 字段位置——2026-07-13 OpenAI 临时移除 5 小时限额后，唯一剩下的窗口出现在
        # primary_window 字段里，但实际时长是 7 天。缺的那一档保留 None，交给渲染层
        # 显示 "?" 占位，而不是隐藏整行：官方说明是"temporarily"，随时可能恢复，
        # 隐藏/复现整行会让菜单栏布局跟着 OpenAI 开关这个限额忽隐忽现。
        short_win, long_win = _classify_codex_windows(rl)
        return {
            "5h_left":  int(round(100 - short_win.get("used_percent", 0))) if short_win else None,
            "7d_left":  int(round(100 - long_win.get("used_percent", 0))) if long_win else None,
            "5h_reset": short_win.get("resets_at") if short_win else None,
            "7d_reset": long_win.get("resets_at") if long_win else None,
            "5h_label": _window_shorthand(short_win.get("window_minutes")) if short_win else "5h",
            "7d_label": _window_shorthand(long_win.get("window_minutes")) if long_win else "7d",
            "plan":     rl.get("plan_type") or "?",
        }
    except CodexAuthError:
        return {"error": _tr(lang,
            "无 Codex 权限（可能未订阅或需重新登录）",
            "無 Codex 權限（可能未訂閱或需重新登入）",
            "No Codex access (subscription required or re-login needed)")}
    except CodexWebError as e:
        msg = str(e)
        if "timed out" in msg or "urlopen" in msg:
            msg = _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later")
        return {"error": msg}
    except (socket.timeout, TimeoutError):
        return {"error": _tr(lang, "网络超时，请稍后重试", "網絡超時，請稍後重試", "Network timeout, please retry later")}
    except urllib.error.URLError:
        return {"error": _tr(lang, "网络不可用", "網絡不可用", "Network unavailable")}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}

def _fetch_status(components_url):
    """包一层 usage.fetch_status_components：把失败的 None 转成字符串 "unknown"，
    跟"服务被禁用没抓"用的 None 区分开——调用方看到 "unknown" 就必须显示 ❓，
    看到 None 就维持上次的值（服务被禁用，不是失败）。"""
    components = fetch_status_components(components_url)
    return components if components is not None else "unknown"

# ── AppKit 辅助 ───────────────────────────────────────────────────────────────

def _status_button(app):
    """返回 NSStatusItem.button()；rumps 在不同版本里把它存在不同属性下。"""
    # 已知 rumps 0.4 在 _nsapp.nsstatusitem，但版本间不一致；做一次探测
    candidates = ("_status_item", "_status_bar_item", "_nsstatusitem")
    for attr in candidates:
        item = getattr(app, attr, None)
        if item and hasattr(item, "button"):
            return item.button()
    # rumps 0.4.x 路径：app._nsapp.nsstatusitem
    nsapp = getattr(app, "_nsapp", None)
    if nsapp is not None:
        item = getattr(nsapp, "nsstatusitem", None)
        if item and hasattr(item, "button"):
            return item.button()
    # 兜底：扫一遍 app 所有属性，找一个 .button() 看起来对的
    for name in dir(app):
        if name.startswith("__"):
            continue
        try:
            item = getattr(app, name)
        except Exception:
            continue
        if item is not None and hasattr(item, "button") and callable(getattr(item, "button", None)):
            try:
                btn = item.button()
                if hasattr(btn, "setTitle_") and hasattr(btn, "setImage_"):
                    return btn
            except Exception:
                continue
    return None


def _set_bar_title(app, text):
    """纯文字标题（用作 SF Symbol 不可用时的兜底）。"""
    btn = _status_button(app)
    if btn is not None:
        btn.setImage_(None)
        btn.setAttributedTitle_(AppKit.NSAttributedString.alloc().initWithString_(""))
        btn.setTitle_(text)
        btn.setImagePosition_(0)  # NSNoImage
        return
    app.title = text


def _sf_battery_image(pct, point_size=14):
    """返回对应百分比的 SF Symbol 电池 NSImage（5 档量化）。

    粒度：0(<13) / 25 / 50 / 75 / 100(≥88)。
    不在这里上色——会作为 template 一起整合进 composite，由 AppKit 在状态
    栏上下文里和系统 Wi-Fi、电池等一起决定实际颜色（vibrancy/明暗自适应）。
    """
    if pct >= 88:
        name = "battery.100"
    elif pct >= 63:
        name = "battery.75"
    elif pct >= 38:
        name = "battery.50"
    elif pct >= 13:
        name = "battery.25"
    else:
        name = "battery.0"
    img = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    if img is None:
        return None
    cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
        point_size, AppKit.NSFontWeightMedium
    )
    return img.imageWithSymbolConfiguration_(cfg)


def _battery_attachment(pct, font):
    """SF Symbol 电池包成 NSTextAttachment，可塞进 NSAttributedString 里跟文字一行排。

    image 设 template，菜单栏会把它当系统图标处理（vibrancy + 亮暗自适应），
    跟 Wi-Fi / 系统电池图标在同一渲染通道。
    """
    bat = _sf_battery_image(pct)
    if bat is None:
        return None
    bat.setTemplate_(True)
    attach = AppKit.NSTextAttachment.alloc().init()
    attach.setImage_(bat)
    sz = bat.size()
    # 垂直微调：让电池中线大致对齐文字中线
    y_offset = (font.capHeight() - sz.height) / 2
    attach.setBounds_(AppKit.NSMakeRect(0, y_offset, sz.width, sz.height))
    return AppKit.NSAttributedString.attributedStringWithAttachment_(attach)


def _nscolor_from_hex(hex_color):
    raw = hex_color.lstrip("#")
    try:
        r = int(raw[0:2], 16) / 255
        g = int(raw[2:4], 16) / 255
        b = int(raw[4:6], 16) / 255
    except Exception:
        r = g = b = 0.6
    return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)


def _status_dot_attachment(status, font):
    size = 9.0
    img = AppKit.NSImage.alloc().initWithSize_(AppKit.NSMakeSize(size, size))
    img.lockFocus()
    color = _nscolor_from_hex(_STATUS_COLORS.get(status, _STATUS_COLORS["unknown"]))
    color.setFill()
    AppKit.NSBezierPath.bezierPathWithOvalInRect_(
        AppKit.NSMakeRect(0, 0, size, size)
    ).fill()
    img.unlockFocus()

    attach = AppKit.NSTextAttachment.alloc().init()
    attach.setImage_(img)
    y_offset = (font.capHeight() - size) / 2
    attach.setBounds_(AppKit.NSMakeRect(0, y_offset, size, size))
    return AppKit.NSAttributedString.attributedStringWithAttachment_(attach)


def _new_badge_attachment(label, font):
    """蓝色小胶囊 + 白色文字（如「新」/「New」）。画成图片而不是给文字上色：菜单项高亮时
    文字会自动反色，带显式颜色的文字在高亮的蓝色背景上会看不见，图片不受影响。"""
    text_font = AppKit.NSFont.boldSystemFontOfSize_(9.5)
    attrs = {AppKit.NSFontAttributeName: text_font,
             AppKit.NSForegroundColorAttributeName: AppKit.NSColor.whiteColor()}
    ns_label = AppKit.NSString.stringWithString_(label)
    text_size = ns_label.sizeWithAttributes_(attrs)
    w, h = text_size.width + 10.0, 14.0
    img = AppKit.NSImage.alloc().initWithSize_(AppKit.NSMakeSize(w, h))
    img.lockFocus()
    _nscolor_from_hex(_NEW_BADGE_COLOR).setFill()
    AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        AppKit.NSMakeRect(0, 0, w, h), h / 2, h / 2).fill()
    ns_label.drawAtPoint_withAttributes_(
        AppKit.NSMakePoint(5.0, (h - text_size.height) / 2), attrs)
    img.unlockFocus()
    attach = AppKit.NSTextAttachment.alloc().init()
    attach.setImage_(img)
    attach.setBounds_(AppKit.NSMakeRect(0, (font.capHeight() - h) / 2, w, h))
    return AppKit.NSAttributedString.attributedStringWithAttachment_(attach)


def _render_attributed_title(items, style="both"):
    """构建状态栏 attributed title：文字交给 NSStatusBarButton 原生渲染（拿到
    系统 vibrancy 和亮暗自适应），电池作为内联 template image 附件。

    旧方案是把整条画成位图（NSImage.lockFocus + labelColor），但 bitmap 里
    的文字是一次性栅格化的灰度，拿不到状态栏文字的 vibrancy，视觉上比系统
    时钟、菜单文字偏暗。
    """
    font = AppKit.NSFont.menuBarFontOfSize_(0)
    text_attrs = {AppKit.NSFontAttributeName: font}
    mas = AppKit.NSMutableAttributedString.alloc().init()

    def append_text(s):
        mas.appendAttributedString_(
            AppKit.NSAttributedString.alloc().initWithString_attributes_(s, text_attrs)
        )

    for i, (label, pct, err) in enumerate(items):
        prefix = "  " if i > 0 else ""
        if err == "loading":   # 切换账号后等新数据：中性省略号，不是 ⚠️
            append_text(f"{prefix}{label} …")
            continue
        if err:
            append_text(f"{prefix}{label} ⚠️")
            continue
        if style == "number":
            append_text(f"{prefix}{label} {pct}%")
        elif style == "battery":
            append_text(f"{prefix}{label} ")
            bat_attach = _battery_attachment(pct, font)
            if bat_attach is not None:
                mas.appendAttributedString_(bat_attach)
        else:  # both：数字 + 电池
            append_text(f"{prefix}{label} {pct}% ")
            bat_attach = _battery_attachment(pct, font)
            if bat_attach is not None:
                mas.appendAttributedString_(bat_attach)

    if mas.length() == 0:
        # 冷启动还没抓到数据：菜单栏不允许全空，故空列表只可能是加载态，
        # 显示中性「加载中」省略号，不要用 ⚠️（那是真·抓取失败的语义）
        append_text("ai-limit…")
    return mas


def _set_bar_with_batteries(app, items, style="both"):
    """把 attributed title（文字 + 电池附件）安到状态栏按钮上。"""
    btn = _status_button(app)
    if btn is None:
        raise RuntimeError("no status button")
    btn.setImage_(None)
    btn.setTitle_("")
    btn.setAttributedTitle_(_render_attributed_title(items, style))

def _noop(_):
    """无副作用 callback，仅用于让 macOS 把无动作菜单项也按常规文字色渲染。
    AppKit 会把 NSMenuItem.target=nil 的项自动灰化，setEnabled_(True) 也救不了；
    挂一个真实 callback（哪怕什么都不做）才会让 macOS 视为正常项。"""
    pass


def _disable(menu_item):
    """让菜单项显式灰色（仅用于'上次刷新'这种刻意的次要信息）。"""
    menu_item._menuitem.setEnabled_(False)
    return menu_item


def _inert(menu_item):
    """挂 no-op callback，让 macOS 按常规文字色渲染（不灰），点击无效果。"""
    menu_item.set_callback(_noop)
    return menu_item

def _status_info(raw, selected, lang):
    """算父行要贴右边的状态信息：'状态 + 小圆点'，不带组件名（具体是哪个组件
    点开子菜单看），没有可显示内容时返回空串。

    raw: None(还没抓到，冷启动瞬间)/ "unknown"(抓取失败) / list(成功，全量组件)
    selected: 用户在子菜单里勾选的组件名列表，允许为空（不显示状态点）
    "状态/Status" 前缀：不加的话圆点容易被误认成额度充足的信号，跟同一面板
    里的百分比数字混淆。
    """
    if not selected or raw is None:
        return None
    label = _tr(lang, "状态", "狀態", "Status")
    result = None if raw == "unknown" else worst_status(raw, selected)
    if result is None:
        return label, "unknown"
    status, _name = result
    return label, status


_RIGHT_TAB_MIN_GAP = 16.0


def _right_tab_x(base_text, right, font):
    """右对齐 tab stop 的坐标。默认就是 _STATUS_RIGHT_TAB_X（中英文真机实测值，
    不动）；只有「左边文字 + 间距 + 右边内容」放不下时才往右推——2026-10-11
    加日文后实测：「Claude Code プラン：Pro」超过 222pt，tab stop 落在左边文字
    末尾之前就失效，「ステータス」直接粘在「Pro」后面。德/俄等长文本语言同理，
    宁可让菜单变宽，也不能让两段文字粘连。right 是右侧完整的 attributed string
    （含状态圆点/「新」徽章图片），一并量宽。"""
    left = AppKit.NSAttributedString.alloc().initWithString_attributes_(
        base_text, {AppKit.NSFontAttributeName: font})
    need = left.size().width + _RIGHT_TAB_MIN_GAP + right.size().width
    return max(float(_STATUS_RIGHT_TAB_X), need)


def _set_header_title(menu_item, base_text, status_info):
    """父行标题：base_text 靠左正常渲染；status_info（若非空）用 attributed
    string 的右对齐 tab stop 贴到 _STATUS_RIGHT_TAB_X 这个固定坐标。

    为什么不用普通 title + 多个 '\\t'：左 tab 只会跳到"当前文字末尾之后的
    第 N 个 tab stop"，base_text 长度一变（"Pro" vs "Plus"）落点就跟着漂移，
    两行对不齐；而且为了够到右边，塞多个 tab 会把 NSMenu 的自适应宽度顶大
    （踩过这个坑，菜单变得很宽）。右对齐 tab stop 是绝对坐标，不看前面文字
    多长都精确落在同一列，且不会撑宽菜单。
    """
    ns_item = menu_item._menuitem
    if not status_info:
        ns_item.setAttributedTitle_(None)
        menu_item.title = base_text
        return
    status_label, status = status_info
    font = AppKit.NSFont.menuFontOfSize_(0)
    dot = _status_dot_attachment(status, font)
    right = AppKit.NSMutableAttributedString.alloc().initWithString_attributes_(
        f"{status_label} ", {AppKit.NSFontAttributeName: font})
    right.appendAttributedString_(dot)
    para = AppKit.NSMutableParagraphStyle.alloc().init()
    tab = AppKit.NSTextTab.alloc().initWithTextAlignment_location_options_(
        AppKit.NSTextAlignmentRight, _right_tab_x(base_text, right, font), {}
    )
    para.setTabStops_([tab])
    attrs = {
        AppKit.NSParagraphStyleAttributeName: para,
        AppKit.NSFontAttributeName: font,
    }
    attributed = AppKit.NSMutableAttributedString.alloc().init()
    attributed.appendAttributedString_(
        AppKit.NSAttributedString.alloc().initWithString_attributes_(
            f"{base_text}\t{status_label} ", attrs)
    )
    attributed.appendAttributedString_(dot)
    ns_item.setAttributedTitle_(attributed)


_ERROR_ROW_MAX_WIDTH = 210.0
# 异常态详情行（⚠️ 出现时）的安全像素宽度上限，必须小于 _MENU_MIN_WIDTH（290pt）。
# NSMenu 没有 maximumWidth，宽度由"最宽的那一行菜单项"自适应撑出来；正常态的
# _detail_text / _set_header_title 都靠固定 tab-stop/字符预算精心控制过，不会超；
# 但异常态曾经只按字符数 [:60] 截断错误文案，跟真实渲染像素宽度无关——英文错误
# 句（如 "No Codex access (subscription required or re-login needed)"）实际渲染
# 宽度远超 290pt，导致面板在报错时明显变宽。
#
# 这个值不是"文字宽度"本身的安全上限，而是"文字宽度 + NSMenuItem 自身的图标/
# 勾选栏/边距开销"之后仍要落在 290pt 内的预算——实测这部分开销约 58~60pt（同样的
# 文字用 NSAttributedString 量出的宽度和最终 NSMenu 真实宽度对不上，差的就是这个
# 开销）。第一版直接把 250pt 当成文字宽度上限，忽略了这部分开销，导致报错文案裁到
# 250pt 时，整行实际还是把菜单撑到了 306~312pt——比正常态的 290pt 宽一截，用户截图
# 实测能看出来（对比两张图左边缘对不齐）。这版改成 210pt 是实测二分找出来的安全值
# （220pt 实测仍是 290pt，235pt 实测变成 293pt，超了）。改这个值前必须用真机截图或
# `size of menu 1 of menu bar item` 直接量 NSMenu 真实宽度核对，不能只算文字宽度。

def _fit_error_text(prefix, text, max_width=_ERROR_ROW_MAX_WIDTH):
    """把异常态提示文案按真实像素宽度（而非字符数）裁尾并加省略号，
    确保这一行绝不会比正常态更宽、撑大整个下拉菜单。"""
    font = AppKit.NSFont.menuFontOfSize_(0)
    attrs = {AppKit.NSFontAttributeName: font}

    def _width(s):
        return AppKit.NSAttributedString.alloc().initWithString_attributes_(
            s, attrs
        ).size().width

    full = prefix + text
    if _width(full) <= max_width:
        return full
    lo, hi = 0, len(text)
    best = prefix + "…"
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = prefix + text[:mid].rstrip() + "…"
        if _width(candidate) <= max_width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _detail_text(mode, pct, reset, lang):
    # U+2007 figure space = same pixel width as a digit; prevents tab-stop drift
    # when single-digit pct gets 2 ASCII spaces (narrower than 2 digits)
    fig = " "
    # pct=None：该档窗口这次没有数据（如被 OpenAI 临时移除），显示 "?" 占位，
    # 不能 str(None) 变成字面 "None%"
    pct_str = "?" if pct is None else str(pct)
    pct_padded = pct_str.rjust(3, fig)
    left = _tr(lang, "剩余", "剩餘", "left   ")
    return f"  {mode}\t{pct_padded}% {left}\t↻ {reset}"

# ── 主 App ────────────────────────────────────────────────────────────────────

class AiLimitApp(rumps.App):
    def __init__(self):
        super().__init__("…", quit_button=None)
        self._state = _load_state()
        for _svc in _SERVICES:
            set_account_preference(_svc, self._state.get(f"{_svc}_account", ""))
        # 账号检测结果：None=本次运行还没检测过（菜单里只显示"自动"和已选账号）。
        # 检测会读所有浏览器的 cookie（首次可能弹钥匙串授权框），只在用户点菜单时触发，不自动跑。
        self._accounts = {svc: None for svc in _SERVICES}
        # 被系统权限拦住读不了数据的浏览器：后台线程每轮刷新时更新 _blocked_browsers，
        # 主线程的 _apply_pending 发现与 _blocked_shown 不同就重画账号菜单里的提示。
        self._blocked_browsers = []
        self._blocked_shown = []
        # 切换账号后的刷新：
        #   _loading      正在等新账号数据的服务（界面显示"…"，只在主线程读写）
        #   _acct_gen     每次切换 +1；后台线程抓取前后对比，代号变了说明这份数据来自旧账号，直接丢弃
        #   _rerun_*      切换时正好有一轮刷新在跑：登记"跑完补一轮"，不丢请求
        self._loading = set()
        self._acct_gen = {svc: 0 for svc in _SERVICES}
        self._rerun_lock = threading.Lock()
        self._rerun_services = set()
        self._scanning = set()
        self._scan_pending = {}
        self._scan_lock = threading.Lock()
        self._claude = None
        self._codex  = None
        # 服务状态（Statuspage 组件列表原始数据）：None=还没抓到，"unknown"=抓取失败，
        # list=成功。不像 self._claude/_codex 那样在禁用时保留旧值就够——失败要显式
        # 展示 unknown，不能沿用上一次的颜色（同额度数据不兜底旧值的原则）。
        self._claude_status_raw = None
        self._codex_status_raw  = None
        # 邮件通知去抖用的"上一次已知状态"：只在后台线程（_async_refresh）里
        # 读写，跟状态轮询同一条线程，不需要额外加锁。None=还没有基准值，
        # 冷启动那一次不发通知（见 usage.should_notify_status_change）。
        self._claude_last_status = None
        self._codex_last_status  = None
        # 7 天额度"提前刷新"检测用的基准值：(reset_at, left_pct)；None=冷启动。
        # 跟状态通知同一条后台线程读写，不需要额外加锁。_candidate 存疑似命中
        # 但还没连续两轮轮询确认的值，避免一次接口抖动被误判成真事件——确认
        # 前 baseline 不更新，下一轮拿同一个基准再判一次（见 _maybe_notify_early_refresh）。
        self._claude_7d_baseline = None
        self._codex_7d_baseline  = None
        self._claude_7d_candidate = None
        self._codex_7d_candidate  = None
        # 授权码正常只在用户主动保存/测试设置时从 Keychain 取一次，随后仅
        # 保存在当前进程内供后台通知使用；状态轮询绝不能自行读 Keychain，
        # 否则异常发生时可能在用户毫无预期的情况下弹出 macOS 钥匙串授权框。
        # 启动时额外读一次是例外，见 _load_session_auth_code_on_startup。
        self._mail_auth_code = None
        self._load_session_auth_code_on_startup()
        # 后台线程把抓取结果放这里，由主线程的 _apply_pending 定时器接力
        self._pending = None
        self._pending_lock = threading.Lock()
        # 邮件投递绝不能占住额度抓取线程。IMAP/SMTP 是外部网络 I/O，哪怕服务端
        # 永远不返回，也只能让当前这封通知留在待发队列，不能让菜单栏继续挂着
        # 上一次额度。这个锁让同一时刻只投递一批，避免两个投递线程对同一封信
        # 并发查询/发送；跟 _refresh_in_progress 是两条独立的职责边界。
        self._mail_delivery_in_progress = threading.Lock()
        self._mail_pending_lock = threading.Lock()
        # 防止额度抓取并发重入。邮件 I/O 有独立投递锁，绝不能重新塞回这里：
        # 2026-09-10 真机 IMAP 查询卡死时，旧实现让整个刷新线程停住，菜单栏
        # 持续展示已过期的 100% 额度。
        self._refresh_in_progress = threading.Lock()
        # 检查更新：同样模式，后台线程查完放这里，_apply_pending 接力弹窗
        self._update_checking = False
        self._update_pending = None
        self._update_lock = threading.Lock()
        # 一键更新（下载+校验）：同样的后台线程写变量+锁 -> 主线程轮询模式
        self._updating = False
        self._download_pending = None
        self._download_lock = threading.Lock()
        # 模型价格入口：独立后台线程，绝不占用额度抓取线程，也不在主线程做网络 I/O。
        # None=还没抓到；"unknown"=抓取失败；dict=成功。失败/过期都不挂红点（不用旧值兜底）。
        self._models_feed = None
        self._models_pending = None
        self._models_lock = threading.Lock()
        self._models_fetching = False
        self._models_next_fetch = 0.0
        self._guard_busy = False
        self._guard_session = None
        self._guard_cleanup_required = False
        self._guard_lifecycle_lock = threading.Lock()
        self._guard_closing = False
        self._guard_mark_next = 0.0
        self._last_refresh_str = "…"   # 折进刷新频率子菜单标题，无单独菜单行
        self._build_menu()
        # 自动刷新定时器手动管理（间隔可在运行时按用户选择的频率重建），
        # 不用 @rumps.timer 装饰器——那是静态绑定，改不了间隔。
        self._auto_timer = rumps.Timer(self._auto_refresh, self._refresh_sec())
        self._auto_timer.start()
        if _guard_component_bundle() is not None:
            threading.Thread(target=self._resume_managed_guard, daemon=True).start()

    def _load_session_auth_code_on_startup(self):
        """App 进程启动这一刻（不是后台轮询期间）尝试从 Keychain 加载一次
        已保存的邮件授权码，填充 self._mail_auth_code。

        跟"状态轮询绝不自行读 Keychain"（见 __init__ 里的注释）不是同一
        条规则的例外，而是两种不同风险：轮询期间弹窗是用户毫无预期的时刻
        弹出系统对话框；这里发生在应用刚启动、用户预期它正在初始化的窗口
        内。2026-08-30 真实发生过 App 连续运行两天未重启，内存里的授权码
        一直是空，CodeX 提前刷新触发通知却因为拿不到授权码、重试耗尽也没
        能发出提醒——加这一步就是为了避免"App 不重启，邮件通知就一直失效
        且用户毫无感知"这种情况。读取失败（含 Keychain 异常）时保持 None，
        跟未保存过等价，不额外弹提示。加载结果（不含邮箱地址/授权码本身）
        记进邮件诊断日志，这样"这次启动到底有没有拿到授权码"不用等到真实
        提前刷新事件触发失败才能事后推断，可以直接查日志确认。"""
        from_addr = (self._state.get("mail_from") or "").strip()
        if from_addr and self._state.get("mail_auth_code_saved", False):
            self._mail_auth_code, err_type = mail_get_auth_code_ex(from_addr)
            outcome = "startup_auth_code_loaded" if self._mail_auth_code else "startup_auth_code_empty"
            _append_mail_diagnostic("startup", "mail_auth_code_load", outcome, err_type)

    def _refresh_sec(self):
        return self._state.get("refresh_min", 1) * 60

    def _lang(self):
        """当前生效语言：菜单里选了简体/繁体/English 就用该选择（持久化覆盖），
        选"跟随系统"（或旧状态文件没有该字段）则每次启动按 NSLocale 实时判定——
        不把检测结果写回 state，避免被其他偏好的保存操作连带固化成"伪用户选择"。
        旧版偏好文件里的二态值 "zh"（改造前只有 zh/en）向后兼容映射到简体。"""
        choice = self._state["lang"]
        if choice == "zh":
            return "zh-Hans"
        return choice if choice in _i18n.LANGS else _SYSTEM_LANG

    # ── 菜单构建 ──────────────────────────────────────────────────────────────

    def _build_status_submenu(self, header, service, all_names, page_url, items_out):
        """给 header 挂子菜单：第一行跳转官方 status 页，然后是可勾选组件列表，
        一行灰字提示多选规则，最后是这个服务自己的邮件通知入口——单独一行
        "邮件通知..."，点开是一个完整设置页（账号/授权码/收件地址/启用开关/
        测试按钮都在同一个弹窗里），不再拆成"开关行+配置行"两个独立菜单项。
        items_out 是外部传入的空 dict，用来收 name→MenuItem 方便后续
        _update_status_checks 刷新勾选标记。返回 (open_item, hint_item)。

        两个服务入口都打开同一个全局邮件设置页：账号/授权码/收件地址只配
        一次，Claude 和 CodeX 的开关与组件多选仍各自独立。"""
        open_item = rumps.MenuItem("", callback=lambda _: webbrowser.open(page_url))
        header.add(open_item)
        header.add(None)
        for name in all_names:
            it = rumps.MenuItem(name, callback=self._make_toggle_status(service, name))
            items_out[name] = it
            header.add(it)
        hint_item = _disable(rumps.MenuItem(""))
        header.add(hint_item)
        # 分隔线放在"提示"和"邮件通知"之间，不放在"勾选列表"和"提示"之间——
        # 提示是对上面勾选列表的说明，跟它是一组，邮件通知是完全不同的功能，
        # 该被分隔线分到独立的一段。
        header.add(None)
        mail_item = rumps.MenuItem("", callback=lambda _: self._open_mail_settings())
        header.add(mail_item)
        setattr(self, f"_{service}_mail_item", mail_item)
        return open_item, hint_item

    def _make_toggle_status(self, service, name):
        return lambda _: self._toggle_status_component(service, name)

    def _toggle_status_component(self, service, name):
        key = f"{service}_status_components"
        all_names = _CLAUDE_STATUS_ALL if service == "claude" else _CODEX_STATUS_ALL
        sel = set(self._state.get(key) or [])
        if name in sel:
            sel.discard(name)
        else:
            sel.add(name)
        # 存回去时按固定顺序排，跟 worst_status 的并列取舍规则保持一致，
        # 不依赖用户勾选的先后手序
        self._state[key] = [n for n in all_names if n in sel]
        _save_state(self._state)
        self._update_status_checks()
        self._render()

    def _update_status_checks(self):
        lang = self._lang()
        for service, items, key in (
            ("claude", self._claude_status_items, "claude_status_components"),
            ("codex", self._codex_status_items, "codex_status_components"),
        ):
            sel = self._state.get(key) or []
            for name, item in items.items():
                label = _tr(lang, *_STATUS_CHECKBOX_LABEL.get(name, (name, name, name)))
                item.title = ("✓ " if name in sel else "  ") + label
        self._claude_status_open.title = _tr(lang, "打开 Claude Status 页", "開啟 Claude Status 頁", "Open Claude Status page")
        self._codex_status_open.title  = _tr(lang, "打开 OpenAI Status 页", "開啟 OpenAI Status 頁", "Open OpenAI Status page")
        hint = _tr(lang, "多选时显示最差状态", "多選時顯示最差狀態", "Worst selected status is shown")
        self._claude_status_hint.title = hint
        self._codex_status_hint.title  = hint
        self._update_mail_checks()

    def _update_mail_checks(self):
        lang = self._lang()
        for service in ("claude", "codex"):
            enabled = self._state.get(f"mail_notify_{service}", False)
            item = getattr(self, f"_{service}_mail_item")
            item.title = ("✓ " if enabled else "  ") + _tr(
                lang, "邮件通知...", "郵件通知...", "Mail notification...")

    def _build_menu(self):
        lang = self._lang()

        # Claude 区块（详情行挂 no-op callback 避免 macOS 自动灰化；段头改成子菜单
        # 入口后不需要——挂了子菜单的 NSMenuItem 本身就不会被灰化，也不能再有
        # 独立点击动作，跳转链接挪进子菜单第一行）
        self._claude_header = rumps.MenuItem("Claude Code")
        self._claude_5h     = _inert(rumps.MenuItem("  5h  …"))
        self._claude_7d     = _inert(rumps.MenuItem("  7d  …"))
        self._claude_status_items = {}
        self._claude_status_open, self._claude_status_hint = self._build_status_submenu(
            self._claude_header, "claude", _CLAUDE_STATUS_ALL,
            CLAUDE_STATUS_PAGE_URL, self._claude_status_items)

        # CodeX 区块
        self._codex_header = rumps.MenuItem("CodeX")
        self._codex_5h     = _inert(rumps.MenuItem("  5h  …"))
        self._codex_7d     = _inert(rumps.MenuItem("  7d  …"))
        self._codex_status_items = {}
        self._codex_status_open, self._codex_status_hint = self._build_status_submenu(
            self._codex_header, "codex", _CODEX_STATUS_ALL,
            CODEX_STATUS_PAGE_URL, self._codex_status_items)

        # 刷新频率子菜单（1–5 分钟单选）。标题同时携带"上次刷新"时间，
        # 二者合一行——NSMenu 每个 item 自占一行，无法两项共行。
        self._rate_items = {}
        self._rate_menu = rumps.MenuItem("")
        for m in _REFRESH_MINS:
            it = rumps.MenuItem("", callback=self._make_set_rate(m))
            self._rate_items[m] = it
            self._rate_menu.add(it)

        # 账号选择放在各服务段头（"Claude Code 方案…"那行）的二级菜单最上面，
        # 由 _rebuild_account_menu 动态插入；这里记录已插入的条目，重建时先摘掉旧的。
        self._acct_ns = {svc: [] for svc in _SERVICES}       # 已插入的 NSMenuItem（含分隔线）
        self._acct_wrappers = {svc: [] for svc in _SERVICES}  # 保活 rumps.MenuItem（回调映射靠它）

        # 菜单栏显示子菜单
        self._mode_5h = rumps.MenuItem(_tr(lang, "5 小时", "5 小時", "5 hours"),
                                       callback=self._set_mode_5h)
        self._mode_7d = rumps.MenuItem(_tr(lang, "7 天", "7 天", "7 days"),
                                       callback=self._set_mode_7d)
        mode_label = _tr(lang, "菜单栏显示周期", "選單列顯示週期", "Menu bar period")
        self._mode_menu = rumps.MenuItem(mode_label)
        self._mode_menu.add(self._mode_5h)
        self._mode_menu.add(self._mode_7d)

        # 语言子菜单——父行标题固定双语"语言 Language"，见 _update_lang_checks 注释
        self._lang_auto    = rumps.MenuItem("跟随系统 Follow System", callback=lambda _: self._set_lang("auto"))
        self._lang_items = {
            code: rumps.MenuItem(_i18n.NATIVE_NAMES[code],
                                 callback=lambda _, code=code: self._set_lang(code))
            for code in _i18n.LANGS
        }
        self._lang_menu = rumps.MenuItem("语言 Language")
        self._lang_menu.add(self._lang_auto)
        for item in self._lang_items.values():
            self._lang_menu.add(item)

        # 菜单栏图标子菜单：显示哪些服务 + 样式（数字+电池 / 仅数字 / 仅电池）
        self._bar_claude = rumps.MenuItem("Claude Code", callback=self._toggle_bar_claude)
        self._bar_codex  = rumps.MenuItem("CodeX",       callback=self._toggle_bar_codex)
        self._bar_style_both = rumps.MenuItem("", callback=self._make_set_bar_style("both"))
        self._bar_style_num  = rumps.MenuItem("", callback=self._make_set_bar_style("number"))
        self._bar_style_bat  = rumps.MenuItem("", callback=self._make_set_bar_style("battery"))
        self._bar_menu = rumps.MenuItem("")
        self._bar_menu.add(self._bar_claude)
        self._bar_menu.add(self._bar_codex)
        self._bar_menu.add(None)
        self._bar_menu.add(self._bar_style_both)
        self._bar_menu.add(self._bar_style_num)
        self._bar_menu.add(self._bar_style_bat)

        # 详情面板子菜单：显示哪些服务（允许全空，只看菜单栏）
        self._panel_claude = rumps.MenuItem("Claude Code", callback=self._toggle_panel_claude)
        self._panel_codex  = rumps.MenuItem("CodeX",       callback=self._toggle_panel_codex)
        self._panel_menu = rumps.MenuItem("")
        self._panel_menu.add(self._panel_claude)
        self._panel_menu.add(self._panel_codex)
        self._theme_menu = rumps.MenuItem("Panel theme")
        self._theme_items = {}
        for theme in _PANEL_THEMES:
            item = rumps.MenuItem(theme, callback=lambda _, t=theme: self._set_panel_theme(t))
            self._theme_items[theme] = item
            self._theme_menu.add(item)

        # 开机自启
        self._login_item = rumps.MenuItem(
            _tr(lang, "开机自启", "登入時啟動", "Launch at Login"),
            callback=self._toggle_login_item,
        )
        self._update_login_item_check()

        # 操作项
        self._refresh_item = rumps.MenuItem(
            _tr(lang, "立即刷新", "立即重新整理", "Refresh now") + "　↻",
            callback=self._force_refresh,
        )
        self._claude_dash = rumps.MenuItem(
            _tr(lang, "打开 Claude 用量页", "開啟 Claude 用量頁", "Open Claude usage"),
            callback=lambda _: webbrowser.open("https://claude.ai/settings/usage"),
        )
        self._codex_dash = rumps.MenuItem(
            _tr(lang, "打开 CodeX 用量页", "開啟 CodeX 用量頁", "Open CodeX usage"),
            callback=lambda _: webbrowser.open("https://chatgpt.com/settings/usage"),
        )

        self._models_item = rumps.MenuItem(
            _tr(lang, "模型价格对比", "模型價格對比", "Model pricing"),
            callback=self._open_models_page,
        )

        # 关于子菜单
        about_label = _tr(lang, "关于（ai-limit {__version__}）", "關於（ai-limit {__version__}）",
                          "About (ai-limit {__version__})", __version__=__version__)
        self._about_menu   = rumps.MenuItem(about_label)
        self._about_ver    = rumps.MenuItem(f"ai-limit {__version__}",
                                            callback=lambda _: webbrowser.open(_PROJECT_URL))
        self._about_author = rumps.MenuItem(
            _tr(lang, "作者：zhuchenxi", "作者：zhuchenxi", "Author: zhuchenxi"),
            callback=lambda _: webbrowser.open(
                _AUTHOR_URL_ZH if self._lang() in ("zh-Hans", "zh-Hant") else _AUTHOR_URL_EN),
        )
        self._about_desc   = _disable(rumps.MenuItem(
            _tr(lang, "Claude Code / CodeX 额度监控", "Claude Code / CodeX 額度監控",
                "Claude Code / CodeX quota monitor")
        ))
        self._about_src    = _disable(rumps.MenuItem(
            _tr(lang, "数据来源：本地日志 + 官方网页接口", "資料來源：本地日誌 + 官方網頁介面",
                "Source: local logs + official web endpoints")
        ))
        self._check_update_item = rumps.MenuItem(
            _tr(lang, "检查更新", "檢查更新", "Check for Updates"),
            callback=self._check_for_updates,
        )
        self._about_menu.add(self._about_ver)
        self._about_menu.add(self._about_author)
        self._about_menu.add(self._check_update_item)

        # Star on GitHub（放在关于子菜单里，_about_menu 之后才 add）
        self._star_item = rumps.MenuItem(
            _tr(lang, "⭐ 给个 Star，鼓励作者", "⭐ 給個 Star，鼓勵作者", "⭐ Star on GitHub — support the author"),
            callback=lambda _: webbrowser.open(_PROJECT_URL),
        )
        self._about_menu.add(self._star_item)
        self._about_menu.add(self._about_desc)
        self._about_menu.add(self._about_src)

        # 退出。quit_button=None 关掉了 rumps 自带的退出项（它自带 ⌘Q），这里自建的必须
        # 显式给 key="q"（NSMenuItem 默认修饰键是 Command），否则菜单打开时按 ⌘Q 没有任何响应。
        self._quit_item = rumps.MenuItem(
            _tr(lang, "退出", "退出", "Quit"),
            callback=self._quit,
            key="q",
        )
        guard_title = _tr(lang, "AI 直连防护", "AI 直連防護", "AI Direct Connection Protection")
        self._guard_item = rumps.MenuItem(guard_title, callback=self._open_guard)
        self._guard_more_item = rumps.MenuItem(guard_title, callback=self._open_guard)
        self._more_menu = rumps.MenuItem(_tr(lang, "更多", "更多", "More"))
        self._more_menu.add(self._guard_more_item)
        self._update_guard_placement()

        self.menu = [
            self._claude_header,
            self._claude_5h,
            self._claude_7d,
            None,
            self._codex_header,
            self._codex_5h,
            self._codex_7d,
            None,
            self._rate_menu,
            self._refresh_item,
            None,
            self._mode_menu,
            self._bar_menu,
            self._panel_menu,
            self._theme_menu,
            None,
            self._lang_menu,
            self._login_item,
            None,
            self._claude_dash,
            self._codex_dash,
            self._models_item,
            self._more_menu,
            self._guard_item,
            None,
            self._about_menu,
            None,
            self._quit_item,
        ]
        # NSMenu otherwise shrinks to the longest localized label, so the
        # Chinese and English panels visibly jump between different widths.
        self.menu._menu.setMinimumWidth_(_MENU_MIN_WIDTH)
        self._update_theme_labels()
        self._apply_panel_theme()
        self._update_mode_checks()
        self._update_lang_checks()
        self._update_bar_checks()
        self._update_panel_checks()
        self._update_rate_checks()
        self._update_status_checks()
        self._update_account_menus()
        self._render_models_row()

    # ── 数据更新 ──────────────────────────────────────────────────────────────
    #
    # 原则：网络抓取一律在后台线程跑，绝对不阻塞主 UI 线程，否则切换菜单时
    # macOS 会显示转圈光标。
    # 流程：
    #   主线程触发    → 立即用 _load_cache() 重画一次（瞬时响应）
    #                → 启动后台线程 _async_refresh()
    #   后台线程     → 调 _fetch_claude / _fetch_codex（耗时几秒）
    #                → 把结果塞进 self._pending（加锁）
    #   主线程定时器 → _apply_pending 每 0.4s 检查 _pending，有就 apply + 重画

    @rumps.timer(0.3)
    def _init_render(self, sender):
        """启动后立即用缓存重画 + 后台拉一次最新数据。"""
        self._refresh_from_cache()
        self._kick_background_fetch()
        self._kick_models_fetch()
        self._check_update_failure_marker()
        # 仅测试用：Stage 3 端到端联调没有人工点"检查更新"菜单项的手段，
        # 用同一个 autotest 环境变量在启动后自动触发一次，和上面跳过确认弹窗
        # 是同一个开关、同一个含义——生产环境不会设置，行为不变。
        if os.environ.get("AI_LIMIT_AUTOTEST_SKIP_CONFIRM") == "1":
            self._check_for_updates(None)
        sender.stop()

    def _check_update_failure_marker(self):
        """一键更新 helper 脚本失败时会写这个 marker 文件，启动时检查一次、
        提示一次、然后删除——只提示一次，不能反复弹。marker 内容损坏（比如写
        到一半被打断）也当作"有失败发生但细节不明"处理，不能因为解析失败就
        卡住启动。"""
        if not _UPDATE_FAILED_MARKER.exists():
            return
        detail = ""
        try:
            data = json.loads(_UPDATE_FAILED_MARKER.read_text(encoding="utf-8"))
            detail = data.get("detail", "")
        except Exception:
            pass
        try:
            _UPDATE_FAILED_MARKER.unlink()
        except FileNotFoundError:
            pass
        lang = self._lang()
        _show_alert(
            _tr(lang, "自动更新失败", "自動更新失敗", "Auto-Update Failed"),
            _tr(lang,
                "已回退到当前版本 {__version__}。{detail}\n可前往下载页手动更新。",
                "更新失敗，將繼續使用目前版本 {__version__}。{detail}\n可前往下載頁手動更新。",
                "Rolled back to current version {__version__}. {detail}\nYou can update manually from the download page.",
                __version__=__version__, detail=detail,
            ),
            ok=_tr(lang, "好", "好", "OK"),
        )

    def _auto_refresh(self, _):
        """按用户选择的频率后台拉一次（由 self._auto_timer 驱动，间隔可调）。"""
        self._kick_background_fetch()
        self._kick_models_fetch()   # 内部按 _models_next_fetch 限频，通常一小时才真正请求一次

    @rumps.timer(0.4)
    def _apply_pending(self, _):
        """主线程接力点：把后台线程取到的数据 apply 到 UI。

        重点：服务被禁用时不要清空内存里的旧数据。后台线程对禁用服务返回
        None 表示"没拉新的"，不是"清空"——保留上次的值，重新启用时菜单栏
        瞬间显示该服务的最近一次缓存，避免 1-2s 网络抓取的等待感。
        """
        now = time.monotonic()
        if now >= self._guard_mark_next:
            self._guard_mark_next = now + 15
            threading.Thread(target=self._read_guard_mark, daemon=True).start()

        with self._pending_lock:
            pending = self._pending
            self._pending = None
        if pending is not None:
            claude, codex, claude_status, codex_status = pending
            if claude is not None:
                self._claude = claude
                self._loading.discard("claude")
            if codex is not None:
                self._codex = codex
                self._loading.discard("codex")
            # 状态字段同样遵守"None=没抓（服务禁用），不是清空"；但抓取失败时
            # usage.py 返回的是字符串 "unknown"（不是 None），照样会走进这里覆盖
            # 掉上一次的好值——失败必须显式变成 ❓，不能沿用旧颜色。
            if claude_status is not None:
                self._claude_status_raw = claude_status
            if codex_status is not None:
                self._codex_status_raw = codex_status
            _save_cache(self._claude, self._codex)
            _append_history(claude, codex)
            self._render()

        with self._models_lock:
            models_result = self._models_pending
            self._models_pending = None
        if models_result is not None:
            self._models_fetching = False
            self._models_feed = models_result
            # 成功后一小时再抓；失败 10 分钟后重试（不等满一小时，也不高频重试）
            self._models_next_fetch = time.time() + (600 if models_result == "unknown" else 3600)
            self._render_models_row()

        with self._update_lock:
            update_result = self._update_pending
            self._update_pending = None
        if update_result is not None:
            self._update_checking = False
            self._check_update_item.title = _tr(self._lang(), "检查更新", "檢查更新", "Check for Updates")
            self._show_update_result(update_result)

        with self._download_lock:
            download_result = self._download_pending
            self._download_pending = None
        if download_result is not None:
            self._apply_download_result(download_result)

        self._sync_blocked_hint()

        with self._scan_lock:
            scan_done = self._scan_pending
            self._scan_pending = {}
        for service, accounts in scan_done.items():
            self._scanning.discard(service)
            if accounts is not None:   # None = 检测失败，保持上次结果
                self._accounts[service] = accounts
            self._rebuild_account_menu(service)

    def _apply_download_result(self, result):
        """一键更新的下载+校验结果，主线程消费。成功：不显示中间态，直接触发
        退出重启（用户点"立即更新"时已经确认过，不加二次确认）。失败：复位
        菜单文字 + 弹提示，保留"打开下载页"作为兜底出路。"""
        lang = self._lang()
        if result.get("ok"):
            self._trigger_restart_update(result["app_path"])
            return  # 即将退出，不需要再复位 self._updating

        self._updating = False
        self._check_update_item.title = _tr(lang, "检查更新", "檢查更新", "Check for Updates")
        detail = result.get("detail", "")
        opened = _show_alert(
            _tr(lang, "更新失败", "更新失敗", "Update Failed"),
            _tr(lang,
                "自动更新未完成（{detail}）。是否打开下载页手动安装？",
                "自動更新未完成（{detail}）。是否開啟下載頁手動安裝？",
                "Automatic update did not complete ({detail}). Open the download page to install manually?",
                detail=detail,
            ),
            ok=_tr(lang, "打开下载页", "開啟下載頁", "Open Download Page"),
            cancel=_tr(lang, "取消", "取消", "Cancel"),
        )
        if opened:
            page_url = (_GITEE_RELEASES_PAGE_URL if result.get("source") == "gitee"
                        else _RELEASES_PAGE_URL)
            webbrowser.open(page_url)

    # ── 模型价格入口 ──────────────────────────────────────────────────────────

    def _kick_models_fetch(self):
        """启动后台线程抓 models.json；未到时间、或上一次还没回来时直接跳过。"""
        if self._models_fetching or time.time() < self._models_next_fetch:
            return
        self._models_fetching = True
        threading.Thread(target=self._async_models_fetch, daemon=True).start()

    def _async_models_fetch(self):
        """后台线程：只写 _models_pending，不碰任何 rumps/AppKit UI。无论如何都要
        交回结果（失败=\"unknown\"），否则 _models_fetching 会一直卡住不再重试。"""
        feed = None
        try:
            feed = fetch_models_feed()
        except Exception:
            feed = None
        with self._models_lock:
            self._models_pending = feed if feed is not None else "unknown"

    def _models_announce(self):
        """当前该提示用户的新模型（抓取失败/过期/用户已看过 → 空列表）。"""
        feed = self._models_feed
        if not isinstance(feed, dict):
            return []
        return models_to_announce(feed, self._state.get("models_seen", []))

    def _render_models_row(self):
        """有没看过的新模型：右侧显示「Opus 5.5 [新]」蓝色徽章；否则就是普通入口。"""
        lang = self._lang()
        base = _tr(lang, "模型价格对比", "模型價格對比", "Model pricing")
        ns_item = self._models_item._menuitem
        new = self._models_announce()
        if not new:
            ns_item.setAttributedTitle_(None)
            self._models_item.title = base
            return
        name = new[0].get("name") or new[0]["id"]
        if new[0].get("vendor") == "anthropic":
            name = re.sub(r"^claude[ -]", "", name, flags=re.I)
        more = len(new) - 1
        tail = name + (_tr(lang, " 等 {total} 个", " 等 {total} 個", " +{more}", total=len(new), more=more)
                       if more else "")
        # 排版沿用「状态 ●」行的做法：入口名靠左，右对齐 tab stop 贴出「Opus 5.5 [新]」
        font = AppKit.NSFont.menuFontOfSize_(0)
        badge = _new_badge_attachment(_tr(lang, "新", "新", "New"), font)
        right = AppKit.NSMutableAttributedString.alloc().initWithString_attributes_(
            f"{tail} ", {AppKit.NSFontAttributeName: font})
        right.appendAttributedString_(badge)
        para = AppKit.NSMutableParagraphStyle.alloc().init()
        para.setTabStops_([AppKit.NSTextTab.alloc().initWithTextAlignment_location_options_(
            AppKit.NSTextAlignmentRight, _right_tab_x(base, right, font), {})])
        attrs = {AppKit.NSParagraphStyleAttributeName: para, AppKit.NSFontAttributeName: font}
        attributed = AppKit.NSMutableAttributedString.alloc().init()
        attributed.appendAttributedString_(AppKit.NSAttributedString.alloc().initWithString_attributes_(
            f"{base}\t{tail} ", attrs))
        attributed.appendAttributedString_(badge)
        ns_item.setAttributedTitle_(attributed)

    def _open_models_page(self, _):
        """点击：打开网页（带上 App 当前语言），并把当前提示的新模型记为已看过，红点消失。"""
        new = self._models_announce()
        if new:
            seen = list(self._state.get("models_seen", []))
            for m in new:
                if m["id"] not in seen:
                    seen.append(m["id"])
            self._state["models_seen"] = seen[-200:]
            _save_state(self._state)
        webbrowser.open(MODELS_PAGE_URL + "?lang=" + self._lang())
        self._render_models_row()

    def _refresh_from_cache(self):
        """主线程瞬时操作：读短缓存重画，不碰网络。"""
        claude, codex = _load_cache()
        # 不按 services 过滤——内存里保留两份数据，UI 显示由 _render 控
        if claude is not None:
            self._claude = claude
        if codex is not None:
            self._codex = codex
        self._render()

    def _kick_background_fetch(self, only=None, rerun_if_busy=False):
        """启动后台线程抓数据；线程内不要碰任何 UI 对象。

        only: None = 全量（额度 + 状态页 + 通知判断）；服务名集合 = 只刷这些服务的额度
        （切换账号后用，不等另一个服务和状态页，也不重复触发状态邮件判断）。

        上一轮 _async_refresh 还没退出时默认直接跳过——见 __init__ 里
        _refresh_in_progress 的注释，避免并发重入导致邮件重复发送。定时器和手动刷新
        错过的这一轮会被下一次补上。rerun_if_busy=True（仅切换账号用）则登记
        "这一轮跑完立刻补刷这些服务"，不能丢：丢了要等下一个定时周期，用户会看到旧账号的数据停很久。
        定时器不用这个选项，否则一轮卡住时会在结束后连续补刷，造成积压。
        """
        if not self._refresh_in_progress.acquire(blocking=False):
            if rerun_if_busy:
                with self._rerun_lock:
                    self._rerun_services |= set(only) if only else set(_SERVICES)
            return
        t = threading.Thread(target=self._async_refresh, args=(only,), daemon=True)
        t.start()

    def _async_refresh(self, only=None):
        """后台线程：抓数据 → 写共享变量。不能调任何 rumps/AppKit UI。"""
        try:
            self._async_refresh_body(only)
        finally:
            self._refresh_in_progress.release()
            with self._rerun_lock:
                rerun, self._rerun_services = self._rerun_services, set()
            if rerun:
                self._kick_background_fetch(only=rerun, rerun_if_busy=True)

    def _async_refresh_body(self, only=None):
        lang = self._lang()
        try:
            self._blocked_browsers = blocked_browsers()   # 只做 listdir，很便宜
        except Exception:
            pass
        visible = set(self._state.get("bar_services") or []) | set(self._state.get("panel_services") or [])
        quota_needed = visible.copy()
        status_needed = visible.copy()
        for service in _SERVICES:
            if (self._state.get(f"mail_notify_{service}")
                    and self._state.get(f"mail_notify_{service}_components")):
                status_needed.add(service)
            if (self._state.get(f"mail_notify_{service}_early_refresh")
                    and self._has_paid_early_refresh_account(service)):
                quota_needed.add(service)
        full = only is None   # 只刷指定服务的额度时（切换账号后）不碰状态页和状态邮件
        wanted = set(_SERVICES) if full else set(only)
        claude = codex = None
        gen = dict(self._acct_gen)   # 抓取开始时的账号代号
        if "claude" in quota_needed and "claude" in wanted:
            claude = _fetch_claude(lang)
        if "codex" in quota_needed and "codex" in wanted:
            codex = _fetch_codex(lang)
        # 抓取期间用户又切换了账号：这份数据来自旧账号，丢弃（界面保持"加载中"，补刷会带来新账号的数据）
        if claude is not None and self._acct_gen["claude"] != gen["claude"]:
            claude = None
        if codex is not None and self._acct_gen["codex"] != gen["codex"]:
            codex = None
        self._maybe_notify_early_refresh("claude", claude, "claude_7d_baseline", "claude_7d_candidate")
        self._maybe_notify_early_refresh("codex", codex, "codex_7d_baseline", "codex_7d_candidate")
        claude_status = codex_status = None
        if full:
            # 组件状态：拉全量列表，不按用户勾选过滤——过滤放渲染层，这样用户在
            # 子菜单里改勾选时不用重新发请求，即勾即生效。
            claude_status = _fetch_status(CLAUDE_STATUS_COMPONENTS_URL) if "claude" in status_needed else None
            codex_status  = _fetch_status(CODEX_STATUS_COMPONENTS_URL)  if "codex"  in status_needed else None
            # 邮件通知：在后台线程里就地判断跳变并发信（约束2：主线程不做网络 I/O，
            # 这里本来就在 daemon 线程），不等 _apply_pending 接力到主线程再处理。
            self._maybe_notify_mail("claude", claude_status, self._state.get(
                "mail_notify_claude_components", _CLAUDE_STATUS_DEFAULT), "claude_last_status")
            self._maybe_notify_mail("codex", codex_status, self._state.get(
                "mail_notify_codex_components", _CODEX_STATUS_DEFAULT), "codex_last_status")
        with self._pending_lock:
            self._pending = (claude, codex, claude_status, codex_status)
        # 先交付本轮额度结果，再异步投递通知。不能让 IMAP/SMTP 把额度刷新
        # 卡住：邮件发送慢/挂死时，下一分钟仍必须继续从官方接口读取新额度。
        self._kick_pending_early_refresh_delivery()

    def _maybe_notify_mail(self, service, status_raw, selected, last_attr):
        """从本次抓到的组件列表算出 worst_status，跟上一次已知值比较，跳变
        就尝试发邮件。status_raw 为 None（服务未启用未抓）或 "unknown"（抓取
        失败）时都不更新基准值——不能把"这次没抓到"误判成"状态变成了未知"，
        否则失败一次就会被当成一次真实的状态跳变。

        基准值（last_attr）无论这个服务的邮件通知开关是否打开都持续更新——
        只在"要不要真的发信"这一步才判断开关。这样用户中途打开开关时，第一次
        跳变就能立刻基于真实的上一个状态判断，不用等一轮"冷启动"空转。"""
        if status_raw is None or status_raw == "unknown" or not selected:
            return
        result = worst_status(status_raw, selected)
        new_status = result[0] if result else None
        component_name = result[1] if result else ""
        if new_status is None:
            return
        prev_status = getattr(self, f"_{last_attr}")
        if self._state.get(f"mail_notify_{service}", False) and self._mail_auth_code:
            service_label = "Claude Code" if service == "claude" else "CodeX"
            maybe_send_status_change_mail(
                self._state, service_label, prev_status, new_status, component_name,
                auth_code=self._mail_auth_code, lang=self._lang())
        setattr(self, f"_{last_attr}", new_status)

    def _kick_pending_early_refresh_delivery(self):
        """在独立 daemon 线程中投递已确认的提前刷新邮件。

        不等待该线程完成；网络 I/O 出问题时，额度刷新锁应立即释放，下一轮
        仍能更新 UI。锁只保护“同时最多一个投递批次”，不是把网络 I/O 锁回
        刷新路径。
        """
        if not self._mail_delivery_in_progress.acquire(blocking=False):
            return
        threading.Thread(target=self._deliver_pending_early_refresh_mail,
                         daemon=True).start()

    def _deliver_pending_early_refresh_mail(self):
        try:
            self._retry_pending_early_refresh_mail()
        finally:
            self._mail_delivery_in_progress.release()

    def _retry_pending_early_refresh_mail(self):
        """在后台轮询里重试已确认但未投递的提醒。

        每个事件最多尝试三次（首次投递加最多两次重试）；第三次仍失败就停止，
        避免短暂故障演变成整个周期反复连邮箱。授权码依旧只使用前台保存到当前
        进程内的值，绝不在后台读取钥匙串。
        """
        with self._mail_pending_lock:
            pending = [dict(event) for event in self._state.get("mail_pending_early_refresh", [])]
        if not pending:
            return
        for event in pending:
            service = event["service"]
            if not self._state.get(f"mail_notify_{service}_early_refresh", False):
                _append_mail_diagnostic(service, event["event_id"], "disabled")
                self._remove_pending_early_refresh_event(event["event_id"])
                continue
            if event.get("account", "") != self._state.get(f"{service}_account", ""):
                self._remove_pending_early_refresh_event(event["event_id"])
                continue
            if not self._has_paid_early_refresh_account(service):
                continue
            label = "Claude Code" if service == "claude" else "CodeX"
            # 网络调用前先持久化次数。若 App 在 IMAP/SMTP 中被卡住或被强制退出，
            # 重启后也不会把同一个事件当成从未投递、无限重试。
            with self._mail_pending_lock:
                current = next((item for item in self._state.get("mail_pending_early_refresh", [])
                                if item.get("event_id") == event["event_id"]), None)
                if current is None:
                    continue
                current["attempts"] = int(current.get("attempts", 0)) + 1
                event = dict(current)
                _save_state(self._state)
            result = maybe_send_early_refresh_mail(
                self._state, label, event["prev_reset"], event["prev_pct"],
                event["new_reset"], event["new_pct"], auth_code=self._mail_auth_code,
                lang=self._lang())
            outcome = result["outcome"]
            event_id = result.get("event_id", event["event_id"])
            error_type = result.get("error_type")
            previous = (event.get("last_outcome"), event.get("last_error_type"))
            current = (outcome, error_type)
            if current != previous:
                _append_mail_diagnostic(service, event_id, outcome, error_type)
            if outcome in ("sent", "already_sent", "not_early_refresh"):
                self._remove_pending_early_refresh_event(event["event_id"])
            elif event["attempts"] >= _MAIL_EARLY_REFRESH_MAX_ATTEMPTS:
                _append_mail_diagnostic(service, event_id, "retry_exhausted", error_type)
                self._remove_pending_early_refresh_event(event["event_id"])
            else:
                with self._mail_pending_lock:
                    current = next((item for item in self._state.get("mail_pending_early_refresh", [])
                                    if item.get("event_id") == event["event_id"]), None)
                    if current is not None:
                        current["last_outcome"] = outcome
                        if error_type:
                            current["last_error_type"] = error_type
                        else:
                            current.pop("last_error_type", None)
                        _save_state(self._state)

    def _remove_pending_early_refresh_event(self, event_id):
        with self._mail_pending_lock:
            pending = self._state.get("mail_pending_early_refresh", [])
            self._state["mail_pending_early_refresh"] = [
                event for event in pending if event.get("event_id") != event_id]
            _save_state(self._state)

    def _has_paid_early_refresh_account(self, service):
        account = self._state.get(f"{service}_account", "")
        return self._state.get("early_refresh_paid_accounts", {}).get(service) == account

    def _maybe_notify_early_refresh(self, service, data, baseline_attr, candidate_attr):
        """7 天额度"提前刷新"检测：原定重置时间没到，剩余额度却真的从低于满格
        涨回满格（见 usage.should_notify_early_refresh）。连续两轮轮询都命中
        才真正判定并发信，防一次接口抖动被误判成真事件——命中第一轮只记候选、
        不发信、也不更新 baseline；第二轮拿同一个 baseline 再判一次，确认了
        才发信、再把 baseline 换成刷新后的新值；没确认（打回原形）就当噪音
        丢弃候选，baseline 仍然更新到这一轮的真实读数。

        baseline 无论开关是否打开都持续更新——原则跟 _maybe_notify_mail 一致：
        用户中途打开开关时，第一次跳变就能立刻基于真实基准判断，不用先空转
        一轮冷启动。"""
        if not data or "error" in data:
            return
        paid = _early_refresh_paid_plan(service, data.get("plan"))
        if paid is None:
            return
        account = self._state.get(f"{service}_account", "")
        with self._mail_pending_lock:
            accounts = self._state.setdefault("early_refresh_paid_accounts", {})
            if paid and accounts.get(service) != account:
                accounts[service] = account
                _save_state(self._state)
            elif not paid:
                removed = accounts.get(service) == account
                if removed:
                    del accounts[service]
                pending = self._state.get("mail_pending_early_refresh", [])
                keep = [event for event in pending
                        if event.get("service") != service or event.get("account", "") != account]
                if len(keep) != len(pending):
                    self._state["mail_pending_early_refresh"] = keep
                if removed or len(keep) != len(pending):
                    _save_state(self._state)
        if not paid:
            setattr(self, f"_{baseline_attr}", None)
            setattr(self, f"_{candidate_attr}", None)
            return
        new_reset = data.get("7d_reset")
        new_pct = data.get("7d_left")
        if new_reset is None or new_pct is None:
            return
        baseline = getattr(self, f"_{baseline_attr}")
        prev_reset, prev_pct = baseline if baseline else (None, None)
        hit = should_notify_early_refresh(prev_reset, prev_pct, new_reset, new_pct,
                                          service=service)
        candidate = getattr(self, f"_{candidate_attr}")

        if hit and candidate is None:
            setattr(self, f"_{candidate_attr}", (new_reset, new_pct))
            return

        if hit and candidate is not None:
            if self._state.get(f"mail_notify_{service}_early_refresh", False):
                event_id = f"{service}:early_refresh:{new_reset}"
                with self._mail_pending_lock:
                    pending = self._state.setdefault("mail_pending_early_refresh", [])
                    if not any(event.get("event_id") == event_id for event in pending):
                        pending.append({
                            "service": service,
                            "account": account,
                            "event_id": event_id,
                            "prev_reset": prev_reset,
                            "prev_pct": prev_pct,
                            "new_reset": new_reset,
                            "new_pct": new_pct,
                        })
                        _save_state(self._state)
            setattr(self, f"_{candidate_attr}", None)
        elif candidate is not None:
            setattr(self, f"_{candidate_attr}", None)

        setattr(self, f"_{baseline_attr}", (new_reset, new_pct))

    def _render(self):
        lang     = self._lang()
        mode     = self._state["global"]
        bar_svc   = self._state.get("bar_services") or list(_SERVICES)
        panel_svc = self._state.get("panel_services") or []
        style     = self._state.get("bar_style", "both")
        show_claude = "claude" in panel_svc   # 面板维度（下方区块沿用此变量）
        show_codex  = "codex"  in panel_svc
        claude = self._claude or {}
        codex  = self._codex  or {}

        # 菜单栏标题：[Claude 68% ⌬]  [CodeX 99% ⌬]
        # 电池是原生 SF Symbol，Apple 亲手画的 iPhone 风格，向量永不糊
        bar_items = []
        if "claude" in bar_svc:
            if "claude" in self._loading:
                bar_items.append(("Claude", None, "loading"))
            elif "error" in claude:
                if claude["error"] != "no_data":   # no_data=还没读到数据,跳过(全跳过则落到兜底 ai-limit…);not_logged_in/异常才报 ⚠️
                    bar_items.append(("Claude", 0, True))
            elif claude:
                pct = claude["5h_left"] if mode == "5h" else claude["7d_left"]
                bar_items.append(("Claude", pct, False))
        if "codex" in bar_svc:
            if "codex" in self._loading:
                bar_items.append(("CodeX", None, "loading"))
            elif "error" in codex:
                if codex["error"] != "no_data":   # 同上:no_data 跳过,not_logged_in/异常才报 ⚠️
                    bar_items.append(("CodeX", 0, True))
            elif codex:
                pct = codex["5h_left"] if mode == "5h" else codex["7d_left"]
                if pct is None:  # 选中的窗口这次没数据（如 Codex 只返回一档额度），退到另一档
                    pct = codex["7d_left"] if mode == "5h" else codex["5h_left"]
                if pct is not None:
                    bar_items.append(("CodeX", pct, False))
        try:
            _set_bar_with_batteries(self, bar_items, style)
        except Exception:
            # SF Symbol 不可用时（很老的 macOS）回退到 ▰▱ 文字版
            parts = []
            for lbl, pct, err in bar_items:
                if err == "loading":
                    parts.append(f"{lbl} …")
                elif err:
                    parts.append(f"{lbl} ⚠️")
                elif style == "number":
                    parts.append(f"{lbl} {pct}%")
                elif style == "battery":
                    parts.append(f"{lbl} {_native_bar(pct)}")
                else:
                    parts.append(f"{lbl} {pct}% {_native_bar(pct)}")
            _set_bar_title(self, "  ".join(parts) if parts else "ai-limit…")

        # Claude 区块 —— 服务被关时整段隐藏
        self._claude_header._menuitem.setHidden_(not show_claude)
        self._claude_5h._menuitem.setHidden_(not show_claude)
        self._claude_7d._menuitem.setHidden_(not show_claude)
        claude_sel = self._state.get("claude_status_components", _CLAUDE_STATUS_DEFAULT)
        claude_status_info = _status_info(self._claude_status_raw, claude_sel, lang)
        if show_claude:
            if "claude" in self._loading:
                _set_header_title(self._claude_header, "Claude Code …", claude_status_info)
                self._claude_5h.title = "  5h  …"
                self._claude_7d.title = "  7d  …"
                self._claude_7d._menuitem.setHidden_(False)
            elif "error" in claude:
                _set_header_title(self._claude_header, "Claude Code ⚠️", claude_status_info)
                self._claude_5h.title = _fit_error_text("  ", claude["error"])
                self._claude_7d._menuitem.setHidden_(True)
            elif claude:
                plan = _fmt_plan(claude.get("plan"), lang)
                _set_header_title(self._claude_header, f"Claude Code{plan}", claude_status_info)
                c5_reset = _fmt_reset_iso(claude["5h_reset"], lang)
                c7_reset, c7_tip = _reset_7d_pair(iso=claude["7d_reset"], lang=lang)
                self._claude_5h.title = _detail_text("5h", claude["5h_left"], c5_reset, lang)
                self._claude_7d.title = _detail_text("7d", claude["7d_left"], c7_reset, lang)
                self._claude_7d._menuitem.setToolTip_(c7_tip)

        # CodeX 区块
        self._codex_header._menuitem.setHidden_(not show_codex)
        self._codex_5h._menuitem.setHidden_(not show_codex)
        self._codex_7d._menuitem.setHidden_(not show_codex)
        codex_sel = self._state.get("codex_status_components", _CODEX_STATUS_DEFAULT)
        codex_status_info = _status_info(self._codex_status_raw, codex_sel, lang)
        if show_codex:
            if "codex" in self._loading:
                _set_header_title(self._codex_header, "CodeX …", codex_status_info)
                self._codex_5h.title = "  5h  …"
                self._codex_7d.title = "  7d  …"
                self._codex_7d._menuitem.setHidden_(False)
            elif "error" in codex:
                _set_header_title(self._codex_header, "CodeX ⚠️", codex_status_info)
                self._codex_5h.title = _fit_error_text("  ", codex["error"])
                self._codex_7d._menuitem.setHidden_(True)
            elif codex:
                plan = _fmt_plan(codex.get("plan"), lang)
                _set_header_title(self._codex_header, f"CodeX{plan}", codex_status_info)
                # 两档都固定显示；缺数据的那一档 pct=None/reset=None 会被
                # _detail_text / _fmt_reset_epoch 渲染成 "?"，不隐藏整行——
                # OpenAI 官方说 5 小时限额是"临时"移除，随时可能恢复，隐藏/
                # 复现整行会让菜单栏布局跟着限额开关忽隐忽现。
                self._codex_5h._menuitem.setHidden_(False)
                self._codex_7d._menuitem.setHidden_(False)
                x5_reset = _fmt_reset_epoch(codex["5h_reset"], lang)
                x7_reset, x7_tip = _reset_7d_pair(epoch=codex["7d_reset"], lang=lang)
                self._codex_5h.title = _detail_text(codex.get("5h_label") or "5h", codex["5h_left"], x5_reset, lang)
                self._codex_7d.title = _detail_text(codex.get("7d_label") or "7d", codex["7d_left"], x7_reset, lang)
                self._codex_7d._menuitem.setToolTip_(x7_tip)

        # 刷新时间：折进刷新频率子菜单标题（见 _update_rate_checks）
        self._last_refresh_str = datetime.datetime.now(TZ_LOCAL).strftime("%H:%M:%S")
        self._update_rate_checks()

    # ── 模式 / 语言切换 ──────────────────────────────────────────────────────

    def _set_mode_5h(self, _):
        self._state["global"] = "5h"
        _save_state(self._state)
        self._update_mode_checks()
        self._render()  # 只换显示窗口，数据没变，直接重画

    def _set_mode_7d(self, _):
        self._state["global"] = "7d"
        _save_state(self._state)
        self._update_mode_checks()
        self._render()

    def _update_mode_checks(self):
        lang = self._lang()
        mode = self._state["global"]
        self._mode_5h.title = ("✓ " if mode == "5h" else "  ") + _tr(lang, "5 小时", "5 小時", "5 hours")
        self._mode_7d.title = ("✓ " if mode == "7d" else "  ") + _tr(lang, "7 天", "7 天", "7 days")
        mode_summary = _tr(lang, "5 小时", "5 小時", "5 hours") if mode == "5h" else _tr(lang, "7 天", "7 天", "7 days")
        self._mode_menu.title = _tr(lang,
            "菜单栏显示周期（{mode_summary}）",
            "選單列顯示週期（{mode_summary}）",
            "Menu bar period ({mode_summary})",
            mode_summary=mode_summary,
        )

    # ── 账号选择 ────────────────────────────────────────────────────────────
    def _update_account_menus(self):
        for service in _SERVICES:
            self._rebuild_account_menu(service)

    def _rebuild_account_menu(self, service):
        """把账号选择段插到该服务段头二级菜单的最上面：
        「Claude 账号（当前）」标题行 / 自动 / 各账号 / 检测入口 / 分隔线，其后才是原有的状态页入口与组件勾选。"""
        lang = self._lang()
        name = "Claude" if service == "claude" else "Codex"
        nsmenu = getattr(self, f"_{service}_header")._menu
        for ns in self._acct_ns[service]:
            nsmenu.removeItem_(ns)
        cur = self._state.get(f"{service}_account", "")
        cur_label = self._state.get(f"{service}_account_label", "") or cur
        auto_label = _tr(lang, "自动", "自動", "Auto")
        entries = [_inert(rumps.MenuItem(_tr(
            lang, "{name} 账号（{cur}）", "{name} 帳號（{cur}）", "{name} account ({cur})",
            name=name, cur=cur_label if cur else auto_label)))]
        if self._blocked_browsers:
            # 读不了的浏览器会被静默跳过，用户只会发现显示的账号不对——必须明说原因和去哪里放行
            entries.append(_inert(rumps.MenuItem(_tr(
                lang, "⚠️ 无法读取 {names}（缺少完全磁盘访问权限）",
                "⚠️ 無法讀取 {names}（缺少完整磁碟取用權限）",
                "⚠️ Can't read {names} (Full Disk Access needed)",
                names=", ".join(self._blocked_browsers)))))
            entries.append(rumps.MenuItem(
                _tr(lang, "打开「完全磁盘访问权限」设置…", "開啟「完整磁碟取用權限」設定…",
                    "Open Full Disk Access settings…"),
                callback=lambda _: self._open_full_disk_access()))
        entries.append(rumps.MenuItem(
            ("✓ " if not cur else "  ") + _tr(
                lang, "自动（第一个已登录的浏览器）", "自動（第一個已登入的瀏覽器）",
                "Auto (first signed-in browser)"),
            callback=lambda _, s=service: self._select_account(s, "", "")))
        accounts = self._accounts.get(service)
        shown = list(accounts or [])
        if cur and not any(a["value"] == cur for a in shown):
            # 重启后还没检测，或已选账号这次没检测到：仍把它列出来，保证能看到当前选择
            missing = accounts is not None
            label = cur_label + (_tr(lang, "（未检测到）", "（未偵測到）", " (not detected)") if missing else "")
            shown.append({"value": cur, "label": label})
        for acct in shown:
            entries.append(rumps.MenuItem(
                ("✓ " if acct["value"] == cur else "  ") + acct["label"],
                callback=lambda _, s=service, a=acct: self._select_account(s, a["value"], a["label"])))
        if accounts is not None and not accounts:
            entries.append(_inert(rumps.MenuItem(_tr(
                lang, "没有检测到已登录的浏览器", "沒有偵測到已登入的瀏覽器",
                "No signed-in browser found"))))
        if service in self._scanning:
            entries.append(_inert(rumps.MenuItem(_tr(
                lang, "检测中…（首次可能弹出钥匙串授权框）",
                "偵測中…（首次可能彈出鑰匙圈授權框）",
                "Scanning… (a Keychain prompt may appear the first time)"))))
        else:
            entries.append(rumps.MenuItem(
                (_tr(lang, "重新检测已登录账号", "重新偵測已登入帳號", "Rescan signed-in accounts")
                 if accounts is not None else
                 _tr(lang, "检测已登录账号", "偵測已登入帳號", "Scan signed-in accounts")),
                callback=lambda _, s=service: self._start_scan(s)))
        entries.append(None)   # 与下面的 Status 页入口之间的分隔线
        self._acct_wrappers[service] = [e for e in entries if e is not None]
        self._acct_ns[service] = [
            AppKit.NSMenuItem.separatorItem() if e is None else e._menuitem for e in entries]
        for i, ns in enumerate(self._acct_ns[service]):
            nsmenu.insertItem_atIndex_(ns, i)

    def _sync_blocked_hint(self):
        """被拦浏览器列表变了就重画账号菜单（只在主线程调用）。"""
        if self._blocked_browsers != self._blocked_shown:
            self._blocked_shown = list(self._blocked_browsers)
            self._update_account_menus()

    def _open_full_disk_access(self):
        subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"])

    def _select_account(self, service, value, label):
        self._state[f"{service}_account"] = value
        self._state[f"{service}_account_label"] = label
        _save_state(self._state)
        set_account_preference(service, value)
        self._rebuild_account_menu(service)
        # 新旧账号的额度毫无关联：7 天额度"提前刷新"检测的基准值必须作废，否则从 Pro(剩 93%)
        # 切到 Free(剩 100%) 会被误判成"额度刷回满格"，开了该邮件通知就会误发。作废后下一次读数当冷启动，不通知。
        setattr(self, f"_{service}_7d_baseline", None)
        setattr(self, f"_{service}_7d_candidate", None)
        self._acct_gen[service] += 1          # 让还在途中的旧账号数据作废
        self._loading.add(service)            # 立刻显示"…"，不再停留在旧账号的数字上
        self._render()
        # 只刷这个服务的额度（约 1 秒，不等另一个服务和状态页）；正好有一轮在跑就登记补刷，不丢
        self._kick_background_fetch(only={service}, rerun_if_busy=True)

    def _start_scan(self, service):
        if service in self._scanning:
            return
        self._scanning.add(service)
        self._rebuild_account_menu(service)
        threading.Thread(target=self._async_scan, args=(service,), daemon=True).start()

    def _async_scan(self, service):
        """后台线程：扫描浏览器账号 → 写共享变量，由 _apply_pending 接力到主线程。不能碰 UI。"""
        try:
            result = scan_accounts(service)
        except Exception:
            result = None
        with self._scan_lock:
            self._scan_pending[service] = result

    # ── 刷新频率 ────────────────────────────────────────────────────────────
    def _make_set_rate(self, minutes):
        return lambda _: self._set_refresh_rate(minutes)

    def _set_refresh_rate(self, minutes):
        if minutes not in _REFRESH_MINS or minutes == self._state.get("refresh_min"):
            self._update_rate_checks()  # 重画勾选，即使没变也保持一致
            return
        self._state["refresh_min"] = minutes
        _save_state(self._state)
        # 重建定时器间隔：stop → 改 interval → start（rumps 在 start 时才读取 interval）
        self._auto_timer.stop()
        self._auto_timer.interval = self._refresh_sec()
        self._auto_timer.start()
        self._update_rate_checks()

    def _update_rate_checks(self):
        lang = self._lang()
        cur = self._state.get("refresh_min", 1)
        for m, it in self._rate_items.items():
            it.title = ("✓ " if m == cur else "  ") + _tr(lang, "{m} 分钟", "{m} 分鐘", "{m} min", m=m)
        ts = self._last_refresh_str
        self._rate_menu.title = _tr(lang,
            "刷新频率（{cur} 分钟）   上次: {ts}",
            "重新整理間隔（{cur} 分鐘）   上次: {ts}",
            "Refresh interval ({cur} min)   last: {ts}", cur=cur, ts=ts)

    def _set_lang(self, code):
        """code: "auto" 或 ai_limit_i18n.LANGS 之一。"""
        self._state["lang"] = code
        _save_state(self._state)
        self._update_lang_checks()
        # 重画所有 i18n 文本（详情行 / 段头 / "上次刷新" 等）
        self._update_mode_checks()
        self._update_bar_checks()
        self._update_panel_checks()
        self._update_theme_labels()
        self._refresh_static_labels()
        self._render()

    def _refresh_static_labels(self):
        """语言切换后，更新所有不依赖数据的菜单文字。"""
        lang = self._lang()
        self._refresh_item.title = _tr(lang, "立即刷新", "立即重新整理", "Refresh now") + "　↻"
        self._claude_dash.title = _tr(lang, "打开 Claude 用量页", "開啟 Claude 用量頁", "Open Claude usage")
        self._codex_dash.title  = _tr(lang, "打开 CodeX 用量页", "開啟 CodeX 用量頁", "Open CodeX usage")
        self._guard_item.title = self._guard_more_item.title = _tr(
            lang, "AI 直连防护", "AI 直連防護", "AI Direct Connection Protection")
        self._more_menu.title = _tr(lang, "更多", "更多", "More")
        self._about_menu.title  = _tr(lang,
            "关于（ai-limit {__version__}）",
            "關於（ai-limit {__version__}）",
            "About (ai-limit {__version__})",
            __version__=__version__,
        )
        self._about_author.title = _tr(lang, "作者：zhuchenxi", "作者：zhuchenxi", "Author: zhuchenxi")
        self._about_desc.title   = _tr(lang,
            "Claude Code / CodeX 额度监控",
            "Claude Code / CodeX 額度監控",
            "Claude Code / CodeX quota monitor",
        )
        self._about_src.title    = _tr(lang,
            "数据来源：本地日志 + 官方网页接口",
            "資料來源：本地日誌 + 官方網頁介面",
            "Source: local logs + official web endpoints",
        )
        if not self._update_checking:
            self._check_update_item.title = _tr(lang, "检查更新", "檢查更新", "Check for Updates")
        self._update_login_item_check()
        self._update_status_checks()
        self._update_rate_checks()
        self._update_account_menus()
        self._render_models_row()
        self._star_item.title    = _tr(lang, "⭐ 给个 Star，鼓励作者", "⭐ 給個 Star，鼓勵作者", "⭐ Star on GitHub — support the author")
        self._quit_item.title    = _tr(lang, "退出", "退出", "Quit")

    def _update_guard_placement(self):
        pinned = bool(self._state.get("guard_pinned")) and _GUARD_SCRIPT.is_file()
        self._guard_item._menuitem.setHidden_(not pinned)
        self._more_menu._menuitem.setHidden_(pinned)

    def _read_guard_mark(self):
        AppHelper.callAfter(self._set_guard_mark, _guard_running_with_coverage())

    def _set_guard_mark(self, active):
        self._guard_item.state = self._guard_more_item.state = int(active)
        self._update_guard_placement()

    def _open_guard(self, _):
        if self._guard_busy or self._guard_closing:
            return
        self._guard_busy = True
        threading.Thread(target=self._load_guard, daemon=True).start()

    def _connect_managed_guard(self):
        if self._guard_session is None and _has_managed_guard():
            self._guard_session = _GuardSession()
            self._guard_cleanup_required = True
        return self._guard_session

    def _resume_managed_guard(self):
        try:
            with self._guard_lifecycle_lock:
                if not self._guard_closing:
                    self._connect_managed_guard()
        except (OSError, ValueError, RuntimeError) as exc:
            AppHelper.callAfter(self._show_guard_error, exc)

    def _show_guard_error(self, error):
        _show_alert(self._guard_item.title, str(error), _tr(self._lang(), "关闭", "關閉", "Close"))

    def _stop_managed_guard(self):
        with self._guard_lifecycle_lock:
            session = self._guard_session
            if session is None and self._guard_cleanup_required:
                session = self._connect_managed_guard()
                if session is None:
                    raise RuntimeError("ai-guard cleanup could not be verified")
            if session is not None:
                try:
                    session.stop()
                    self._guard_cleanup_required = False
                finally:
                    session.close()
                    self._guard_session = None

    def _quit(self, _):
        if not self._guard_closing:
            self._guard_closing = True
            threading.Thread(target=self._finish_quit, daemon=True).start()

    def _finish_quit(self):
        try:
            self._stop_managed_guard()
        except (OSError, ValueError, RuntimeError) as exc:
            AppHelper.callAfter(self._guard_quit_failed, exc)
        else:
            AppHelper.callAfter(rumps.quit_application, None)

    def _guard_quit_failed(self, error):
        self._guard_closing = False
        self._show_guard_error(error)
        threading.Thread(target=self._resume_managed_guard, daemon=True).start()

    def _load_guard(self, changes=None, recent=None, install_bundle=None):
        verified, error = None, None
        try:
            with self._guard_lifecycle_lock:
                if self._guard_closing:
                    AppHelper.callAfter(setattr, self, "_guard_busy", False)
                    return
                if install_bundle is not None:
                    if _install_guard_component(install_bundle) is None:
                        AppHelper.callAfter(setattr, self, "_guard_busy", False)
                        return
                session = self._connect_managed_guard()
                if changes is not None:
                    verified = session.change(changes) if session is not None else _guard_admin(changes)
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
            error = str(exc)
        try:
            groups = _guard_list()
        except FileNotFoundError:
            groups = None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            groups, error = None, str(exc)
        if groups and recent is None:
            recent = _guard_recent_usage()
        AppHelper.callAfter(self._show_guard, groups, recent, verified, error)

    def _show_guard(self, groups, recent, verified, error):
        if self._guard_closing:
            self._guard_busy = False
            return
        self._guard_mark_next = 0.0
        lang = self._lang()
        title = _tr(lang, "AI 直连防护", "AI 直連防護", "AI Direct Connection Protection")
        close = _tr(lang, "关闭", "關閉", "Close")
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        if error:
            _show_alert(title, error, close)
        if groups is None:
            self._update_guard_placement()
            if not error:
                bundle = _guard_component_bundle()
                if bundle is not None:
                    if _show_alert(title, _tr(lang,
                        "尚未安装 ai-guard。安装需要管理员授权。",
                        "尚未安裝 ai-guard。安裝需要管理員授權。",
                        "ai-guard is not installed. Installation requires administrator authorization."),
                        _tr(lang, "安装", "安裝", "Install"), close):
                        threading.Thread(target=self._load_guard, kwargs={"install_bundle": bundle}, daemon=True).start()
                        return
                else:
                    _show_alert(title, _tr(lang,
                        "尚未安装 ai-guard。请先独立安装 ai-guard，再打开此设置。",
                        "尚未安裝 ai-guard。請先獨立安裝 ai-guard，再開啟此設定。",
                        "Install ai-guard separately, then reopen these settings."), close)
            self._guard_busy = False
            return

        if verified is None:
            status = _tr(lang, "防火墙状态待核实", "防火牆狀態待核實", "Firewall status unverified")
        elif verified:
            status = _tr(lang, "防火墙已加载拦截规则", "防火牆已載入攔截規則", "Firewall blocking rules loaded")
        else:
            status = _tr(lang, "防火墙未启用拦截规则", "防火牆未啟用攔截規則", "Firewall blocking rules inactive")
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_(title)
        alert.setInformativeText_(status + "\n\n" + _tr(lang,
            "同一行的服务共用网段，开关会一起影响。近期使用来自最近 7 天的本地 Claude Code 和 Codex 记录。",
            "同一列的服務共用網段，開關會一起影響。近期使用來自最近 7 天的本機 Claude Code 和 Codex 記錄。",
            "Services on one row share IP ranges. Recent use comes from 7 days of local Claude Code and Codex history."))
        view = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 440, 139))
        checks = {}
        for index, (group, label) in enumerate(_GUARD_GROUPS.items()):
            if group in (recent or ()):
                label = _tr(lang, "{name}（近期使用）", "{name}（近期使用）", "{name} (recent use)", name=label)
            button = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0, 113 - index * 26, 440, 26))
            button.setButtonType_(AppKit.NSButtonTypeSwitch)
            button.setTitle_(label)
            button.setState_(AppKit.NSControlStateValueOn if groups[group] else AppKit.NSControlStateValueOff)
            view.addSubview_(button)
            checks[group] = button
        pin = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 440, 26))
        pin.setButtonType_(AppKit.NSButtonTypeSwitch)
        pin.setTitle_(_tr(lang, "固定到一级菜单", "固定到主選單", "Pin to Main Menu"))
        pin.setState_(int(bool(self._state.get("guard_pinned"))))
        view.addSubview_(pin)
        alert.setAccessoryView_(view)
        alert.addButtonWithTitle_(_tr(lang, "应用", "套用", "Apply"))
        alert.addButtonWithTitle_(close)
        alert.addButtonWithTitle_(_tr(lang, "核实防火墙", "核實防火牆", "Verify Firewall"))
        response = alert.runModal()
        if response == AppKit.NSAlertFirstButtonReturn:
            pinned = pin.state() == AppKit.NSControlStateValueOn
            if pinned != self._state.get("guard_pinned", False):
                self._state["guard_pinned"] = pinned
                _save_state(self._state)
                self._update_guard_placement()
        if response in (AppKit.NSAlertFirstButtonReturn, AppKit.NSAlertThirdButtonReturn):
            changed = {group: button.state() == AppKit.NSControlStateValueOn
                       for group, button in checks.items()
                       if button.state() != int(groups[group])}
            if response == AppKit.NSAlertThirdButtonReturn or changed:
                changes = {} if response == AppKit.NSAlertThirdButtonReturn else changed
                threading.Thread(target=self._load_guard, args=(changes, recent), daemon=True).start()
                return
        self._guard_busy = False

    def _update_lang_checks(self):
        choice = self._state["lang"]
        if choice == "zh":
            # 旧版偏好文件里的二态值（改造前只有 zh/en），向后兼容映射到简体，
            # 只影响这里的勾选态显示，不改 state 本身（跟 _lang() 的迁移逻辑一致）。
            choice = "zh-Hans"
        lang = self._lang()
        # "跟随系统 Follow System" 双语——子菜单是独立 NSMenu，宽度不受主面板
        # 290pt 约束，安全加。这是所有选项里唯一不自解释的一个（"简体中文"/
        # "繁體中文"/"English" 本身就是目标语言的名字，误入陌生语言界面的用户
        # 也认得出）。
        self._lang_auto.title    = ("✓ " if choice == "auto"    else "  ") + "跟随系统 Follow System"
        for code, item in self._lang_items.items():
            item.title = ("✓ " if choice == code else "  ") + _i18n.NATIVE_NAMES[code]
        sel = _i18n.NATIVE_NAMES.get(choice, "跟随系统")
        # 父行标题固定带"语言 Language"前缀（不跟随 lang 切换）——这是误入
        # 陌生语言界面的用户唯一能找到切语言入口的线索，本身受主面板宽度约束
        # 不能太长，括号里的当前选择摘要就不重复双语了，点进子菜单自然看得懂。
        self._lang_menu.title = f"语言 Language（{sel}）"

    # ── 菜单栏图标 / 详情面板 切换 ──────────────────────────────────────────

    def _toggle_bar_claude(self, _):
        self._toggle_bar("claude")

    def _toggle_bar_codex(self, _):
        self._toggle_bar("codex")

    def _toggle_bar(self, service):
        svc = list(self._state.get("bar_services") or list(_SERVICES))
        if service in svc:
            svc.remove(service)
        else:
            svc.append(service)
        if not svc:
            # 菜单栏不允许全空（否则只剩空白点击区，找不到入口），回退保留
            svc = [service]
        self._state["bar_services"] = svc
        _save_state(self._state)
        self._update_bar_checks()
        self._render()
        self._kick_background_fetch()

    def _toggle_panel_claude(self, _):
        self._toggle_panel("claude")

    def _toggle_panel_codex(self, _):
        self._toggle_panel("codex")

    def _toggle_panel(self, service):
        svc = list(self._state.get("panel_services") or [])
        if service in svc:
            svc.remove(service)
        else:
            svc.append(service)
        # 面板允许全空（用户可只看菜单栏）
        self._state["panel_services"] = svc
        _save_state(self._state)
        self._update_panel_checks()
        self._render()
        self._kick_background_fetch()

    def _make_set_bar_style(self, style):
        return lambda _: self._set_bar_style(style)

    def _set_bar_style(self, style):
        if style not in _BAR_STYLES:
            return
        self._state["bar_style"] = style
        _save_state(self._state)
        self._update_bar_checks()
        self._render()

    def _toggle_login_item(self, _):
        _set_login_item(not _login_item_enabled())
        self._update_login_item_check()

    def _update_login_item_check(self):
        lang = self._lang()
        enabled = _login_item_enabled()
        suffix = " ✓" if enabled else ""
        self._login_item.title = _tr(lang, "开机自启", "登入時啟動", "Launch at Login") + suffix

    # ── 邮件通知 ──────────────────────────────────────────────────────────────
    # 入口仍放在两个服务的状态子菜单里，方便发现；但两边打开的是同一个
    # 设置页，账号/授权码/收件地址只配一次，Claude 与 CodeX 的监控范围独立。

    def _open_mail_settings(self):
        lang = self._lang()
        mail_settings = {
            "claude": {
                "enabled": self._state.get("mail_notify_claude", False),
                "early_refresh": self._state.get("mail_notify_claude_early_refresh", False),
                "components": self._state.get("mail_notify_claude_components",
                                              _CLAUDE_STATUS_DEFAULT),
            },
            "codex": {
                "enabled": self._state.get("mail_notify_codex", False),
                "early_refresh": self._state.get("mail_notify_codex_early_refresh", False),
                "components": self._state.get("mail_notify_codex_components",
                                              _CODEX_STATUS_DEFAULT),
            },
        }
        result = _show_mail_settings_dialog(
            lang, self._state.get("mail_from", ""), self._state.get("mail_to", ""),
            self._state.get("mail_auth_code_saved", False), mail_settings)
        if result is None:
            return
        from_addr, auth_code, to_addr, settings = result
        enabled_services = [service for service in _SERVICES if settings[service]["enabled"]]
        # 邮箱账号校验按"是否需要真的发信"来判断，状态通知和提前刷新提醒两个
        # 开关任一打开都算——否则用户只开提前刷新、不开状态通知时，会绕过邮箱
        # 校验，保存后功能悄悄不生效（from_addr 为空，maybe_send_early_refresh_mail
        # 会直接跳过，没有任何提示）。
        mail_needed_services = [service for service in _SERVICES
                                if settings[service]["enabled"] or settings[service]["early_refresh"]]
        # 只在用户想真的启用时才强校验账号——纯粹想关掉所有开关的话，不该被
        # "邮箱格式不对"这种校验拦住保存不了。
        if mail_needed_services and (not from_addr or "@" not in from_addr):
            _show_alert(
                _tr(lang, "配置失败", "配置失敗", "Configuration failed"),
                _tr(lang, "邮箱地址无效。", "郵箱地址無效。", "Invalid email address."),
                ok=_tr(lang, "好", "好", "OK"))
            return
        if mail_needed_services and detect_mail_provider(from_addr) is None:
            _show_alert(
                _tr(lang, "暂不支持该邮箱", "暫不支援該郵箱", "Unsupported email provider"),
                _tr(lang,
                    "目前只支持 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                    "目前只支援 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                    "Currently only Gmail / QQ / 163 / 126 / Outlook / iCloud are supported."),
                ok=_tr(lang, "好", "好", "OK"))
            return
        # 组件校验只针对"异常/恢复"状态通知——提前刷新提醒不依赖 status 组件
        # 勾选，不能拿同一份 enabled_services 混着校验。
        missing_components = [service for service in enabled_services
                              if not settings[service]["components"]]
        if missing_components:
            names = "、".join("Claude Code" if service == "claude" else "CodeX"
                              for service in missing_components)
            _show_alert(
                _tr(lang, "配置失败", "配置失敗", "Configuration failed"),
                _tr(lang, "请至少为 {names} 选择一个邮件监控的状态组件。",
                    "請至少為 {names} 選擇一個郵件監控的狀態元件。",
                    "Select at least one status component to notify for {names}.", names=names),
                ok=_tr(lang, "好", "好", "OK"))
            return
        account_changed = from_addr != self._state.get("mail_from")
        if auth_code:
            mail_set_auth_code(from_addr, auth_code)
            auth_code_saved = True
            auth_code_for_session = auth_code
        elif mail_needed_services:
            # 这里是用户刚点“保存”的前台动作，若 Keychain 需要解锁可合理地
            # 请求授权；取到后缓存到本进程，后续后台轮询不会再读取 Keychain。
            auth_code_for_session = mail_get_auth_code(from_addr)
            if account_changed or not auth_code_for_session:
                _show_alert(
                    _tr(lang, "缺少授权码", "缺少授權碼", "Auth code required"),
                    _tr(lang,
                        "换了新邮箱账号，必须同时填写该账号的授权码。",
                        "換了新郵箱帳號，必須同時填寫該帳號的授權碼。",
                        "You switched to a new account — its auth code is required."),
                    ok=_tr(lang, "好", "好", "OK"))
                return
            auth_code_saved = True
        else:
            # 同一账号未填新授权码：继续沿用上一次已经保存的那份。换账号且
            # 没有启用通知时则明确标记为未保存，不能把旧账号的圆点带过去。
            auth_code_saved = self._state.get("mail_auth_code_saved", False) and not account_changed
            auth_code_for_session = None if account_changed else self._mail_auth_code
        if account_changed:
            old_addr = self._state.get("mail_from")
            if old_addr:
                mail_delete_auth_code(old_addr)
        self._state["mail_from"] = from_addr
        self._state["mail_to"] = to_addr
        self._state["mail_auth_code_saved"] = auth_code_saved
        self._mail_auth_code = auth_code_for_session
        for service in _SERVICES:
            self._state[f"mail_notify_{service}"] = settings[service]["enabled"]
            self._state[f"mail_notify_{service}_early_refresh"] = settings[service]["early_refresh"]
            self._state[f"mail_notify_{service}_components"] = settings[service]["components"]
        _save_state(self._state)
        self._update_status_checks()

    def _update_bar_checks(self):
        lang = self._lang()
        bar = self._state.get("bar_services") or list(_SERVICES)
        self._bar_claude.title = ("✓ " if "claude" in bar else "  ") + "Claude Code"
        self._bar_codex.title  = ("✓ " if "codex"  in bar else "  ") + "CodeX"
        style = self._state.get("bar_style", "both")
        self._bar_style_both.title = ("✓ " if style == "both"    else "  ") + _tr(lang, "数字 + 电池", "數字 + 電池", "Number + battery")
        self._bar_style_num.title  = ("✓ " if style == "number"  else "  ") + _tr(lang, "仅数字", "僅數字", "Number only")
        self._bar_style_bat.title  = ("✓ " if style == "battery" else "  ") + _tr(lang, "仅电池", "僅電池", "Battery only")
        summary = _tr(lang, "全部", "全部", "All") if len(bar) == 2 else (
            "Claude Code" if "claude" in bar else "CodeX"
        )
        self._bar_menu.title = _tr(lang, "菜单栏图标（{summary}）", "選單列圖示（{summary}）", "Menu bar icons ({summary})", summary=summary)

    def _update_theme_labels(self):
        lang = self._lang()
        self._theme_menu.title = _tr(lang, "面板主题", "面板主題", "Panel theme")
        self._theme_items["auto"].title = _tr(lang, "跟随系统", "跟隨系統", "Follow system")
        self._theme_items["light"].title = _tr(lang, "浅色", "淺色", "Light")
        self._theme_items["dark"].title = _tr(lang, "深色", "深色", "Dark")

    def _set_panel_theme(self, theme):
        self._state["panel_theme"] = theme
        _save_state(self._state)
        self._apply_panel_theme()

    def _apply_panel_theme(self):
        theme = self._state["panel_theme"]
        name = {"light": AppKit.NSAppearanceNameAqua,
                "dark": AppKit.NSAppearanceNameDarkAqua}.get(theme)
        # 清除菜单的显式外观，让 AppKit 自动跟随系统后续变化。
        self.menu._menu.setAppearance_(AppKit.NSAppearance.appearanceNamed_(name) if name else None)
        for key, item in self._theme_items.items():
            item.state = int(key == theme)

    def _update_panel_checks(self):
        lang = self._lang()
        panel = self._state.get("panel_services") or []
        self._panel_claude.title = ("✓ " if "claude" in panel else "  ") + "Claude Code"
        self._panel_codex.title  = ("✓ " if "codex"  in panel else "  ") + "CodeX"
        if not panel:
            summary = _tr(lang, "无", "無", "None")
        elif len(panel) == 2:
            summary = _tr(lang, "全部", "全部", "All")
        else:
            summary = "Claude Code" if "claude" in panel else "CodeX"
        self._panel_menu.title = _tr(lang, "详情面板（{summary}）", "詳情面板（{summary}）", "Detail panel ({summary})", summary=summary)

    # ── 立即刷新 ──────────────────────────────────────────────────────────────

    def _force_refresh(self, _):
        try:
            _CACHE_PATH.unlink()
        except Exception:
            pass
        # 后台拉，不卡 UI；新数据 ≤几秒内通过 _apply_pending 落到菜单上
        self._kick_background_fetch()

    # ── 检查更新 ──────────────────────────────────────────────────────────────

    def _check_for_updates(self, _):
        if self._update_checking or self._updating:
            return
        self._update_checking = True
        self._check_update_item.title = _tr(self._lang(), "检查更新…", "檢查更新…", "Checking for updates…")
        threading.Thread(target=self._async_check_update, daemon=True).start()

    def _async_check_update(self):
        """后台线程：查 GitHub 最新 Release。不能调任何 rumps/AppKit UI。"""
        result = _fetch_latest_release_info()
        with self._update_lock:
            self._update_pending = result

    def _show_update_result(self, result):
        lang = self._lang()
        if result.get("error"):
            _show_alert(
                _tr(lang, "检查更新失败", "檢查更新失敗", "Update Check Failed"),
                _tr(lang,
                    "无法连接 GitHub，请检查网络后重试。",
                    "無法連接 GitHub，請檢查網絡後重試。",
                    "Could not reach GitHub. Check your network and try again.",
                ),
                ok=_tr(lang, "好", "好", "OK"),
            )
            return
        latest = result["latest"]
        if _version_tuple(latest) <= _version_tuple(__version__):
            _show_alert(
                _tr(lang, "已是最新版本", "已是最新版本", "You're Up to Date"),
                _tr(lang,
                    "当前版本 {__version__} 已是最新。",
                    "目前版本 {__version__} 已是最新。",
                    "Current version {__version__} is the latest.",
                    __version__=__version__,
                ),
                ok=_tr(lang, "好", "好", "OK"),
            )
            return

        if not result.get("asset_url"):
            # 防御性兜底：没在 Release 里找到 DMG 资产（比如某次发版漏传），
            # 回退到旧的"打开下载页"手动流程。
            opened = _show_alert(
                _tr(lang, "发现新版本", "發現新版本", "Update Available"),
                _tr(lang,
                    "最新版本 {latest}，当前版本 {__version__}。是否打开下载页？",
                    "最新版本 {latest}，目前版本 {__version__}。是否開啟下載頁？",
                    "Latest version {latest}, current version {__version__}. Open the download page?",
                    latest=latest, __version__=__version__,
                ),
                ok=_tr(lang, "打开下载页", "開啟下載頁", "Open Download Page"),
                cancel=_tr(lang, "取消", "取消", "Cancel"),
            )
            if opened:
                page_url = _GITEE_RELEASES_PAGE_URL if result.get("source") == "gitee" else _RELEASES_PAGE_URL
                webbrowser.open(page_url)
            return

        # 唯一一次确认：点了"立即更新"之后不再有二次确认，直接下载校验完就
        # 退出重启（对齐 Claude App / Codex App / Trae 国际版的一键更新体验）。
        # 仅测试用：Stage 3 端到端联调需要在真实冻结环境里跑通全流程但没有
        # 人工点击 NSAlert 的手段，用一个显式的 autotest 环境变量跳过这一次
        # 确认——只影响这一个弹窗，不影响其它任何提示；生产环境不会设置这个
        # 变量，行为和现在完全一致。
        if os.environ.get("AI_LIMIT_AUTOTEST_SKIP_CONFIRM") == "1":
            update_now = True
        else:
            update_now = _show_alert(
                _tr(lang, "发现新版本", "發現新版本", "Update Available"),
                _tr(lang,
                    "最新版本 {latest}，当前版本 {__version__}。是否立即更新？",
                    "最新版本 {latest}，目前版本 {__version__}。是否立即更新？",
                    "Latest version {latest}, current version {__version__}. Update now?",
                    latest=latest, __version__=__version__,
                ),
                ok=_tr(lang, "立即更新", "立即更新", "Update Now"),
                cancel=_tr(lang, "取消", "取消", "Cancel"),
            )
        if update_now:
            self._start_update(result)

    def _start_update(self, result):
        if self._updating:
            return
        self._updating = True
        self._check_update_item.title = _tr(self._lang(), "更新中…", "更新中…", "Updating…")
        threading.Thread(
            target=self._async_download_and_verify_update,
            args=(result["asset_url"], result["latest"], result.get("source")),
            daemon=True,
        ).start()

    def _async_download_and_verify_update(self, asset_url, expected_version, source):
        """后台线程：下载 + 签名公证校验一键更新的 DMG。不能调任何 rumps/AppKit
        UI。任一步失败清理本次临时目录，成功则保留（helper 脚本负责最终清理）。"""
        dest_dir = pathlib.Path(tempfile.mkdtemp(prefix="ai-limit-update-"))
        try:
            dmg_path = _download_release_dmg(asset_url, dest_dir)
            app_path = _verify_dmg(dmg_path, expected_version, dest_dir)
            result = {"ok": True, "app_path": app_path}
        except _UpdateFailed as e:
            shutil.rmtree(dest_dir, ignore_errors=True)
            result = {"ok": False, "reason": e.reason, "detail": e.detail, "source": source}
        except Exception as e:
            shutil.rmtree(dest_dir, ignore_errors=True)
            result = {"ok": False, "reason": "unexpected", "detail": str(e), "source": source}
        with self._download_lock:
            self._download_pending = result

    def _trigger_restart_update(self, verified_app_path):
        """校验通过后：把 helper 脚本拷到本次更新的临时目录、detached 启动、
        立即退出主进程，交给 helper 完成"等旧进程退出 -> 替换 -> 拉起新版"。
        目标路径动态推导（不硬编码 /Applications/AI Limit.app），非打包运行
        环境（开发时直接跑 .py）直接拒绝，因为推导不出真实的 .app bundle。"""
        lang = self._lang()
        if not getattr(sys, "frozen", False):
            self._updating = False
            self._check_update_item.title = _tr(lang, "检查更新", "檢查更新", "Check for Updates")
            _show_alert(
                _tr(lang, "无法自动更新", "無法自動更新", "Cannot Auto-Update"),
                _tr(lang,
                    "当前不是打包运行环境，无法自动重启更新，请手动下载安装。",
                    "目前並非以封裝版本執行，無法自動重新啟動更新，請手動下載安裝。",
                    "Not running as a packaged app; cannot auto-restart. Please install manually.",
                ),
                ok=_tr(lang, "好", "好", "OK"),
            )
            return

        target_app = pathlib.Path(sys.executable).resolve().parents[2]
        helper_src = target_app / "Contents" / "Resources" / _UPDATER_SCRIPT_NAME
        dest_dir = verified_app_path.parent.parent  # <tmp>/verified/AI Limit.app -> <tmp>
        helper_copy = dest_dir / _UPDATER_SCRIPT_NAME
        log_path = dest_dir / "updater.log"

        try:
            shutil.copy2(helper_src, helper_copy)
            os.chmod(helper_copy, 0o755)
            subprocess.Popen(
                [str(helper_copy), str(verified_app_path), str(target_app),
                 str(os.getpid()), str(log_path), str(_UPDATE_FAILED_MARKER), str(dest_dir)],
                start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except Exception as e:
            self._updating = False
            self._check_update_item.title = _tr(lang, "检查更新", "檢查更新", "Check for Updates")
            _show_alert(
                _tr(lang, "更新失败", "更新失敗", "Update Failed"),
                _tr(lang, "无法启动更新程序：{e}", "無法啟動更新程式：{e}", "Could not start updater: {e}", e=e),
                ok=_tr(lang, "好", "好", "OK"),
            )
            return

        self._quit(None)


if __name__ == "__main__":
    AiLimitApp().run()
