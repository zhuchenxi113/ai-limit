"""Run with the packaged Qt runtime in the isolated Windows acceptance guest."""
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "menubar" / "windows"))

from PySide6.QtCore import QSettings, QTemporaryDir
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu
import guard_dialog as guard
import guard_strings


def main():
    app = QApplication([])
    temp = QTemporaryDir()
    controller = guard.GuardController(lambda: "zh-Hans")
    controller.preferences = QSettings(temp.filePath("guard.ini"), QSettings.IniFormat)
    controller.timer.stop()
    menu = QMenu()
    controller.add_menu(menu)
    assert isinstance(controller.action, QAction)
    assert len(guard_strings._ROWS) == 15
    for lang in guard_strings._ROWS:
        assert all(guard.labels(lang).values())
    adapters = [dict(Name="Meta", Default=True, Prefixes=[]),
                dict(Name="Ethernet", Default=True, Prefixes=["192.0.2.10/24", "2001:db8:1::10/64"])]
    def wait():
        deadline = time.monotonic() + 5
        while controller.busy:
            assert time.monotonic() < deadline
            app.processEvents()
    with patch.object(guard, "installed", return_value=False), patch.object(
        guard, "query", side_effect=lambda action: {"Status":"disabled"} if action == "status" else {"Adapters":adapters}
    ), patch.object(guard, "elevated", side_effect=OSError("cancelled")) as elevate:
        controller.action.trigger()
        wait()
        dialog = controller.dialog
        assert dialog and dialog.isVisible() and not dialog.off.isEnabled()
        assert not dialog.checks[0][0].isChecked() and dialog.checks[1][0].isChecked()
        dialog.apply.click()
        assert dialog.status.text() == dialog.t["invalid"]
        dialog.groups["Google"].click()
        dialog.mode.setCurrentIndex(2)
        with patch.object(guard.QMessageBox, "question", return_value=guard.QMessageBox.Yes):
            dialog.apply.click()
        wait()
        assert elevate.call_args.args[0][-1] == "192.0.2.0/24,2001:db8:1::/64"
        assert "cancelled" in dialog.details.text()
        dialog.close()
        assert controller.dialog is None
        controller.pending = "apply"
        controller.finish({"Status":"configured"}, [], "")
        issue = {"Status":"degraded","Issues":["rule_missing:test"]}
        with patch.object(controller, "run") as run:
            controller.finish(issue, None, "")
            controller.finish(issue, None, "")
            run.assert_called_once_with(["repair"], background=True)
        assert controller.warned
        assert not guard.repairable({"Status":"degraded","Issues":["tunnel_unavailable_or_changed"]})
    print("DIALOG_PASS=True")


if __name__ == "__main__":
    main()
