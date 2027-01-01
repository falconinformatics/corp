"""Drives the real desktop window against a real server, without a screen."""
import gc
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QObject, QUrl  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox, QPushButton  # noqa: E402

from corp.client import fetch_certificate  # noqa: E402
from corp.desktop import dialogs, runtime  # noqa: E402
from corp.desktop.app import MainWindow  # noqa: E402
from corp.desktop.dialogs import LoginDialog  # noqa: E402
from corp.desktop.runtime import Store, stylesheet  # noqa: E402

from conftest import PASSWORD  # noqa: E402


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(stylesheet(False))
    app.setQuitOnLastWindowClosed(False)
    return app


def spin(app, condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if value := condition():
            return value
        time.sleep(0.005)
    raise AssertionError("timed out waiting for the interface")


def sign_in(app, office, tmp_path, name="ivan"):
    login = LoginDialog(Store(tmp_path / f"{name}.json"), search=False)
    login.server.setCurrentText(office.url)
    login.username.setText(name)
    login.password.setText(PASSWORD)
    login.sign_in()
    spin(app, lambda: login.result() == QDialog.DialogCode.Accepted or login.status.objectName() == "error")
    assert login.client, login.status.text()
    window = MainWindow(login.client, login.client.me()["permissions"])
    window.show()
    spin(app, lambda: window.users and login.client.connected)
    return window


def press(widget, text):
    next(b for b in widget.findChildren(QPushButton) if b.text() == text and not b.isHidden()).click()


def test_messages_in_the_window(app, office, tmp_path, monkeypatch):
    w = sign_in(app, office, tmp_path)
    page = w.pages[0]
    m = office.farid.send_message("Hello <b>Ivan</b>", user="ivan")
    spin(app, lambda: page.list.count() == 1)
    page.open(page.list.item(0).data(0x100))
    spin(app, lambda: "Hello <b>Ivan</b>" in page.view.toPlainText())  # shown as typed, not as markup
    page.link(QUrl(f"reply:{m['id']}"))
    page.edit.setPlainText("this shit works")
    page.send()
    spin(app, lambda: "this **** works" in page.view.toPlainText())
    assert office.farid.messages(m["conversation_id"])[-1]["reply_to"]["id"] == m["id"]
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(a[-1]))
    page.edit.setPlainText("kill yourself")
    page.send()
    spin(app, lambda: warned)
    assert page.edit.toPlainText() == "kill yourself"  # kept for the person to rephrase
    w.pages[0].write_to({"user_id": office.ids["irene"]})
    page.edit.setPlainText("New conversation")
    page.send()
    spin(app, lambda: page.current and "New conversation" in page.view.toPlainText())
    w.quit()


def test_requests_and_alerts(app, office, tmp_path, monkeypatch):
    w = sign_in(app, office, tmp_path, "farid")
    notices = []
    monkeypatch.setattr(w.tray, "showMessage", lambda *a: notices.append(a[0]))
    r = office.ivan.create_request("Need approval", department="Finance", priority="urgent")
    spin(app, lambda: notices == ["New request: Need approval"])
    w.follow(w.last_notice)
    page = w.pages[1]
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: ("On it", True))
    spin(app, lambda: page.detail.findChildren(QPushButton))
    for name, status in (("Acknowledge", "acknowledged"), ("Start work", "in_progress"), ("Complete", "completed")):
        spin(app, lambda: any(b.text() == name and not b.isHidden() for b in page.detail.findChildren(QPushButton)))
        press(page.detail, name)
        spin(app, lambda: office.ivan.get_request(r["id"])["status"] == status)
    office.fatima.announce("Evacuate", priority="critical")
    spin(app, lambda: w.critical_box)
    assert w.critical_box.text() == "Evacuate"
    w.critical_box.close()
    w.quit()


def test_session_end_and_reconnect_banner(app, office, tmp_path):
    w = sign_in(app, office, tmp_path)
    ended = []
    w.signed_out.connect(ended.append)
    w.handle("connection", {"online": False})
    assert not w.offline.isHidden()
    office.admin.patch(f"/users/{office.ids['ivan']}", status="disabled")
    spin(app, lambda: ended)
    assert not w.isVisible()


def test_certificate_is_confirmed_once(app, make_office, tmp_path, monkeypatch):
    o = make_office(tls=True)
    o.add("ivan")
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    fetched = []
    monkeypatch.setattr(dialogs, "fetch_certificate", lambda url: fetched.append(url) or fetch_certificate(url))
    counts = []
    for _ in range(2):
        sign_in(app, o, tmp_path).quit()
        counts.append((len(fetched), len(asked)))
    assert counts == [(1, 1), (1, 1)]
    assert "fingerprint" in asked[0]


def test_background_result_is_used_once(app):
    owner, results = QObject(), []
    runtime.background(owner, lambda: "sent", results.append)
    number = max(runtime._jobs)
    spin(app, lambda: results)
    runtime._inbox.finished.emit(number)  # announced a second time
    for _ in range(5):
        app.processEvents()
    assert results == ["sent"]


def test_background_work_releases_windows_on_the_interface_thread(app):
    released = []

    class Window:
        def __del__(self):
            released.append(threading.current_thread())

        def work(self):
            return "done"

    owner, results = QObject(), []
    for _ in range(200):
        runtime.background(owner, Window().work, results.append)
    spin(app, lambda: len(results) == 200)
    gc.collect()
    assert released == [threading.main_thread()] * 200  # all of them: nothing is kept either
