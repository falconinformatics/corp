"""Sign-in and the forms used across the client."""
from __future__ import annotations

import platform

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFormLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QVBoxLayout, QWidget)

from ..client import CorpClient, CorpError, fetch_certificate
from ..constants import DEFAULT_PORT
from ..discovery import discover
from .runtime import Store, background, button, label, logo

PRIORITIES = [("Normal", "normal"), ("Urgent", "urgent"), ("Critical", "critical")]


class FormDialog(QDialog):
    """A form that stays open, showing the reason, until the server accepts it."""

    def __init__(self, parent: QWidget | None, title: str, submit, label_: str = "Save"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.submit, self.result_value = submit, None
        box = QVBoxLayout(self)
        box.setSpacing(12)
        self.form = QFormLayout()
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        self.error = label("", "error")
        self.error.hide()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.ok = buttons.addButton(label_, QDialogButtonBox.ButtonRole.AcceptRole)
        self.ok.setObjectName("primary")
        buttons.accepted.connect(self.send)
        buttons.rejected.connect(self.reject)
        box.addLayout(self.form)
        box.addWidget(self.error)
        box.addWidget(buttons)

    def line(self, name: str, value: str = "", password: bool = False) -> QLineEdit:
        w = QLineEdit(value)
        if password:
            w.setEchoMode(QLineEdit.EchoMode.Password)
        self.form.addRow(name, w)
        return w

    def text(self, name: str, value: str = "") -> QPlainTextEdit:
        w = QPlainTextEdit(value)
        w.setFixedHeight(90)
        w.setTabChangesFocus(True)
        self.form.addRow(name, w)
        return w

    def choice(self, name: str, options) -> QComboBox:
        w = QComboBox()
        for text, value in options:
            w.addItem(text, value)
        self.form.addRow(name, w)
        return w

    def checks(self, name: str, options) -> QListWidget:
        w = QListWidget()
        w.setMaximumHeight(150)
        for text, value in options:
            item = QListWidgetItem(text, w)
            item.setData(Qt.ItemDataRole.UserRole, value)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
        self.form.addRow(name, w)
        return w

    @staticmethod
    def checked(w: QListWidget) -> list:
        return [w.item(i).data(Qt.ItemDataRole.UserRole) for i in range(w.count())
                if w.item(i).checkState() == Qt.CheckState.Checked]

    def send(self):
        self.ok.setEnabled(False)
        self.error.hide()
        try:
            work = self.submit(self)  # reads the widgets here, returns what to run in the background
        except ValueError as e:
            return self.failed(e)
        background(self, work, self.succeeded, self.failed)

    def succeeded(self, value):
        self.result_value = value
        self.accept()

    def failed(self, error):
        self.ok.setEnabled(True)
        self.error.setText(str(error))
        self.error.show()


def request_dialog(parent, client: CorpClient, users, departments) -> dict | None:
    def submit(d: FormDialog):
        department, user = d.department.currentData(), d.assignee.currentData()
        if not d.title.text().strip():
            raise ValueError("Enter what you need")
        if department is None and user is None:
            raise ValueError("Choose a department or an employee")
        due = d.due.dateTime().toPython() if d.has_due.isChecked() else None
        values = dict(department=department, assignee=user, priority=d.priority.currentData(), due_at=due,
                      show_on_walls=d.walls.isChecked())
        title, description = d.title.text(), d.details.toPlainText()
        return lambda: client.create_request(title, description, **values)

    d = FormDialog(parent, "New request", submit, "Send request")
    d.title = d.line("What do you need?")
    d.details = d.text("Details")
    d.department = d.choice("Department", [("None", None)] + [(x["name"], x["id"]) for x in departments])
    d.assignee = d.choice("Employee (optional)", [("Anyone in the department", None)] + [
        (x["full_name"], x["id"]) for x in users])
    d.priority = d.choice("Priority", PRIORITIES)
    d.has_due = QCheckBox("Set a deadline")
    d.due = QDateTimeEdit(QDateTime.currentDateTime().addDays(1))
    d.due.setCalendarPopup(True)
    d.due.setEnabled(False)
    d.has_due.toggled.connect(d.due.setEnabled)
    d.form.addRow(d.has_due)
    d.form.addRow(d.due)
    d.walls = QCheckBox("Show on video walls")
    d.form.addRow(d.walls)
    return d.result_value if d.exec() else None


def announcement_dialog(parent, client: CorpClient, departments) -> dict | None:
    def submit(d: FormDialog):
        if not d.title.text().strip():
            raise ValueError("Enter a title")
        values = dict(departments=d.checked(d.departments), priority=d.priority.currentData(),
                      show_on_walls=d.walls.isChecked())
        title, body = d.title.text(), d.body.toPlainText()
        return lambda: client.announce(title, body, **values)

    d = FormDialog(parent, "New announcement", submit, "Publish")
    d.title = d.line("Title")
    d.body = d.text("Text")
    d.departments = d.checks("Departments (none selected: whole office)", [(x["name"], x["id"]) for x in departments])
    d.priority = d.choice("Priority", PRIORITIES)
    d.walls = QCheckBox("Show on video walls")
    d.walls.setChecked(True)
    d.form.addRow(d.walls)
    return d.result_value if d.exec() else None


def password_dialog(parent, client: CorpClient, required: bool = False) -> bool:
    def submit(d: FormDialog):
        if d.new.text() != d.again.text():
            raise ValueError("The new passwords do not match")
        if len(d.new.text()) < 8:
            raise ValueError("Use at least 8 characters")
        current, new = d.current.text(), d.new.text()
        return lambda: client.change_password(current, new) or True

    d = FormDialog(parent, "Choose a new password", submit, "Change password")
    if required:
        d.form.addRow(label("Your administrator set a temporary password. Choose your own to continue."))
    d.current = d.line("Current password", password=True)
    d.new = d.line("New password (at least 8 characters)", password=True)
    d.again = d.line("Repeat new password", password=True)
    return bool(d.exec())


class LoginDialog(QDialog):
    def __init__(self, store: Store, message: str = "", search: bool = True):
        super().__init__()
        self.store, self.client = store, None
        self.setWindowTitle("Sign in to CORP")
        self.setMinimumWidth(400)
        box = QVBoxLayout(self)
        box.setSpacing(10)
        box.setContentsMargins(28, 24, 28, 24)
        self.server = QComboBox()
        self.server.setEditable(True)
        if store.get("server"):
            self.server.addItem(store.get("server"))
        self.server.lineEdit().setPlaceholderText(f"https://server-name:{DEFAULT_PORT}")
        self.username = QLineEdit(store.get("username", ""))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.status = label(message, "error" if message else "muted")
        self.go = button("Sign in", self.sign_in, primary=True)
        self.go.setDefault(True)
        self.find = button("Find servers", self.search)
        self.register = button("Register", self.sign_up)
        dark = self.palette().window().color().lightness() < 128
        box.addWidget(logo(170, "#e8edf1" if dark else "#000080"))
        for name, w in (("Server", self.server), ("Username", self.username), ("Password", self.password)):
            caption = label(name, "strong")
            caption.setBuddy(w)
            box.addWidget(caption)
            box.addWidget(w)
        box.addWidget(self.status)
        for w in (self.go, self.find, self.register):
            box.addWidget(w)
        (self.password if self.username.text() else self.username).setFocus()
        if search and not store.get("server"):
            self.search()

    def say(self, text: str, error: bool = False):
        self.status.setObjectName("error" if error else "muted")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setText(text)

    def busy(self, on: bool):
        for w in (self.go, self.find, self.register):
            w.setEnabled(not on)

    def search(self):
        self.busy(True)
        self.say("Looking for servers on this network…")

        def done(servers):
            self.busy(False)
            typed = self.server.currentText()
            known = {self.server.itemText(i) for i in range(self.server.count())}
            for s in servers:
                if s["url"] not in known:
                    self.server.addItem(s["url"])
            self.server.setCurrentText(typed or (servers[0]["url"] if servers else ""))
            self.say(f"Found {', '.join(s['name'] for s in servers)}" if servers else
                     "No server answered. Ask your administrator for its address.")
        background(self, lambda: discover(1.5), done, self.failed)

    def address(self) -> str:
        url = self.server.currentText().strip().rstrip("/")
        if url and "://" not in url:
            url = "https://" + url
        if url.count(":") == 1:
            url += f":{DEFAULT_PORT}"
        return url

    def failed(self, error):
        self.busy(False)
        self.say(str(error), True)

    def open_client(self, then):
        """Build a client for the address, asking once whether to trust a new certificate."""
        url = self.address()
        if not url:
            return self.say("Enter the server address", True)
        self.busy(True)
        trusted = self.store.get("certificates", {}).get(url)

        def connect():
            if url.startswith("https") and trusted is None:
                try:  # a certificate from a recognised authority needs no question
                    client = CorpClient(url)
                    client.info()
                    return client, None
                except CorpError as e:
                    if "CERTIFICATE" not in str(e).upper():
                        raise
                try:
                    return None, fetch_certificate(url)
                except OSError as e:
                    raise CorpError("unreachable", f"Cannot reach the server: {e}") from e
            client = CorpClient(url, ca_data=trusted)
            try:
                client.info()
            except CorpError as e:
                if trusted and "CERTIFICATE" in str(e).upper():
                    raise CorpError("certificate_changed", "The server's certificate has changed since this computer "
                                    "last connected. Ask your administrator before continuing.") from e
                raise
            return client, None

        def done(result):
            client, certificate = result
            if client:
                return then(url, client)
            pem, fingerprint = certificate
            pretty = " ".join(fingerprint[i:i + 4] for i in range(0, 64, 4))
            answer = QMessageBox.question(
                self, "Trust this server?", f"This is the first connection to {url}.\n\nCheck this fingerprint with "
                f"your administrator:\n\n{pretty}\n\nDoes it match?", defaultButton=QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return self.failed("Not connected: the server was not trusted")
            self.store.set(certificates={**self.store.get("certificates", {}), url: pem})
            then(url, CorpClient(url, ca_data=pem))

        background(self, connect, done, self.failed)

    def sign_in(self):
        username, password = self.username.text().strip(), self.password.text()
        if not username or not password:
            return self.say("Enter your username and password", True)

        def then(url, client):
            self.say("Signing in…")
            background(self, lambda: client.login(
                username, password, device_key=self.store.get("device_key"), device_name=platform.node()[:120],
                kind="desktop"), lambda user: done(url, client, user), self.failed)

        def done(url, client, user):
            self.store.set(server=url, username=username)
            if user["must_change_password"]:
                if not password_dialog(self, client, required=True):
                    return self.failed("You need to choose a new password to continue")
                user["must_change_password"] = False
            self.client = client
            self.accept()
        self.open_client(then)

    def sign_up(self):
        def then(url, client):
            background(self, lambda: client.get("/auth/departments"), lambda rows: form(client, rows), self.failed)

        def form(client, departments):
            self.busy(False)
            self.say("")

            def submit(d):
                if d.secret.text() != d.again.text():
                    raise ValueError("The passwords do not match")
                values = dict(full_name=d.name.text(), username=d.user.text(), password=d.secret.text(),
                              employee_id=d.number.text() or None, department_id=d.department.currentData())
                return lambda: client.post("/auth/register", **values)
            d = FormDialog(self, "Register", submit, "Register")
            d.name, d.user = d.line("Full name"), d.line("Username")
            d.number = d.line("Employee ID (optional)")
            d.department = d.choice("Department", [("None", None)] + [(x["name"], x["id"]) for x in departments])
            d.secret = d.line("Password (at least 8 characters)", password=True)
            d.again = d.line("Repeat password", password=True)
            if d.exec():
                self.username.setText(d.user.text())
                self.say("Registered. You can sign in once an administrator approves your account.")
        self.open_client(then)
