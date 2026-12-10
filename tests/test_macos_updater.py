"""macOS 版"检查更新"的 Release 挑选逻辑测试。

这个文件只能在 macOS 上真正跑起来：menubar/ai-limit-app.py 顶部硬依赖
`import rumps` 和 `import AppKit`，这两个库在其他平台上不存在，import
阶段就会失败。CI 目前只有 Windows job（见 .github/workflows/tests.yml），
这台机器也是 Windows——为了不让 `unittest discover` 在非 macOS 平台上
因为这一个文件就整体报错，整个模块加载放进 try/except，非 macOS 平台
下用 skipUnless 让这个文件的用例直接跳过，不影响其余测试。

2026-08-04：写这份测试的会话在 Windows 机器上没法自己跑一遍验证，只能
照 Windows 版同名测试 tests/test_windows_updater.py 的结构镜像写出来，
已确认在 Windows 上会被正确跳过（而不是报错），逻辑本身需要 macOS 会话
实际跑一遍确认。
"""
import importlib.util
import json
import pathlib
import sys
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
MENUBAR_DIR = ROOT / "menubar"
sys.path[:0] = [str(MENUBAR_DIR), str(ROOT)]

app = None
_load_error = None
if sys.platform == "darwin":
    try:
        spec = importlib.util.spec_from_file_location(
            "ai_limit_app_test", MENUBAR_DIR / "ai-limit-app.py"
        )
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
    except Exception as e:  # pragma: no cover - only exercised on macOS
        _load_error = e


@unittest.skipUnless(sys.platform == "darwin", "macOS-only: menubar/ai-limit-app.py requires rumps + AppKit")
class MacUpdaterReleaseScanTests(unittest.TestCase):
    def setUp(self):
        if _load_error is not None:
            self.fail(f"failed to import menubar/ai-limit-app.py on macOS: {_load_error!r}")
    def test_release_scan_skips_newest_release_missing_macos_asset(self):
        """单平台先发布期间，最新 Release 只有 Windows 资产时必须跳过去找上一条。"""
        releases = [
            {
                "tag_name": "v0.3.27",
                "assets": [
                    {"name": "ai-limit-windows-0.3.27-setup.exe", "browser_download_url": "exe"},
                ],
            },
            {
                "tag_name": "v0.3.26",
                "assets": [
                    {"name": "ai-limit-macos-0.3.26.dmg", "browser_download_url": "dmg"},
                ],
            },
        ]
        tag, asset_url, asset_name = app._pick_release_with_dmg_asset(releases)
        self.assertEqual(tag, "0.3.26")
        self.assertEqual(asset_url, "dmg")
        self.assertEqual(asset_name, "ai-limit-macos-0.3.26.dmg")

    def test_release_scan_skips_draft_and_prerelease_entries(self):
        releases = [
            {"tag_name": "v0.3.28", "draft": True, "assets": [
                {"name": "ai-limit-macos-0.3.28.dmg", "browser_download_url": "draft"},
            ]},
            {"tag_name": "v0.3.27", "prerelease": True, "assets": [
                {"name": "ai-limit-macos-0.3.27.dmg", "browser_download_url": "pre"},
            ]},
            {"tag_name": "v0.3.26", "assets": [
                {"name": "ai-limit-macos-0.3.26.dmg", "browser_download_url": "stable"},
            ]},
        ]
        tag, asset_url, _name = app._pick_release_with_dmg_asset(releases)
        self.assertEqual(tag, "0.3.26")
        self.assertEqual(asset_url, "stable")

    def test_release_scan_returns_none_when_no_release_has_macos_asset(self):
        releases = [
            {"tag_name": "v0.3.27", "assets": [
                {"name": "ai-limit-windows-0.3.27-setup.exe", "browser_download_url": "exe"},
            ]},
        ]
        self.assertEqual(
            app._pick_release_with_dmg_asset(releases),
            (None, None, None),
        )

    def test_fetch_latest_release_info_falls_back_through_release_history(self):
        """端到端：GitHub 返回的列表最新一条没有 macOS 资产时，取回的仍是上一条。"""
        releases = [
            {
                "tag_name": "v0.3.27",
                "assets": [
                    {"name": "ai-limit-windows-0.3.27-setup.exe", "browser_download_url": "exe"},
                ],
            },
            {
                "tag_name": "v0.3.26",
                "assets": [
                    {"name": "ai-limit-macos-0.3.26.dmg", "browser_download_url": "dmg"},
                ],
            },
        ]

        class _FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(releases)):
            result = app._fetch_latest_release_info()

        self.assertEqual(result["latest"], "0.3.26")
        self.assertEqual(result["source"], "github")
        self.assertEqual(result["asset_url"], "dmg")
        self.assertEqual(result["asset_name"], "ai-limit-macos-0.3.26.dmg")


if __name__ == "__main__":
    unittest.main()
