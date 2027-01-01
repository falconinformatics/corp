"""Background work, saved settings and small widget helpers."""
from __future__ import annotations

import itertools
import json
import logging
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, Qt, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QLabel, QLayout, QPushButton, QVBoxLayout, QWidget

from ..client import CorpError

log = logging.getLogger("corp.desktop")
ASSETS = Path(__file__).parent.parent / "web" / "admin"


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="corp-desktop")
_numbers = itertools.count()
_jobs: dict[int, _Job] = {}  # added and removed on the interface thread only
_inbox: _Inbox | None = None


class _Job:
    def __init__(self, func, done, failed):
        self.func, self.done, self.failed = func, done, failed
        self.alive, self.error, self.value = [True], False, None


class _Inbox(QObject):
    """Lives on the interface thread; workers announce finished jobs to it by number."""
    finished = Signal(int)

    def __init__(self):
        super().__init__()
        self.finished.connect(self.deliver, Qt.ConnectionType.QueuedConnection)

    @Slot(int)
    def deliver(self, number):
        job = _jobs.pop(number, None)  # a result must never be acted on twice
        callback = job and (job.failed if job.error else job.done)
        if callback and job.alive[0]:
            callback(job.value)


def _run(number: int, inbox: _Inbox) -> None:
    # func often refers to a window. Only the job may keep it, because a window whose last reference
    # is dropped here would be destroyed on the wrong thread.
    job = _jobs[number]
    try:
        job.value = job.func()
    except Exception as e:
        if not isinstance(e, CorpError):
            log.exception("Background work failed")
        job.error, job.value = True, e
    del job
    try:
        inbox.finished.emit(number)
    except RuntimeError:  # the application closed in the meantime
        pass


def background(owner: QObject, func, done=None, failed=None) -> None:
    """Run func off the interface thread, then done(result) or failed(error) on it."""
    global _inbox
    if _inbox is None:
        _inbox = _Inbox()
    number, job = next(_numbers), _Job(func, done, failed)
    _jobs[number] = job
    alive = job.alive  # the connection outlives the job, so it must not keep the job or its window
    owner.destroyed.connect(lambda *_: alive.__setitem__(0, False))
    _pool.submit(_run, number, _inbox)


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
    pixmap = QPixmap(str(ASSETS / "icon.png"))
    if badge:
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#f2a600"))
        p.drawEllipse(76, 0, 52, 52)
        p.end()
    return QIcon(pixmap)


def logo(width: int, colour: str) -> QLabel:
    """The wordmark in one colour; the file's transparency carries its shape."""
    w = QLabel()
    ratio = w.devicePixelRatioF()
    pixmap = QPixmap(str(ASSETS / "logo.png")).scaledToWidth(
        round(width * ratio), Qt.TransformationMode.SmoothTransformation)
    p = QPainter(pixmap)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    p.fillRect(pixmap.rect(), QColor(colour))
    p.end()
    pixmap.setDevicePixelRatio(ratio)
    w.setPixmap(pixmap)
    w.setAccessibleName("CORP")
    return w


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
             nav="#0b0b3b", accent="#5aa9e6", on="#08131c", warn="#f0b542", bad="#f08080") if dark else \
        dict(page="#f4f6f8", surface="#ffffff", ink="#17212b", muted="#5d6a76", line="#dde3e8", hover="#e6eef5",
             nav="#000080", accent="#1a1a9c", on="#ffffff", warn="#8a5a00", bad="#b92c2d")
    return """
    * { font-family: "Segoe UI", sans-serif; font-size: 10pt; color: %(ink)s; }
    QMainWindow, QDialog, QScrollArea, #page { background: %(page)s; }
    QScrollArea { border: 0; }
    #nav { background: %(nav)s; border: 0; outline: 0; padding: 8px; }
    #nav::item { color: #dcdcf2; padding: 9px 10px; border-radius: 6px; }
    #nav::item:hover { background: rgba(255,255,255,20); }
    #nav::item:selected { background: rgba(255,255,255,42); color: white; }
    #side { background: %(nav)s; }
    #side QLabel { color: #dcdcf2; }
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
