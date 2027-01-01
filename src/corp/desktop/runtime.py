"""Background work, saved settings and small widget helpers."""
from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QStandardPaths, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QLayout, QPushButton, QVBoxLayout, QWidget

from ..client import CorpError

log = logging.getLogger("corp.desktop")


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Job(QRunnable):
    def __init__(self, func):
        super().__init__()
        self.func, self.signals = func, _Signals()
        self.setAutoDelete(False)

    def run(self):
        try:
            result = self.func()
        except Exception as e:
            if not isinstance(e, CorpError):
                log.exception("Background work failed")
            self._send(self.signals.failed, e)
        else:
            self._send(self.signals.done, result)

    @staticmethod
    def _send(signal, value):
        try:
            signal.emit(value)
        except RuntimeError:  # the application closed in the meantime
            pass


_jobs: set[_Job] = set()


def background(owner: QObject, func, done=None, failed=None) -> None:
    """Run func off the interface thread, then done(result) or failed(error) on it."""
    job = _Job(func)
    _jobs.add(job)
    alive = [True]
    owner.destroyed.connect(lambda *_: alive.__setitem__(0, False))

    def finish(callback, value):
        _jobs.discard(job)
        if callback and alive[0]:
            callback(value)
    # A receiver living on the interface thread makes these queued connections.
    relay = _Relay(QApplication.instance())
    relay.handle = finish
    relay.callbacks = (done, failed)
    job.signals.done.connect(relay.on_done, Qt.ConnectionType.QueuedConnection)
    job.signals.failed.connect(relay.on_failed, Qt.ConnectionType.QueuedConnection)
    QThreadPool.globalInstance().start(job)


class _Relay(QObject):
    def on_done(self, value):
        self.handle(self.callbacks[0], value)
        self.deleteLater()

    def on_failed(self, value):
        self.handle(self.callbacks[1], value)
        self.deleteLater()


class Store:
    """Per-user settings: last server, trusted certificates and this computer's identity."""

    def __init__(self, path: Path | None = None):
        folder = os.environ.get("CORP_CLIENT_DIR") or QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppConfigLocation)
        self.path = path or Path(folder) / "client.json"
        try:
            self.data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            self.data = {}
        if "device_key" not in self.data:
            self.set(device_key=secrets.token_hex(32))

    def get(self, name, default=None):
        return self.data.get(name, default)

    def set(self, **values):
        self.data.update(values)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, indent=1), "utf-8")
        temporary.replace(self.path)


def icon(badge: bool = False) -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#123b5d"))
    p.drawRoundedRect(0, 0, 64, 64, 14, 14)
    p.setPen(QPen(QColor("white"), 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawArc(16, 16, 32, 32, 40 * 16, 280 * 16)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#f2a600"))
    if badge:
        p.drawEllipse(38, 0, 26, 26)
    else:
        p.drawEllipse(27, 27, 10, 10)
    p.end()
    return QIcon(pixmap)


def when(value: str | None, short: bool = False) -> str:
    if not value:
        return ""
    moment = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    today = datetime.now().astimezone().date()
    if moment.date() == today:
        return f"{moment:%H:%M}"
    return f"{moment.day} {moment:%b}" if short else f"{moment.day} {moment:%b %Y, %H:%M}"


def words(value: str) -> str:
    return value.replace("_", " ").capitalize()


def label(text: str = "", kind: str = "", wrap: bool = True) -> QLabel:
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)  # content from other people is never interpreted
    w.setWordWrap(wrap)
    if kind:
        w.setObjectName(kind)
    return w


def button(text: str, action, primary: bool = False) -> QPushButton:
    w = QPushButton(text)
    w.clicked.connect(lambda *_: action())
    if primary:
        w.setObjectName("primary")
    return w


def clear(layout: QLayout) -> None:
    while item := layout.takeAt(0):
        if w := item.widget():
            w.hide()
            w.deleteLater()
        elif child := item.layout():
            clear(child)


def panel(*children: QWidget) -> QFrame:
    frame = QFrame()
    frame.setObjectName("panel")
    box = QVBoxLayout(frame)
    for child in children:
        box.addWidget(child)
    return frame


def stylesheet(dark: bool) -> str:
    c = dict(page="#0d1319", surface="#161e26", ink="#e8edf1", muted="#9aa8b4", line="#2a3641", hover="#1e2933",
             nav="#0a2235", accent="#5aa9e6", on="#08131c", warn="#f0b542", bad="#f08080") if dark else \
        dict(page="#f4f6f8", surface="#ffffff", ink="#17212b", muted="#5d6a76", line="#dde3e8", hover="#e6eef5",
             nav="#123b5d", accent="#17619c", on="#ffffff", warn="#8a5a00", bad="#b92c2d")
    return """
    * { font-family: "Segoe UI", sans-serif; font-size: 10pt; color: %(ink)s; }
    QMainWindow, QDialog, QScrollArea, #page { background: %(page)s; }
    QScrollArea { border: 0; }
    #nav { background: %(nav)s; border: 0; outline: 0; padding: 8px; }
    #nav::item { color: #d5e2ec; padding: 9px 10px; border-radius: 6px; }
    #nav::item:hover { background: rgba(255,255,255,20); }
    #nav::item:selected { background: rgba(255,255,255,42); color: white; }
    #side { background: %(nav)s; }
    #side QLabel { color: #d5e2ec; }
    #brand { color: white; font-size: 15pt; font-weight: 700; }
    #title { font-size: 15pt; font-weight: 600; }
    #strong { font-weight: 600; }
    #muted { color: %(muted)s; }
    #error { color: %(bad)s; }
    #offline { background: %(warn)s; color: #17120a; padding: 6px 12px; }
    #panel { background: %(surface)s; border: 1px solid %(line)s; border-radius: 8px; }
    QListWidget, QTextBrowser, QPlainTextEdit, QLineEdit, QComboBox, QDateTimeEdit {
        background: %(surface)s; border: 1px solid %(line)s; border-radius: 6px; padding: 5px;
        selection-background-color: %(accent)s; selection-color: %(on)s; }
    QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus { border-color: %(accent)s; }
    QComboBox QAbstractItemView { background: %(surface)s; }
    QListWidget { outline: 0; }
    QListWidget::item { padding: 8px; border-radius: 4px; }
    QListWidget::item:selected { background: %(hover)s; color: %(ink)s; }
    QPushButton { background: %(surface)s; border: 1px solid %(line)s; border-radius: 6px; padding: 6px 12px; }
    QPushButton:hover { background: %(hover)s; }
    QPushButton:focus { border-color: %(accent)s; }
    QPushButton:disabled { color: %(muted)s; }
    #primary { background: %(accent)s; border-color: %(accent)s; color: %(on)s; }
    """ % c
