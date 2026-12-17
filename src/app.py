"""Windows desktop UI for one local Codex conversation."""
from __future__ import annotations

import math
import logging
from logging.handlers import RotatingFileHandler
import os
from datetime import datetime
from pathlib import Path
import sys
import threading
import time

from PySide6.QtCore import Qt, QLockFile, QPointF, QRectF, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel,
                               QListView, QMessageBox, QProgressBar, QPushButton,
                               QVBoxLayout, QWidget)
from bridge import Attention, Cancelled, ConnectionLost, LoginUnavailable, VERSION, find_server
from monitor import LOG, Monitor, State

NAME = "Codex 自动续跑"
GREEN = "#087461"
COLORS = {"ready": "#597078", "load": "#597078", "waiting": "#ac6309",
          "error": "#bb432d", "watch": GREEN, "run": GREEN, "done": GREEN}
STYLE = """
QWidget {font-family: 'Microsoft YaHei UI'; font-size: 14px; color: #192e33;}
QWidget#window {background:#f5f8f8;}
QLabel {background: transparent; border: none;}
QLabel#title {font-size: 22px; font-weight: 700; letter-spacing: -0.4px;}
QLabel#hint {color: #62757c; font-size: 12px;}
QLabel#heading {font-weight: 600; font-size: 14px;}
QLabel#reset {color: #63777b; font-size: 12px;}
QFrame#usage {background: #ffffff; border: 1px solid #dde7e7; border-radius: 16px;}
QProgressBar {background:#e8efee; border:none; border-radius:4px; min-height:8px; max-height:8px;}
QProgressBar::chunk {background:#16947b; border-radius:4px;}
QProgressBar#low::chunk {background:#da9028;}
QComboBox {background: white; border:1px solid #cbdad9; border-radius:9px; padding:8px 14px 8px 12px;}
QComboBox:focus, QComboBox:hover {border-color: #087461;}
QComboBox:disabled {color:#4b6065; background: #edf3f2;}
QComboBox::drop-down {border:none; width:28px;}
QComboBox::down-arrow {image:none;}
QListView {background:white; outline:none; selection-background-color:#e0f2ed; selection-color:#075745; border:1px solid #dbe6e5; border-radius:7px; padding:4px;}
QListView::item {padding:9px 6px; border-radius:5px;}
QListView::item:hover {background:#e0f2ed;}
QPushButton {background:#087461; color:white; font-size:15px; font-weight:600; border:0; border-radius:11px; padding:6px 12px;}
QPushButton:hover {background:#056352;}
QPushButton:pressed {background:#024e44;}
QPushButton:disabled {background:#dce6e6; color:#7a8d90;}
QPushButton#refresh {background:transparent; border:none; font-size:13px; color:#087461; font-weight:500; padding:2px 0px 2px 8px;}
QPushButton#refresh:hover {color:#02473a;}
QPushButton#refresh:disabled {color:#95a7a9;}
QPushButton#stop {background:#ffffff; color:#b03e30; border:1px solid #dfc8c4;}
QPushButton#stop:hover {background:#fff5f3;}
"""


def logo(size):
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size / 64, size / 64)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(GREEN))
    p.drawRoundedRect(QRectF(0, 0, 64, 64), 17, 17)
    p.setPen(QPen(QColor("#b6f3d9"), 4.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawArc(QRectF(12, 12, 40, 40), 43 * 16, 279 * 16)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#b6f3d9"))
    p.drawPolygon(QPolygonF([QPointF(49, 12), QPointF(48, 23), QPointF(37, 22)]))
    p.setBrush(QColor("white"))
    p.drawPolygon(QPolygonF([QPointF(27, 22), QPointF(43, 32), QPointF(27, 42)]))
    p.end()
    return pm


def label(text="", name="hint"):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(name)
    return widget


def line(*widgets):
    h = QHBoxLayout()
    h.setSpacing(8)
    for w in widgets:
        if w is None:
            h.addStretch()
        else:
            h.addWidget(w)
    return h


def repolish(widget, name):
    widget.setObjectName(name)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def when(ts):
    if not ts:
        return "—"
    date = datetime.fromtimestamp(ts)
    return date.strftime("%H:%M" if date.date() == datetime.now().date() else "%m 月 %d 日 %H:%M")


class Picker(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#53696b"), 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.translate(self.width() - 20, self.height() / 2)
        p.drawPolyline(QPolygonF([QPointF(-4, -2), QPointF(0, 2), QPointF(4, -2)]))
        p.end()


class Meter:
    def __init__(self, box, title):
        self.left = label(title, "heading")
        self.right = label("—", "heading")
        self.reset = label("正在读取重置时间", "reset")
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        box.addLayout(line(self.left, None, self.right))
        box.addSpacing(9)
        box.addWidget(self.bar)
        box.addSpacing(5)
        box.addWidget(self.reset)

    def update(self, w):
        if not w:
            self.right.setText("—")
            self.reset.setText("该窗口暂无数据")
            self.bar.setValue(0)
            return
        left = min(100, max(0, 100 - w["usedPercent"]))
        self.bar.setValue(round(left))
        repolish(self.bar, "low" if left < 15 else "normal")
        self.right.setText(f"剩余 {left:g}%")
        self.reset.setText("下次重置  " + when(w.get("resetsAt")))


class Worker(QThread):
    update = Signal(str, object)

    def __init__(self, path, selected):
        super().__init__()
        self.path, self.selected = path, selected
        self.stop = threading.Event()

    def run(self):
        db = guard = None
        try:
            db = State(self.path)
            guard = Monitor(find_server(), db, self.stop, self.update.emit)
            if self.selected:
                guard.run(self.selected)
            else:
                guard.load()
        except Cancelled:
            LOG.info("stopped")
        except Exception as e:
            LOG.warning("stopped %s", type(e).__name__)
            if isinstance(e, Attention):
                note = str(e)
            elif isinstance(e, LoginUnavailable):
                note = "无法确认 ChatGPT 登录状态，请登录 Codex 后刷新。"
            elif isinstance(e, (OSError, ConnectionLost)):
                note = "无法连接 Codex，请检查登录和网络后刷新。"
            else:
                note = f"读取失败（{type(e).__name__}）。请检查本地会话和桌面版版本。"
            self.update.emit("status", ("error", "需要检查", note, 0))
        finally:
            if guard:
                guard.close()
            if db:
                db.close()


class Window(QWidget):
    def __init__(self, path, autoload=True):
        super().__init__()
        self.path = path
        self.worker = None
        self.running = False
        self.quitting = False
        self.deadline = 0
        self.rows = []
        self.setObjectName("window")
        self.setWindowTitle(f"{NAME}  v{VERSION}")
        self.setWindowIcon(QIcon(logo(128)))
        self.setFixedWidth(474)
        self.setStyleSheet(STYLE)
        box = QVBoxLayout(self)
        box.setContentsMargins(26, 25, 26, 23)
        box.setSpacing(0)
        icon = label()
        mark = logo(126)
        mark.setDevicePixelRatio(3)
        icon.setPixmap(mark)
        title = label(NAME, "title")
        box.addLayout(line(icon, title, None))
        box.addSpacing(22)
        self.refresh = QPushButton("刷新列表")
        self.refresh.setObjectName("refresh")
        self.refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh.clicked.connect(self.load)
        box.addLayout(line(label("监控会话", "heading"), None, self.refresh))
        box.addSpacing(8)
        self.picker = Picker()
        self.picker.setView(QListView())
        self.picker.setFixedHeight(44)
        self.picker.setFixedWidth(422)
        self.picker.setMaxVisibleItems(9)
        self.picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.picker.setPlaceholderText("正在读取本地会话…")
        self.picker.currentIndexChanged.connect(self.select)
        box.addWidget(self.picker)
        box.addSpacing(6)
        self.context = label("仅监控选中的一个本地会话")
        self.context.setFixedWidth(422)
        box.addWidget(self.context)
        box.addSpacing(18)
        card = QFrame()
        card.setObjectName("usage")
        meters = QVBoxLayout(card)
        meters.setContentsMargins(18, 16, 18, 16)
        meters.setSpacing(0)
        self.five = Meter(meters, "5 小时额度")
        meters.addSpacing(18)
        self.week = Meter(meters, "每周额度")
        box.addWidget(card)
        box.addSpacing(20)
        self.dot = label()
        self.dot.setFixedSize(9, 9)
        self.head = label("", "heading")
        self.clock = label("", "heading")
        box.addLayout(line(self.dot, self.head, None, self.clock))
        box.addSpacing(5)
        self.note = label()
        self.note.setWordWrap(True)
        self.note.setFixedWidth(422)
        self.note.setMinimumHeight(36)
        self.note.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        box.addWidget(self.note)
        box.addSpacing(12)
        self.action = QPushButton("开始监控")
        self.action.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action.setFixedHeight(46)
        self.action.clicked.connect(self.toggle)
        box.addWidget(self.action)
        box.addSpacing(12)
        tip = label("可最小化窗口。电脑休眠或关机时无法续跑。")
        tip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(tip)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(500)
        self.status("load", "正在连接", "正在读取 Codex 会话和额度。")
        self.controls()
        if autoload:
            self.load()

    def status(self, key, title, note, deadline=0):
        self.head.setText(title)
        self.note.setText(note)
        color = COLORS[key]
        self.head.setStyleSheet(f"color:{color};")
        self.clock.setStyleSheet(f"font-weight:600;color:{color};")
        self.dot.setStyleSheet(f"background:{color};border-radius:4px;")
        self.deadline = deadline
        self.tick()

    def tick(self):
        if self.deadline:
            sec = max(0, math.ceil(self.deadline - time.time()))
            h, rest = divmod(sec, 3600)
            m, s = divmod(rest, 60)
            self.clock.setText(f"{h:02d}:{m:02d}:{s:02d}" if sec else "正在复查…")
        else:
            self.clock.clear()

    def controls(self):
        busy = self.worker is not None
        active = busy and bool(self.worker.selected)
        self.refresh.setEnabled(not busy)
        self.picker.setEnabled(not busy and bool(self.rows))
        self.action.setEnabled((active and not self.worker.stop.is_set()) or
                               (not busy and self.picker.currentIndex() >= 0))
        repolish(self.action, "stop" if active else "start")
        self.action.setText(("正在停止…" if self.worker.stop.is_set() else
                             "停止续跑" if self.running else "停止监控") if active else "开始监控")

    def select(self, idx):
        if idx < 0 or idx >= len(self.rows):
            return
        r = self.rows[idx]
        path = r.get("cwd") or ""
        text = f"{Path(path).name or path}   ·   {when(r.get('updatedAt'))} 更新   ·   {r['id'][-8:]}"
        self.context.setText(self.context.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, 418))
        self.context.setToolTip(f"{path}\n{r['id']}")
        self.picker.setToolTip(self.picker.itemData(idx, Qt.ItemDataRole.ToolTipRole))
        if self.worker is None:
            self.status("ready", "准备就绪", "仅在选中的会话因用量限制中断后自动继续。")
        self.controls()

    def load(self):
        self.status("load", "正在连接", "正在读取 Codex 会话和额度。")
        self.begin(None)

    def begin(self, selection):
        self.worker = Worker(self.path, selection)
        self.worker.update.connect(self.receive)
        self.worker.finished.connect(self.finished)
        self.controls()
        self.worker.start()

    def receive(self, event, data):
        if event == "choices":
            selected = self.picker.currentData()
            self.rows, prev = data
            self.picker.clear()
            if not self.rows:
                self.picker.setPlaceholderText("暂无本地会话")
                self.context.setText("在桌面版发起任务后刷新列表")
                return
            for i, row in enumerate(self.rows):
                title = " ".join((row["name"] or "未命名会话").split())
                if not row["name"]:
                    title += " · " + row["id"][-8:]
                txt = self.picker.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 363)
                self.picker.addItem(txt, row["id"])
                self.picker.setItemData(i, f"{title}\n{row['cwd']}\n{row['id']}", Qt.ItemDataRole.ToolTipRole)
            self.picker.setCurrentIndex(max(0, self.picker.findData(selected or prev)))
        if event == "quota":
            self.five.update(data.five)
            self.week.update(data.week)
        if event == "status":
            self.status(*data)
        if event == "running":
            self.running = data
            self.controls()

    def confirm(self):
        if not self.running:
            return True
        prompt = QMessageBox(self)
        prompt.setWindowTitle("确认停止")
        prompt.setText("此窗口正在运行续跑任务。确定要中断它吗？")
        stop = prompt.addButton("停止续跑", QMessageBox.ButtonRole.DestructiveRole)
        keep = prompt.addButton("保持运行", QMessageBox.ButtonRole.RejectRole)
        prompt.setDefaultButton(keep)
        prompt.exec()
        return prompt.clickedButton() is stop

    def toggle(self):
        if self.worker:
            if self.confirm():
                self.worker.stop.set()
                self.controls()
        elif self.picker.currentIndex() >= 0:
            self.status("load", "正在连接", "正在核对选中的会话和工作区。")
            self.begin(self.rows[self.picker.currentIndex()])

    def finished(self):
        if self.worker.stop.is_set():
            self.status("ready", "监控已停止", "已提交给桌面版的指令不会被撤回。")
        self.worker.deleteLater()
        self.worker = None
        self.running = False
        self.controls()
        if self.quitting:
            self.close()

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            if not self.quitting and self.confirm():
                self.quitting = True
                self.worker.stop.set()
                self.controls()
                self.hide()
            return
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(NAME)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    if "--check" in sys.argv:
        # No monitoring and no writes to sessions. Exercise the packaged Qt worker.
        check = Window(":memory:")
        def checked():
            ok = bool(check.rows and check.action.isEnabled()
                      and check.head.text() == "准备就绪" and check.five.right.text() != "—")
            app.exit(0 if ok else 1)
        check.worker.finished.connect(lambda: QTimer.singleShot(100, checked))
        return app.exec()
    folder = Path(os.environ["LOCALAPPDATA"]) / "CodexAutoResume"
    folder.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(folder / "instance.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        QMessageBox.information(None, NAME, "续跑助手已经打开，请查看任务栏。")
        return 0
    try:
        handler = RotatingFileHandler(folder / "monitor.log", maxBytes=128 * 1024,
                                      backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        LOG.addHandler(handler)
        LOG.setLevel(logging.INFO)
        LOG.info("started v%s", VERSION)
    except OSError:
        pass  # A locked log file must not prevent monitoring.
    win = Window(folder / "state.sqlite")
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
