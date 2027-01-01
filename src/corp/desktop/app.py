"""Main window, tray icon and desktop notifications."""
from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QListWidget, QMainWindow, QMenu, QMessageBox, QStackedWidget,
                               QSystemTrayIcon, QVBoxLayout, QWidget)

from ..client import CorpClient
from .dialogs import LoginDialog
from .pages import AnnouncementsPage, MessagesPage, NotificationsPage, PeoplePage, RequestsPage, SettingsPage
from .runtime import Store, background, icon, label, logo, stylesheet


class Bridge(QObject):
    """Carries events from the connection thread to the interface thread."""
    received = Signal(str, object)


class MainWindow(QMainWindow):
    signed_out = Signal(str)

    def __init__(self, client: CorpClient, permissions: list[str]):
        super().__init__()
        self.client, self.permissions = client, permissions
        self.users, self.departments, self.groups = [], [], []
        self.ending = False
        self.last_notice: dict | None = None
        self.critical_box: QMessageBox | None = None
        self.setWindowTitle(f"CORP – {client.user['full_name']}")
        self.setWindowIcon(icon())
        self.resize(1060, 680)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.stack = QStackedWidget()
        self.pages = [MessagesPage(self), RequestsPage(self), AnnouncementsPage(self), PeoplePage(self),
                      NotificationsPage(self), SettingsPage(self)]
        for page in self.pages:
            self.stack.addWidget(page)
            self.nav.addItem(page.title)
        self.nav.currentRowChanged.connect(self.changed_page)
        side = QWidget()
        side.setObjectName("side")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(190)
        column = QVBoxLayout(side)
        column.setContentsMargins(0, 14, 0, 12)
        brand, person = logo(96, "white"), label(client.user["full_name"])
        for w in (brand, person):
            w.setContentsMargins(16, 0, 8, 0)
        column.addWidget(brand)
        column.addWidget(person)
        column.addWidget(self.nav, 1)

        self.offline = label("Not connected. Trying to reach the server; messages will arrive once it is back.", "offline")
        self.offline.hide()
        right = QWidget()
        rows = QVBoxLayout(right)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        rows.addWidget(self.offline)
        rows.addWidget(self.stack, 1)
        body = QWidget()
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addWidget(side)
        row.addWidget(right, 1)
        self.setCentralWidget(body)
        self.statusBar()

        self.tray = QSystemTrayIcon(icon(), self)
        self.tray.setToolTip("CORP")
        menu = QMenu(self)
        menu.addAction("Open CORP", self.raise_window)
        menu.addAction("Sign out", self.sign_out)
        menu.addAction("Quit", self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: reason != QSystemTrayIcon.ActivationReason.Context and
                                    self.raise_window())
        self.tray.messageClicked.connect(lambda: self.last_notice and self.follow(self.last_notice))
        self.tray.show()

        self.bridge = Bridge()
        self.bridge.received.connect(self.handle)
        client.on("*", lambda e: self.bridge.received.emit(e["event"], e["data"]))
        client.connect(wait=None)
        self.directory_timer = QTimer(self, singleShot=True, interval=300)
        self.directory_timer.timeout.connect(self.load_directory)
        self.load_directory()
        for page in self.pages[:3]:
            page.refresh()
        self.pages[4].refresh()
        self.nav.setCurrentRow(0)

    # Shared services for the pages
    def can(self, permission: str) -> bool:
        return permission in self.permissions

    def say(self, text: str):
        self.statusBar().showMessage(text, 8000)

    def problem(self, error):
        if self.ending:
            return
        if getattr(error, "code", "") == "blocked_by_moderation":
            QMessageBox.warning(self, "Not sent", str(error))
        elif getattr(error, "code", "") == "unauthorised":
            self.end("Your session has ended. Sign in again.")
        else:
            self.say(str(error))

    def count(self, row: int, n: int):
        title = self.pages[row].title
        self.nav.item(row).setText(f"{title}  ({n})" if n else title)
        unread = any("(" in self.nav.item(i).text() for i in range(self.nav.count()))
        self.tray.setIcon(icon(badge=unread))

    def go(self, row: int):
        self.nav.setCurrentRow(row)

    def changed_page(self, row: int):
        self.stack.setCurrentIndex(row)
        self.pages[row].refresh()
        if row == 0:
            self.pages[0].mark_read()

    def load_directory(self):
        def done(result):
            self.users, self.departments, self.groups = result
            self.pages[3].draw()
        background(self, lambda: (self.client.users(), self.client.departments(), self.client.groups()), done, self.problem)

    def raise_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def follow(self, notice: dict):
        """Open whatever a notification is about."""
        self.raise_window()
        kind, ref = notice["ref_type"], notice["ref_id"]
        if kind == "conversation":
            self.go(0)
            self.pages[0].show_conversation(ref)
        elif kind == "request":
            self.go(1)
            self.pages[1].open(ref)
        elif kind == "announcement":
            self.go(2)

    # Live events
    def handle(self, name: str, data: dict):
        if self.ending:
            return
        if name == "connection":
            self.offline.setVisible(not data["online"])
            if data["online"]:
                self.load_directory()
                for page in self.pages[:3]:
                    page.refresh()
                if self.pages[0].current:
                    self.pages[0].load()
                self.pages[4].refresh()
            return
        if name == "signed_out":
            return self.end(data["message"])
        if name == "presence":
            for u in self.users:
                if u["id"] == data["user_id"]:
                    u.update({k: data[k] for k in ("online", "availability", "status_text")})
            return self.pages[3].draw()
        if name == "directory":
            self.directory_timer.start()
        if name == "notification":
            self.alert(data)
        for page in self.pages:
            page.event_received(name, data)

    def alert(self, n: dict):
        user = self.client.user
        critical = n["priority"] == "critical"
        reading = n["ref_type"] == "conversation" and self.isActiveWindow() and self.stack.currentIndex() == 0 and \
            self.pages[0].current and self.pages[0].current["id"] == n["ref_id"]
        if not critical and (user["availability"] == "dnd" or not user["preferences"]["desktop"] or reading):
            return
        self.last_notice = n
        if user["preferences"]["sound"] or critical:
            QApplication.beep()
        if critical:
            self.show_critical(n)
        else:
            level = QSystemTrayIcon.MessageIcon.Warning if n["priority"] == "urgent" else \
                QSystemTrayIcon.MessageIcon.Information
            self.tray.showMessage(n["title"], n["body"][:200], level, 8000)
        if not self.isActiveWindow():
            QApplication.alert(self)

    def show_critical(self, n: dict):
        """Stays on top until dismissed."""
        box = QMessageBox(QMessageBox.Icon.Critical, "Critical", n["title"], QMessageBox.StandardButton.Ok)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText(n["body"])
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        box.setModal(False)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.accepted.connect(lambda: self.follow(n))
        box.show()
        box.raise_()
        self.critical_box = box

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.ActivationChange and self.isActiveWindow() and hasattr(self, "pages"):
            self.pages[0].mark_read()

    # Leaving
    def closeEvent(self, event):
        if not self.ending and self.tray.isVisible() and QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()  # keep receiving messages in the background
            self.hide()
            self.tray.showMessage("CORP is still running", "Use the tray icon to open it again or quit.")
        else:
            if not self.ending:
                self.quit()
            event.accept()

    def sign_out(self):
        self.end("", logout=True)

    def end(self, message: str, logout: bool = False):
        if self.ending:
            return
        self.ending = True
        self.tray.hide()
        try:
            if logout:
                self.client.logout()
        except Exception:
            logging.getLogger("corp.desktop").info("Sign-out did not reach the server")
        self.client.close()
        self.close()
        self.signed_out.emit(message)

    def quit(self):
        self.ending = True
        self.tray.hide()
        self.client.close()
        QApplication.quit()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("CORP")
    app.setOrganizationName("Falcon Informatics")
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(icon())

    def theme():
        app.setStyleSheet(stylesheet(app.styleHints().colorScheme() == Qt.ColorScheme.Dark))
    app.styleHints().colorSchemeChanged.connect(lambda *_: theme())
    theme()
    store = Store()
    state = {}

    def start(message=""):
        login = LoginDialog(store, message)
        if not login.exec():
            return app.quit()

        def ready(me):
            window = state["window"] = MainWindow(login.client, me["permissions"])
            window.signed_out.connect(lambda text: QTimer.singleShot(0, lambda: start(text)))
            window.show()
        background(app, login.client.me, ready, lambda e: start(str(e)))

    QTimer.singleShot(0, start)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
