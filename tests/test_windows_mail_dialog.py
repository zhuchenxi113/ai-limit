import os
import pathlib
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "menubar" / "windows"), str(ROOT)]

from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QScrollArea

from ai_limit_i18n import LANGS
from mail_dialog import MailSettingsDialog
from usage import status_channels


@pytest.mark.parametrize("language", LANGS)
def test_mail_dialog_keeps_translated_text_visible_when_scrolling(language):
    app = QApplication.instance() or QApplication([])
    services = ("claude", "codex")
    settings = {service: {"enabled": False, "components": []} for service in services}
    names = {
        service: [(key, name) for key, _component_id, name in status_channels(service)]
        for service in services
    }
    dialog = MailSettingsDialog(language, "", "", False, settings, names)
    try:
        dialog.show()
        app.processEvents()
        scroll = dialog.findChild(QScrollArea)
        assert scroll.widget().width() <= scroll.viewport().width()
        for label in dialog.findChildren(QLabel):
            if label.isVisible() and label.wordWrap():
                assert label.height() >= label.heightForWidth(label.width()), label.text()
        for button in dialog.findChildren(QPushButton):
            assert button.width() >= button.sizeHint().width(), button.text()
    finally:
        dialog.close()
