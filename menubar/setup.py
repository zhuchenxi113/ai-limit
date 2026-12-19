"""py2app 构建脚本

构建命令（必须用 homebrew Python，**不能用 Anaconda Python**）：

    /opt/homebrew/bin/python3.13 setup.py py2app

为什么：Anaconda Python 的 C 扩展（_sqlite3 / _ssl / lz4 等）依赖 Anaconda
私有 dylib（libsqlite3.0、libssl.3、liblz4.1 等），py2app 默认不打包这些
dylib，导致 bundle 运行时找不到符号。homebrew / python.org 的 Python 用
系统级 libsqlite3、libssl 等，可以直接打包成可分发的 .app。
"""
import os
import sys
import pathlib

# 让 py2app 看到项目根的 usage.py
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from setuptools import setup

APP = ["ai-limit-app.py"]
resources = ["ai-limit-updater.sh"]
vendored_guard = pathlib.Path(__file__).with_name("ai_guard.py")
component = os.environ.get("AI_LIMIT_AI_GUARD_SCRIPT")
if component or vendored_guard.is_file():
    script = pathlib.Path(component or vendored_guard).resolve(strict=True)
    if script.name != "ai_guard.py" or not script.is_file():
        raise ValueError("AI_LIMIT_AI_GUARD_SCRIPT must point to ai_guard.py")
    resources.append(str(script))

OPTIONS = {
    "argv_emulation": False,
    "iconfile": "ai-limit.icns",
    # ai_limit_i18n：可选语言在 locales/ 下按需动态 import，必须整包带上
    "packages": ["rumps", "browser_cookie3", "Cryptodome", "keyring", "ai_limit_i18n"],
    "includes": ["usage"],
    # usage.py imports menubar.windows only on Windows; collecting the namespace
    # here recursively copies this build directory into the macOS app.
    "excludes": ["menubar"],
    "resources": resources,
    "plist": {
        "LSUIElement": True,                          # 不在 Dock 显示
        "CFBundleName": "AI Limit",
        "CFBundleDisplayName": "AI Limit",
        "CFBundleExecutable": "ai-limit",             # 保持可执行文件名/进程名稳定，不随显示名变化
        "CFBundleIdentifier": "com.zhuchenxi.ai-limit",
        "CFBundleVersion": "0.3.42",
        "CFBundleShortVersionString": "0.3.42",
        "NSHumanReadableCopyright": "© 2026 zhuchenxi",
    },
}

setup(
    name="ai-limit",
    app=APP,
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
