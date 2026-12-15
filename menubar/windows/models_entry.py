"""托盘菜单里的「模型价格对比」入口（对应 macOS 版的模型价格入口）。

页面 https://models.waitsugar.com 由服务器每天更新 models.json。这里只做三件事：
后台抓 models.json（限频）、判断有没有"没看过的新模型"、画蓝色「新」徽章。

约束 5 / 36：抓取失败或数据超过 72 小时都视为不可用，不能拿旧数据挂徽章；
红/橙/绿是服务状态的专用色，徽章只用蓝色。
"""
import re
import threading
import time

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPixmap

from lang_win import tr
from usage import MODELS_PAGE_URL, fetch_models_feed, models_to_announce

NEW_BADGE_COLOR = "#0A7AFF"
_REFETCH_OK_SEC = 3600    # 成功后一小时再抓
_REFETCH_FAIL_SEC = 600   # 失败 10 分钟后重试：不等满一小时，也不高频重试


class ModelsFeed:
    """后台抓取状态机。线程只写 _pending，由主线程调用 take_result() 接收。"""

    def __init__(self):
        self.feed = None          # None=还没抓到；"unknown"=抓取失败；dict=成功
        self._pending = None
        self._lock = threading.Lock()
        self._fetching = False
        self._next_fetch = 0.0

    def kick(self) -> None:
        if self._fetching or time.time() < self._next_fetch:
            return
        self._fetching = True
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self) -> None:
        feed = None
        try:
            feed = fetch_models_feed()
        except Exception:
            feed = None
        # 无论如何都要交回结果（失败="unknown"），否则 _fetching 永远卡住不再重试。
        with self._lock:
            self._pending = feed if feed is not None else "unknown"

    def take_result(self) -> bool:
        """主线程调用：有新结果就采纳并返回 True。"""
        with self._lock:
            result, self._pending = self._pending, None
        if result is None:
            return False
        self._fetching = False
        self.feed = result
        self._next_fetch = time.time() + (_REFETCH_FAIL_SEC if result == "unknown" else _REFETCH_OK_SEC)
        return True

    def announce(self, seen_ids) -> list:
        """当前该提示用户的新模型（抓取失败/过期/用户已看过 → 空列表）。"""
        if not isinstance(self.feed, dict):
            return []
        return models_to_announce(self.feed, seen_ids)


def new_models_summary(new: list, lang: str) -> str:
    """「Opus 5.5 等 3 个」；只有一个时就是它的名字。"""
    first = new[0]
    name = first.get("name") or first["id"]
    if first.get("vendor") == "anthropic":
        name = re.sub(r"^claude[ -]", "", name, flags=re.I)
    more = len(new) - 1
    if not more:
        return name
    # 与 macOS 同文（含开头空格），共用译文表里的同一条译文。
    return name + tr(lang, " 等 {total} 个", " 等 {total} 個", " +{more}", total=len(new), more=more)


def badge_pixmap(label: str, device_pixel_ratio: float = 1.0) -> QPixmap:
    """蓝色圆角「新」徽章，画成图片而不是给文字上色（菜单项高亮时带色文字会看不见）。"""
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(11)
    font.setBold(True)
    metrics = QFontMetricsF(font)
    text_w = metrics.horizontalAdvance(label)
    w, h = max(text_w + 12.0, 22.0), 16.0
    ratio = max(1.0, float(device_pixel_ratio))
    pix = QPixmap(int(w * ratio) + 1, int(h * ratio) + 1)
    pix.setDevicePixelRatio(ratio)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(NEW_BADGE_COLOR))
    painter.drawRoundedRect(QRectF(0, 0, w, h), h / 2, h / 2)
    painter.setPen(QColor("white"))
    painter.setFont(font)
    painter.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, label)
    painter.end()
    return pix


def page_url(lang: str) -> str:
    return MODELS_PAGE_URL + "?lang=" + lang
