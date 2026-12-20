import os
import pathlib
import sys
import unittest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = pathlib.Path(__file__).resolve().parents[1]
WINDOWS_DIR = ROOT / "menubar" / "windows"
sys.path[:0] = [str(WINDOWS_DIR), str(ROOT)]

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFont

from ai_limit_i18n import LANGS
from usage_panel import UsagePanel


class _TrayStub:
    def __init__(self):
        self._state = {"panel_services": ["claude", "codex"]}


class UsagePanelResetTipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_only_the_7d_row_has_date_and_remaining_time_tooltip(self):
        import datetime
        panel = UsagePanel(_TrayStub(), dark=False)
        soon = (datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=2, minutes=30)).isoformat()
        later = (datetime.datetime.now(datetime.timezone.utc)
                 + datetime.timedelta(days=3, hours=5, minutes=30)).isoformat()
        claude = {"5h_left": 80, "7d_left": 60, "5h_reset": soon, "7d_reset": later, "plan": "pro"}
        panel.set_data(claude, None, None, None, "zh-Hans", 1)

        five_h, seven_d = panel.claude.rows
        self.assertEqual(five_h.reset.toolTip(), "")
        self.assertIn("剩3天5小时", seven_d.reset.toolTip())
        # 行内文字仍是「周几 时间点」，日期/剩余时间只在悬停提示里。
        self.assertNotIn("剩", seven_d.reset.text())

    def test_unavailable_window_has_no_tooltip(self):
        panel = UsagePanel(_TrayStub(), dark=False)
        codex = {"5h_left": None, "7d_left": None, "5h_reset": None, "7d_reset": None, "plan": "plus"}
        panel.set_data(None, codex, None, None, "en", 1)
        for row in panel.codex.rows:
            self.assertEqual(row.reset.toolTip(), "")


class UsagePanelLinkTipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_link_tooltip_matches_actual_browser(self):
        from unittest import mock
        import firefox_win
        for found, expected in ((r"C:firefox.exe", "Open in Firefox"), (None, "Open in default browser")):
            with mock.patch.object(firefox_win, "find_firefox", return_value=found):
                panel = UsagePanel(_TrayStub(), dark=False)
                panel.set_data(None, None, None, None, "en", 1)
            self.assertEqual(panel.claude_link.toolTip(), expected)
            self.assertEqual(panel.codex_link.toolTip(), expected)


class UsagePanelLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_theme_switch_updates_existing_panel_colors(self):
        panel = UsagePanel(_TrayStub(), dark=True)
        codex = {"5h_left": 80, "7d_left": 60, "5h_reset": None, "7d_reset": None}
        for dark, surface, text, bar in (
            (False, "#f9f9f9", "#1b1b1b", "#202123"),
            (True, "#202020", "#f5f5f5", "#f2f2f2"),
        ):
            panel.set_dark(dark)
            panel.set_data(None, codex, None, None, "en", 1)
            self.assertEqual(panel._palette["surface"], surface)
            self.assertEqual(panel.refresh_button._color.name(), text)
            self.assertEqual(panel.codex_link._color.name(), text)
            self.assertIn(bar, panel.codex.rows[0].progress.styleSheet())
            self.assertEqual(panel.codex.rows[0].progress.value(), 80)

    def test_english_updates_static_links_and_tooltips(self):
        panel = UsagePanel(_TrayStub(), dark=False)
        panel.set_data(None, None, None, None, "en", 1)

        self.assertEqual(panel.claude_link.text(), "Claude usage")
        self.assertEqual(panel.codex_link.text(), "Codex usage")
        self.assertEqual(panel.refresh_button.toolTip(), "Refresh now")
        self.assertEqual(panel.more_button.toolTip(), "More settings")

    def test_product_title_uses_semibold_weight(self):
        panel = UsagePanel(_TrayStub(), dark=False)
        panel.ensurePolished()
        self.assertGreaterEqual(panel.title.font().weight(), QFont.Weight.DemiBold)

    def test_language_switch_updates_existing_panel_controls(self):
        panel = UsagePanel(_TrayStub(), dark=False)
        panel.set_data(None, None, None, None, "zh-Hans", 1)
        panel.set_data(None, None, None, None, "en", 1)

        self.assertNotIn("用量页", panel.claude_link.text())
        self.assertNotIn("分析页", panel.codex_link.text())
        self.assertNotIn("刷新", panel.refresh_button.toolTip())
        self.assertNotIn("设置", panel.more_button.toolTip())

    def test_usage_link_labels_fit_in_every_language(self):
        panel = UsagePanel(_TrayStub(), dark=False)
        panel.ensurePolished()
        panel.show()
        for lang in LANGS:
            with self.subTest(lang=lang):
                panel.set_data(None, None, None, None, lang, 1)
                self.app.processEvents()
                for button in (panel.claude_link, panel.codex_link):
                    self.assertGreaterEqual(button.width(), button.sizeHint().width())
        panel.close()

    def test_only_services_with_enabled_tray_icons_show_account_warnings(self):
        tray = _TrayStub()
        tray._state["bar_services"] = ["codex"]
        panel = UsagePanel(tray, dark=False)
        claude = {"error": "Sign in to claude.ai with Firefox", "account_warning": True}
        codex = {"error": "Sign in to chatgpt.com with Firefox", "account_warning": True}
        panel.set_data(claude, codex, None, None, "en", 1)
        self.assertFalse(panel.claude.isHidden())
        self.assertTrue(panel.claude.error.isHidden())
        self.assertEqual(panel.claude.error.text(), "")
        self.assertFalse(panel.codex.error.isHidden())

        tray._state["bar_services"] = ["claude"]
        panel.set_data(claude, codex, None, None, "en", 1)
        self.assertFalse(panel.claude.error.isHidden())
        self.assertTrue(panel.codex.error.isHidden())


if __name__ == "__main__":
    unittest.main()
