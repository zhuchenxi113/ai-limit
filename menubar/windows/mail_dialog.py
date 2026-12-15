"""邮件通知设置对话框（对应 macOS 版的 _show_mail_settings_dialog）。

一个页面配置全部：发件邮箱 / 授权码 / 收件邮箱 / 两个服务各自的开关与监控的状态
组件 / 发送测试邮件。邮箱、授权码、收件地址全局共用；Claude Code 与 Codex 各有
自己的通知开关、提前刷新开关和组件多选，组件勾选与托盘状态圆点的勾选相互独立。

返回 (from_addr, auth_code, to_addr, settings)；auth_code 留空表示沿用已保存的那份；
用户取消返回 None。settings[service] = {enabled, early_refresh, components(内部 key 列表)}。
"""
import threading

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

import usage
from lang_win import tr
from dialogs import app_icon, dialog_palette, show_alert

_SAVED_MARKER = "••••••••"
_CONTENT_WIDTH = 382   # 对话框 430 减去左右边距 24
_CHECK_TEXT_X = 26     # 勾选框指示器占用的宽度


def _ui_font(bold: bool = False) -> QFont:
    font = QFont("Microsoft YaHei UI")
    font.setPointSizeF(9.0)
    font.setBold(bold)
    return font


def _wrapped_height(font: QFont, text: str, width: int) -> int:
    """按指定宽度折行后的文字高度。德/俄/泰等语言的文案比中英文长得多，控件必须按
    折行后的真实高度留位置，不能依赖布局的 height-for-width（实测会把折行文字截掉一半）。"""
    rect = QFontMetrics(font).boundingRect(
        QRect(0, 0, width, 100000), int(Qt.TextFlag.TextWordWrap), text)
    return rect.height()
_SERVICE_TITLES = {"claude": "Claude Code", "codex": "Codex"}


class _Check(QCheckBox):
    """自绘勾选框。QSS 只改了文字样式时，Windows 11 原生样式在这个对话框里不画勾
    （真机渲染验证：选中状态显示成空框），指示器与对勾都由自己画，外观确定。"""

    def __init__(self, text: str, palette: dict, parent=None):
        super().__init__(text, parent)
        self._p = palette
        self.setFont(_ui_font())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # 长文案折成多行：高度按折行结果固定，指示器相对整块垂直居中。
        self.fit_text(_CONTENT_WIDTH)

    def fit_text(self, width: int):
        text_h = _wrapped_height(self.font(), self.text(), width - _CHECK_TEXT_X)
        self.setFixedHeight(max(24, text_h + 8))

    def sizeHint(self) -> QSize:
        return QSize(_CONTENT_WIDTH, self.height())

    def minimumSizeHint(self) -> QSize:
        return QSize(60, self.height())

    def paintEvent(self, event):
        p = self._p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box = QRectF(1.5, (self.height() - 16) / 2, 16, 16)
        if self.isChecked():
            painter.setPen(QPen(QColor(p["accent"]), 1))
            painter.setBrush(QColor(p["accent"]))
        else:
            painter.setPen(QPen(QColor(p["border"]), 1.2))
            painter.setBrush(QColor(p["control"]))
        painter.drawRoundedRect(box, 4, 4)
        if self.isChecked():
            tick = QPainterPath()
            tick.moveTo(QPointF(box.left() + 4.2, box.center().y() + 0.4))
            tick.lineTo(QPointF(box.left() + 7.1, box.center().y() + 3.3))
            tick.lineTo(QPointF(box.left() + 12.0, box.center().y() - 3.2))
            painter.setPen(QPen(QColor("white"), 1.8, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(tick)
        if self.hasFocus():
            painter.setPen(QPen(QColor(p["accent"]), 1, Qt.PenStyle.DotLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 4, 4)
        painter.setPen(QColor(p["fg"]))
        painter.setFont(self.font())
        painter.drawText(QRectF(_CHECK_TEXT_X, 0, self.width() - _CHECK_TEXT_X, self.height()),
                         int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
                             | Qt.TextFlag.TextWordWrap), self.text())


class MailSettingsDialog(QDialog):
    _test_finished = Signal(object)  # (ok: bool, detail: str)

    def __init__(self, lang, current_from, current_to, auth_code_saved, mail_settings,
                 status_names, parent=None):
        """status_names: {service: [(内部 key, 展示名), ...]}，展示名优先用 API 返回的官方名。"""
        super().__init__(parent)
        self._lang = lang
        self._saved_marker = _SAVED_MARKER if auth_code_saved else None
        self._status_names = status_names
        self.result_value = None
        self._testing = False
        self._closed = False
        self.setWindowTitle(tr(lang, "邮件通知", "郵件通知", "Mail Notification"))
        self.setWindowIcon(app_icon())
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setFixedWidth(430)

        p = dialog_palette()
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(10)

        # 第一句与 macOS 设置页同文（共用同一条译文），凭据管理器那句是 Windows 独有。
        intro = QLabel(tr(
            lang,
            "填写你自己的发件邮箱和授权码（不是登录密码）。目前仅支持 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
            "填寫你自己的寄件郵箱和授權碼（不是登入密碼）。目前僅支援 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
            "Enter your own sender mailbox and auth code (not your login password). "
            "Only Gmail / QQ / 163 / 126 / Outlook / iCloud are supported.")
            + " " + tr(lang, "授权码保存在 Windows 凭据管理器，不写入配置文件。",
                       "授權碼儲存在 Windows 認證管理員，不寫入設定檔。",
                       "The auth code is stored in Windows Credential Manager, never in the config file."))
        intro.setWordWrap(True)
        intro.setObjectName("hint")
        hint_font = _ui_font()
        hint_font.setPointSizeF(8.0)
        intro.setFont(hint_font)
        root.addWidget(intro)

        self.from_field = QLineEdit(current_from)
        self.from_field.setPlaceholderText(tr(lang, "发件邮箱", "寄件郵箱", "Sender mailbox"))
        self.code_field = QLineEdit(self._saved_marker or "")
        self.code_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.code_field.setPlaceholderText(tr(
            lang, "授权码（留空=沿用已保存的）", "授權碼（留空=沿用已儲存的）",
            "Auth code (blank = keep saved)"))
        self.to_field = QLineEdit(current_to)
        self.to_field.setPlaceholderText(tr(
            lang, "收件邮箱（留空=发给自己）", "收件郵箱（留空=寄給自己）",
            "Recipient mailbox (blank = yourself)"))
        for field in (self.from_field, self.code_field, self.to_field):
            root.addWidget(field)
        # 已保存的授权码只显示掩码；用户一进入输入框就清掉，掩码绝不能被当成真实授权码提交。
        self.code_field.installEventFilter(self)

        self._controls = {}
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(4)
        for service in ("claude", "codex"):
            current = mail_settings[service]
            title = QLabel(tr(
                lang,
                "{service} 邮件监控的状态组件（至少选一项）",
                "{service} 郵件監控的狀態元件（至少選一項）",
                "{service} components to monitor (select at least one)",
                service=_SERVICE_TITLES[service]))
            title.setObjectName("groupTitle")
            title.setWordWrap(True)
            title.setFont(_ui_font(bold=True))
            body_layout.addWidget(title)
            enabled = _Check(tr(lang, "启用邮件通知（异常/恢复）", "啟用郵件通知（異常/恢復）",
                                  "Enable mail notification (outage/recovery)"), p)
            enabled.setChecked(bool(current["enabled"]))
            early = _Check(tr(lang, "7天额度提前刷新提醒", "7天額度提前刷新提醒",
                                "7-day quota early refresh alert"), p)
            early.setChecked(bool(current.get("early_refresh")))
            body_layout.addWidget(enabled)
            body_layout.addWidget(early)
            boxes = {}
            for key, name in status_names[service]:
                box = _Check(name, p)
                box.setChecked(key in current["components"])
                body_layout.addWidget(box)
                boxes[key] = box
            self._controls[service] = {"enabled": enabled, "early_refresh": early, "components": boxes}
            if service == "claude":
                gap = QFrame()
                gap.setFixedHeight(8)
                body_layout.addWidget(gap)
        # 德/俄/泰语折行后内容很高：超过屏幕可用高度时（留出输入框和按钮的位置）改为滚动。
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        max_h = max(240, (screen.availableGeometry().height() if screen else 800) - 335)
        scroll = QScrollArea()
        scroll.setWidget(body)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; } "
                             "QScrollArea > QWidget > QWidget { background: transparent; }")
        root.addWidget(scroll)

        self.test_status = QLabel("")
        self.test_status.setObjectName("hint")
        self.test_status.setWordWrap(True)
        self.test_status.hide()
        root.addWidget(self.test_status)

        sep = QFrame()
        sep.setObjectName("sep")
        sep.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(sep)
        # 测试按钮单独一行：俄/德语文案很长，跟取消/保存挤在一行会被截断。
        test_row = QHBoxLayout()
        self.test_button = QPushButton(tr(lang, "发送测试邮件", "傳送測試郵件", "Send Test Email"))
        self.test_button.setObjectName("secondaryButton")
        self.test_button.clicked.connect(self._on_test)
        test_row.addWidget(self.test_button)
        test_row.addStretch()
        root.addLayout(test_row)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        cancel = QPushButton(tr(lang, "取消", "取消", "Cancel"))
        cancel.setObjectName("secondaryButton")
        cancel.clicked.connect(self.reject)
        save = QPushButton(tr(lang, "保存", "儲存", "Save"))
        save.setObjectName("primaryButton")
        save.setDefault(True)
        save.clicked.connect(self._on_save)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        root.addLayout(buttons)

        self._test_finished.connect(self._show_test_result)
        self.setStyleSheet(f"""
            QDialog {{ background: {p['surface']}; }}
            QLabel, QCheckBox {{ color: {p['fg']}; background: transparent;
                font-family: 'Microsoft YaHei UI'; font-size: 9pt; }}
            QLabel#hint {{ color: {p['secondary']}; font-size: 8pt; }}
            QLabel#groupTitle {{ font-weight: 600; padding-top: 4px; }}
            QLineEdit {{ color: {p['fg']}; background: {p['control']};
                border: 1px solid {p['border']}; border-radius: 6px; padding: 5px 8px;
                font-family: 'Microsoft YaHei UI'; font-size: 9pt; }}
            QLineEdit:focus {{ border-color: {p['accent']}; }}
            QFrame#sep {{ color: {p['border']}; background: {p['border']}; border: 0; max-height: 1px; }}
            QPushButton {{ min-width: 72px; min-height: 30px; padding: 0 14px; border-radius: 6px;
                font-family: 'Microsoft YaHei UI'; font-size: 9pt; font-weight: 500; }}
            QPushButton#secondaryButton {{ color: {p['fg']}; background: {p['control']};
                border: 1px solid {p['border']}; }}
            QPushButton#secondaryButton:hover {{ background: {p['hover']}; }}
            QPushButton#secondaryButton:disabled {{ color: {p['secondary']}; }}
            QPushButton#primaryButton {{ color: white; background: {p['accent']};
                border: 1px solid {p['accent']}; }}
            QPushButton#primaryButton:hover {{ background: {p['accent_hover']};
                border-color: {p['accent_hover']}; }}
        """)
        self.ensurePolished()
        intro.setFixedHeight(intro.heightForWidth(_CONTENT_WIDTH) + 4)
        self._fit_status_controls(body, _CONTENT_WIDTH)
        body_height = body.sizeHint().height()
        if body_height > max_h:
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            self._fit_status_controls(body, _CONTENT_WIDTH - scroll.verticalScrollBar().sizeHint().width())
            body_height = body.sizeHint().height()
        scroll.setFixedHeight(min(body_height, max_h))

    @staticmethod
    def _fit_status_controls(body: QWidget, width: int):
        body.setFixedWidth(width)
        for label in body.findChildren(QLabel):
            label.ensurePolished()
            label.setFixedHeight(label.heightForWidth(width))
        for box in body.findChildren(_Check):
            box.ensurePolished()
            box.fit_text(width)
        body.layout().invalidate()

    # ── 输入处理 ──────────────────────────────────────────────────────────────

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent
        if (obj is self.code_field and event.type() == QEvent.Type.FocusIn
                and self._saved_marker and self.code_field.text() == self._saved_marker):
            self.code_field.clear()
        return super().eventFilter(obj, event)

    def _typed_code(self) -> str:
        code = self.code_field.text().strip()
        return "" if code == self._saved_marker else code

    def _collect_settings(self) -> dict:
        settings = {}
        for service, c in self._controls.items():
            # 按定义顺序保存组件 key（_status_names 的顺序即渠道定义顺序）。
            settings[service] = {
                "enabled": c["enabled"].isChecked(),
                "early_refresh": c["early_refresh"].isChecked(),
                "components": [k for k, _n in self._status_names[service] if c["components"][k].isChecked()],
            }
        return settings

    def _on_save(self):
        from_addr = self.from_field.text().strip()
        self.result_value = (from_addr, self._typed_code(),
                             self.to_field.text().strip() or from_addr, self._collect_settings())
        self.accept()

    # ── 发送测试邮件 ───────────────────────────────────────────────────────────

    def _alert(self, title, message):
        show_alert(title, message, tr(self._lang, "好", "好", "OK"), parent=self)

    def _on_test(self):
        lang = self._lang
        if self._testing:
            return
        from_addr = self.from_field.text().strip()
        to_addr = self.to_field.text().strip() or from_addr
        typed = self._typed_code()
        fail = tr(lang, "测试失败", "測試失敗", "Test failed")
        if not from_addr or "@" not in from_addr:
            self._alert(fail, tr(lang, "邮箱地址无效。", "郵箱地址無效。", "Invalid email address."))
            return
        provider = usage.detect_mail_provider(from_addr)
        if provider is None:
            self._alert(
                tr(lang, "暂不支持该邮箱", "暫不支援該郵箱", "Unsupported email provider"),
                tr(lang, "目前只支持 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                   "目前只支援 Gmail / QQ / 163 / 126 / Outlook / iCloud。",
                   "Currently only Gmail / QQ / 163 / 126 / Outlook / iCloud are supported."))
            return
        if not typed and not self._saved_marker:
            self._alert(tr(lang, "缺少授权码", "缺少授權碼", "Auth code required"),
                        tr(lang, "请先填写授权码再测试。", "請先填寫授權碼再測試。",
                           "Enter an auth code before testing."))
            return
        self._testing = True
        self.test_button.setEnabled(False)
        self.test_status.setText(tr(lang, "正在发送…", "正在傳送…", "Sending…"))
        self.test_status.show()

        def _worker():
            try:
                # 用户点了测试，属于前台动作，可以读凭据管理器里已保存的授权码。
                code = typed or (usage.mail_get_auth_code(from_addr) or "")
                if not code:
                    raise RuntimeError(tr(lang, "没有读到已保存的授权码，请重新填写。",
                                          "沒有讀到已儲存的授權碼，請重新填寫。",
                                          "No saved auth code could be read; please enter it again."))
                usage.send_test_mail(provider, from_addr, code, to_addr, lang=lang)
                outcome = (True, to_addr)
            except Exception as e:
                outcome = (False, str(e))
            if not self._closed:   # 对话框已关闭就不再回调，避免向已销毁的对象发信号
                try:
                    self._test_finished.emit(outcome)
                except RuntimeError:
                    pass
        threading.Thread(target=_worker, daemon=True).start()

    def done(self, result):
        self._closed = True
        super().done(result)

    def _show_test_result(self, outcome):
        lang = self._lang
        ok, detail = outcome
        self._testing = False
        self.test_button.setEnabled(True)
        self.test_status.hide()
        if ok:
            show_alert(
                tr(lang, "测试成功", "測試成功", "Test succeeded"),
                tr(lang, "已发送到 {to_addr}，请检查收件箱（含垃圾邮件夹）。",
                   "已寄送到 {to_addr}，請檢查收件匣（含垃圾郵件夾）。",
                   "Sent to {to_addr} — check your inbox (and spam folder).", to_addr=detail),
                tr(lang, "好", "好", "OK"), parent=self, status="success")
        else:
            self._alert(tr(lang, "测试失败", "測試失敗", "Test failed"),
                        tr(lang, "发送出错：{e}", "傳送出錯：{e}", "Send failed: {e}", e=detail))


def show_mail_settings(lang, current_from, current_to, auth_code_saved, mail_settings,
                       status_names, parent=None):
    dialog = MailSettingsDialog(lang, current_from, current_to, auth_code_saved,
                                mail_settings, status_names, parent)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        return dialog.result_value
    return None
