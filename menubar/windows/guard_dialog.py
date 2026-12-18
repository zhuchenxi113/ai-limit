"""Windows direct connection protection with opt-in repair of missing rules."""
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import threading
import winreg

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
    QGroupBox, QLabel, QMessageBox, QScrollArea, QVBoxLayout, QWidget,
)
from guard_strings import labels

GROUPS = ("Anthropic", "Cloudflare", "Google", "GitHub")
MODES = ("native", "nat", "mirrored")
GUARD = Path(sys.executable if getattr(sys, "frozen", False) else __file__).with_name("ai-guard.exe")
KEY = r"SOFTWARE\AI Limit\Windows Guard"


def installed():
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
            return True
    except FileNotFoundError:
        return False


def query(action):
    result = subprocess.run([str(GUARD), action], capture_output=True, encoding="utf-8",
                            errors="replace", timeout=90, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode not in (0, 2):
        raise RuntimeError(result.stderr.strip() or str(result.returncode))
    return json.loads(result.stdout)


def elevated(args):
    import win32event
    import win32process
    from win32com.shell import shell, shellcon
    handle = shell.ShellExecuteEx(
        fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | 0x100,  # SEE_MASK_NOASYNC
        lpVerb="runas", lpFile=str(GUARD), lpDirectory=str(GUARD.parent),
        lpParameters=subprocess.list2cmdline(args), nShow=0)["hProcess"]
    try:
        win32event.WaitForSingleObject(handle, win32event.INFINITE)
        return win32process.GetExitCodeProcess(handle)
    finally:
        handle.Close()


def policy_args(services, mode, tunnel, adapters):
    if not services or not adapters or not tunnel or mode not in MODES:
        raise ValueError
    names = [a["Name"] for a in adapters]
    if tunnel in names or any(not n or "," in n for n in names + [tunnel]):
        raise ValueError
    args = ["apply", "-Service", ",".join(services), "-ClientMode", mode,
            "-TunnelAlias", tunnel, "-UplinkAlias", ",".join(names)]
    if mode == "mirrored":
        networks = set()
        for adapter in adapters:
            if not adapter["Prefixes"]:
                raise ValueError
            for prefix in adapter["Prefixes"]:
                networks.add(str(ipaddress.ip_network(prefix, strict=False)))
        args += ["-WslUplinkPrefix", ",".join(sorted(networks))]
    return args


def repairable(status):
    issues = status.get("Issues") or []
    return status["Status"] == "degraded" and bool(issues) and all(
        issue.startswith(("rule_missing:", "route_missing:")) for issue in issues)


class GuardController(QObject):
    completed = Signal(object, object, str)

    def __init__(self, language):
        super().__init__()
        self.language = language
        self.preferences = QSettings("AI Limit", "Guard")
        self.pending = None
        self.dialog = self.action = self.notice = None
        self.busy = self.attempted = self.warned = False
        self.state = {}
        self.adapters = []
        self.completed.connect(self.finish)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(60000)
        QTimer.singleShot(3000, self.poll)

    def add_menu(self, menu):
        self.action = menu.addAction(labels(self.language())["title"])
        self.action.triggered.connect(self.open)
        self.update_label()

    def update_label(self):
        if self.action:
            text = labels(self.language())
            status = self.state.get("Status")
            caption = text["title"]
            if status and status != "disabled":
                caption += " · " + text[status]
            self.action.setText(caption)

    def open(self):
        if self.dialog:
            self.dialog.raise_()
            return
        self.dialog = GuardDialog(self)
        self.dialog.show()
        if not self.busy:
            self.run()

    def poll(self):
        if self.busy or self.dialog:
            return
        try:
            if installed() or self.state.get("Status") not in (None, "disabled"):
                self.run(background=True)
        except OSError as exc:
            self.finish({"Status": "unknown"}, [], str(exc))

    def run(self, args=None, background=False):
        if self.busy:
            return
        self.busy = True
        self.pending = args[0] if args else None
        if self.dialog:
            self.dialog.waiting()

        def worker():
            error = ""
            adapters = None if background else []
            try:
                if args:
                    try:
                        code = elevated(args)
                        if code:
                            error = str(code)
                    except Exception as exc:
                        error = str(exc)
                result = query("status")
                if result["Status"] not in ("configured", "disabled", "degraded"):
                    raise ValueError("status")
                if not background:
                    adapters = query("discover")["Adapters"]
            except Exception as exc:
                result = {"Status": "unknown"}
                error = str(exc)
            self.completed.emit(result, adapters, error)

        threading.Thread(target=worker, daemon=True).start()

    def finish(self, state, adapters, error):
        self.busy = False
        action, self.pending = self.pending, None
        self.state = state
        self.adapters = adapters
        self.update_label()
        status = state["Status"]
        if status == "disabled":
            if self.preferences.contains("managed"):
                self.preferences.remove("managed")
        elif action == "apply" and not error and status == "configured":
            self.preferences.setValue("managed", True)
        if status in ("configured", "disabled"):
            self.attempted = self.warned = False
        if self.dialog and adapters is None:
            self.run()
            return
        if self.dialog:
            self.dialog.render(state, adapters, error)
            return
        if repairable(state) and not self.attempted and self.preferences.value("managed", False, type=bool):
            self.attempted = True
            self.run(["repair"], background=True)
            return
        if status in ("degraded", "unknown") and not self.warned:
            self.warned = True
            t = labels(self.language())
            self.notice = QMessageBox(QMessageBox.Warning, t["title"], t[status])
            self.notice.setDetailedText(error or "\n".join(state.get("Issues") or []))
            self.notice.show()


class GuardDialog(QDialog):
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.t = t = labels(controller.language())
        self.setWindowTitle(t["title"])
        self.resize(510, min(575, self.screen().availableGeometry().height() - 60))
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.finished.connect(lambda _: setattr(controller, "dialog", None))
        layout = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        layout.addWidget(scroll)
        self.body = QWidget()
        scroll.setWidget(self.body)
        form = QVBoxLayout(self.body)
        group = QGroupBox(t["services"])
        grid = QGridLayout(group)
        self.groups = {}
        for i, name in enumerate(GROUPS):
            self.groups[name] = QCheckBox(name)
            grid.addWidget(self.groups[name], i // 2, i % 2)
        form.addWidget(group)
        choices = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItems(["Windows", "Windows + WSL2 (NAT)", "Windows + WSL2 (" + t["mirror"] + ")"])
        self.tunnel = QComboBox()
        choices.addRow(t["scope"], self.mode)
        choices.addRow(t["tunnel"], self.tunnel)
        form.addLayout(choices)
        box = QGroupBox(t["uplinks"])
        self.links = QVBoxLayout(box)
        self.checks = []
        form.addWidget(box)
        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.PlainText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addWidget(self.details)
        form.addStretch()
        self.buttons = QDialogButtonBox()
        layout.addWidget(self.buttons)
        self.apply = self.buttons.addButton(t["apply"], QDialogButtonBox.ApplyRole)
        self.off = self.buttons.addButton(t["off"], QDialogButtonBox.DestructiveRole)
        self.refresh = self.buttons.addButton(t["refresh"], QDialogButtonBox.ActionRole)
        self.buttons.addButton(t["close"], QDialogButtonBox.RejectRole)
        self.buttons.rejected.connect(self.reject)
        self.refresh.clicked.connect(lambda: controller.run())
        self.apply.clicked.connect(self.save)
        self.off.clicked.connect(lambda: self.confirm(["disable"]))
        self.tunnel.currentTextChanged.connect(self.sync)
        self.waiting()

    def waiting(self):
        self.status.setText(self.t["checking"])
        self.body.setEnabled(False)
        for button in (self.apply, self.off, self.refresh):
            button.setEnabled(False)

    def render(self, state, adapters, error):
        status = state["Status"]
        t = self.t
        mode = state.get("ClientMode")
        self.status.setText(t[status] + (" · Windows + WSL2" if mode in MODES[1:] else
                                         " · Windows" if mode == "native" else ""))
        self.details.setText("\n".join(filter(None, [t["failed"] + " " + error if error else "",
            *dict.fromkeys(state.get("Issues") or []), t["warning"]])))
        for name, checkbox in self.groups.items():
            checkbox.setChecked(name in (state.get("Services") or []))
        self.mode.setCurrentIndex(MODES.index(mode) if mode in MODES else 0)
        for check, _ in self.checks:
            self.links.removeWidget(check)
            check.deleteLater()
        self.checks = []
        self.tunnel.clear()
        self.tunnel.addItems([a["Name"] for a in adapters])
        self.tunnel.setCurrentIndex(self.tunnel.findText(state.get("Tunnel") or "Meta"))
        for adapter in adapters:
            name = adapter["Name"]
            check = QCheckBox(name.replace("&", "&&"))
            check.setChecked(name in (state.get("Uplinks") or []) if mode else adapter["Default"])
            self.links.addWidget(check)
            self.checks.append((check, adapter))
        self.sync()
        self.body.setEnabled(True)
        self.apply.setEnabled(bool(adapters) and status != "unknown")
        self.off.setEnabled(status in ("configured", "degraded"))
        self.refresh.setEnabled(True)

    def sync(self):
        for check, adapter in self.checks:
            is_tunnel = adapter["Name"] == self.tunnel.currentText()
            check.setEnabled(not is_tunnel)
            if is_tunnel:
                check.setChecked(False)

    def save(self):
        try:
            args = policy_args([s for s, box in self.groups.items() if box.isChecked()],
                               MODES[self.mode.currentIndex()], self.tunnel.currentText(),
                               [a for box, a in self.checks if box.isChecked()])
        except ValueError:
            self.status.setText(self.t["invalid"])
            return
        self.confirm(args)

    def confirm(self, args):
        info = self.t["off"] if args[0] == "disable" else self.t["warning"] + "\n\n" + " · ".join(args[2::2])
        if QMessageBox.question(self, self.windowTitle(), info, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) == QMessageBox.Yes:
            self.controller.run(args)
