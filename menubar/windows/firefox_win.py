"""用 Firefox 打开网页。

Windows 版的 Claude/Codex 浏览器额度只读 Firefox 的 Cookie，
Claude/Codex 用量页也应在同一个浏览器里打开，那里才有登录态；系统默认浏览器可能是
别的。找不到 Firefox 时退回系统默认浏览器，不能因此打不开。
"""
import os
import subprocess
import webbrowser

_APP_PATHS_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe"
_FALLBACK_DIRS = ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")


def find_firefox() -> str | None:
    """先查注册表 App Paths（安装器登记的位置），再查常见安装目录。"""
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, _APP_PATHS_KEY.replace("\\\\", "\\")) as key:
                    path = winreg.QueryValue(key, None)
                if path and os.path.isfile(path):
                    return path
            except OSError:
                continue
    except ImportError:
        pass
    for var in _FALLBACK_DIRS:
        base = os.environ.get(var)
        if base:
            path = os.path.join(base, "Mozilla Firefox", "firefox.exe")
            if os.path.isfile(path):
                return path
    return None


def open_url(url: str) -> None:
    exe = find_firefox()
    if exe:
        try:
            subprocess.Popen([exe, url], close_fds=True)
            return
        except OSError:
            pass
    webbrowser.open(url)
