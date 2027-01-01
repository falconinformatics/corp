"""The pages of the main window."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QInputDialog, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPlainTextEdit, QScrollArea, QSplitter, QTextBrowser, QVBoxLayout, QWidget)

from .dialogs import PRIORITIES, FormDialog, announcement_dialog, password_dialog, request_dialog
from .runtime import background, button, clear, label, panel, when, words

ID = Qt.ItemDataRole.UserRole
AVAILABILITY = [("Available", "available"), ("Busy", "busy"), ("Away", "away"), ("Do not disturb", "dnd")]


def item_list() -> QListWidget:
    """A list that shortens long lines instead of scrolling sideways."""
    w = QListWidget()
    w.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    w.setTextElideMode(Qt.TextElideMode.ElideRight)
    return w


class Page(QWidget):
    title = ""

    def __init__(self, window):
        super().__init__()
        self.setObjectName("page")
        self.window_, self.client = window, window.client
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(20, 16, 20, 16)
        self.box.setSpacing(10)
        self.head = QHBoxLayout()
        self.head.addWidget(label(self.title, "title", wrap=False), 1)
        self.box.addLayout(self.head)

    def run(self, func, done=None):
        background(self, func, done, lambda e: self.window_.problem(e))

    def refresh(self):
        """Reload from the server."""

    def event_received(self, name: str, data: dict):
        """A live event arrived."""


class Cards(QScrollArea):
    """A scrolling column of widgets."""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("page")
        self.column = QVBoxLayout(inner)
        self.column.setContentsMargins(0, 0, 8, 0)
        self.setWidget(inner)

    def fill(self, widgets, empty: str):
        clear(self.column)
        for w in widgets or [label(empty, "muted")]:
            self.column.addWidget(w)
        self.column.addStretch(1)


class EnterEdit(QPlainTextEdit):
    """Enter sends, Shift+Enter starts a new line."""

    def __init__(self, send):
        super().__init__()
        self.send = send
        self.setFixedHeight(68)
        self.setPlaceholderText("Write a message. Enter sends, Shift+Enter adds a line.")

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and \
                not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.send()
        else:
            super().keyPressEvent(event)


class MessagesPage(Page):
    title = "Messages"

    def __init__(self, window):
        super().__init__(window)
        self.current: dict | None = None
        self.target: dict | None = None  # a conversation that does not exist until the first message
        self.messages: list[dict] = []
        self.reply_to: dict | None = None
        self.more = False
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search all messages")
        self.search.returnPressed.connect(self.find)
        self.head.addWidget(self.search)
        self.head.addWidget(button("New group", self.new_group))
        self.head.addWidget(button("New message", self.new_message, primary=True))

        self.list = item_list()
        self.list.setMinimumWidth(220)
        self.list.itemClicked.connect(lambda item: self.open(item.data(ID)))
        self.list.itemActivated.connect(lambda item: self.open(item.data(ID)))
        self.heading = label("Choose a conversation", "strong")
        self.join = button("Join channel", self.join_channel)
        self.join.hide()
        self.view = QTextBrowser()
        self.view.setOpenLinks(False)
        self.view.anchorClicked.connect(self.link)
        self.replying = label("", "muted")
        self.cancel_reply = button("Cancel reply", lambda: self.set_reply(None))
        self.edit = EnterEdit(self.send)
        self.priority = QComboBox()
        for text, value in PRIORITIES:
            self.priority.addItem(text, value)
        self.send_button = button("Send", self.send, primary=True)

        right = QWidget()
        column = QVBoxLayout(right)
        column.setContentsMargins(8, 0, 0, 0)
        for widgets, stretch in (((self.heading, self.join), 0), ((self.view,), 1),
                                 ((self.replying, self.cancel_reply), 0), ((self.edit, self.priority, self.send_button), 0)):
            row = QHBoxLayout()
            for i, w in enumerate(widgets):
                row.addWidget(w, 1 if i == 0 else 0)
            column.addLayout(row, stretch)
        splitter = QSplitter()
        splitter.addWidget(self.list)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 640])
        self.box.addWidget(splitter, 1)
        self.set_reply(None)
        self.composer(False)
        self.reload_timer = QTimer(self, singleShot=True, interval=200)
        self.reload_timer.timeout.connect(self.refresh)

    def composer(self, on: bool):
        for w in (self.edit, self.priority, self.send_button):
            w.setEnabled(on)

    # Conversation list
    def refresh(self):
        self.run(self.client.conversations, self.show_list)

    def show_list(self, rows):
        self.list.clear()
        for c in rows:
            last = c["last_message"]
            preview = f"{last['sender']['full_name'] if last['sender'] else ''}: {last['body']}" if last else \
                "No messages yet" if c["is_member"] else "Public channel. Open it to read or join."
            name = f"{c['name']}  ({c['unread']})" if c["unread"] else c["name"]
            item = QListWidgetItem(f"{name}\n{preview.splitlines()[0][:60]}", self.list)
            item.setData(ID, c)
            if c["unread"]:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            if self.current and c["id"] == self.current["id"]:
                self.current = c
                self.list.setCurrentItem(item)
        self.window_.count(0, sum(c["unread"] for c in rows))

    def open(self, conversation: dict, keep: bool = False):
        self.current, self.target = conversation, None
        kind = {"direct": "", "group": "Group", "channel": "Channel", "department": "Department", "team": "Team",
                "office": "Whole office"}[conversation["kind"]]
        self.heading.setText(conversation["name"] + (f"  –  {kind}" if kind else ""))
        joinable = conversation["kind"] == "channel" and not conversation["is_member"]
        self.join.setVisible(joinable)
        self.composer(not joinable)
        if not keep:
            self.set_reply(None)
            self.messages = []
            self.view.clear()
            self.edit.setFocus()
        self.load()

    def load(self):
        cid = self.current["id"]

        def done(rows):
            if not self.current or self.current["id"] != cid:
                return  # another conversation was opened meanwhile
            known = {m["id"]: m for m in self.messages} | {m["id"]: m for m in rows}
            self.more = len(rows) == 50 if not self.messages else self.more
            self.messages = [known[i] for i in sorted(known)]
            self.draw()
            self.mark_read()
        self.run(lambda: self.client.messages(cid), done)

    def older(self):
        cid, first = self.current["id"], self.messages[0]["id"]

        def done(rows):
            if self.current and self.current["id"] == cid:
                self.more = len(rows) == 50
                self.messages = rows + self.messages
                self.draw(bottom=False)
        self.run(lambda: self.client.messages(cid, before=first), done)

    def mark_read(self):
        """Only counts as read when the person can actually see it."""
        if self.current and self.window_.isActiveWindow() and self.isVisible() and self.current.get("unread"):
            cid = self.current["id"]
            self.current["unread"] = 0
            self.run(lambda: self.client.mark_read(cid), lambda _: self.reload_timer.start())

    def draw(self, bottom: bool = True):
        me, parts = self.client.user["id"], []
        if self.more:
            parts.append('<p align="center"><a href="older:0">Show earlier messages</a></p>')
        for m in self.messages:
            sender = m["sender"]["full_name"] if m["sender"] else "Former employee"
            mine = m["sender"] and m["sender"]["id"] == me
            info = [when(m["created_at"])]
            if m["priority"] != "normal":
                info.append(f"<b>{words(m['priority'])}</b>")
            if m["forwarded_from"]:
                info.append(f"forwarded from {escape(m['forwarded_from'])}")
            if m["moderated"]:
                info.append("edited by the message filter")
            if r := m.get("receipts"):
                n = r["recipients"]
                state = "read" if n and r["read"] == n else "delivered" if n and r["delivered"] == n else "sent"
                if n > 1:
                    state = f"read by {r['read']} of {n}"
                info.append(f'<a href="info:{m["id"]}">{state}</a>')
            info += [f'<a href="reply:{m["id"]}">Reply</a>', f'<a href="forward:{m["id"]}">Forward</a>']
            quote = ""
            if m["reply_to"]:
                q = m["reply_to"]
                name = q["sender"]["full_name"] if q["sender"] else "Former employee"
                quote = f'<blockquote><i>{escape(name)}: {escape(q["body"][:120])}</i></blockquote>'
            body = escape(m["body"]).replace("\n", "<br>")
            parts.append(f'<p style="margin: 10px 4px"><b>{"You" if mine else escape(sender)}</b> '
                         f'<small>{" · ".join(info)}</small></p>{quote}<p style="margin: 0 4px 10px">{body}</p>')
        bar = self.view.verticalScrollBar()
        position, near_end = bar.value(), bar.value() >= bar.maximum() - 40
        self.view.setHtml("".join(parts) or "<p>No messages yet. Write the first one below.</p>")
        bar.setValue(bar.maximum() if bottom and near_end or bottom and not position else position)

    def link(self, url: QUrl):
        action, _, number = url.toString().partition(":")
        message = next((m for m in self.messages if m["id"] == int(number)), None)
        if action == "older":
            self.older()
        elif action == "reply" and message:
            self.set_reply(message)
            self.edit.setFocus()
        elif action == "forward" and message:
            self.choose_target("Forward to", lambda t: self.run(
                lambda: self.client.post(f"/messages/{message['id']}/forward", **t), self.sent))
        elif action == "info" and message:
            self.run(lambda: self.client.message_receipts(message["id"]), self.show_receipts)

    def show_receipts(self, rows):
        text = "\n".join(f"{r['user']['full_name']}: " + (f"read {when(r['read_at'])}" if r["read_at"] else
                         f"delivered {when(r['delivered_at'])}" if r["delivered_at"] else "not delivered yet")
                         for r in rows)
        QMessageBox.information(self, "Delivery", text or "There were no other recipients.")

    def set_reply(self, message):
        self.reply_to = message
        self.replying.setText(f"Replying to: {message['body'][:80]}" if message else "")
        self.replying.setVisible(bool(message))
        self.cancel_reply.setVisible(bool(message))

    # Sending
    def send(self):
        text = self.edit.toPlainText().strip()
        if not text or not (self.current or self.target) or not self.send_button.isEnabled():
            return
        values = {"body": text, "priority": self.priority.currentData(),
                  "reply_to_id": self.reply_to and self.reply_to["id"],
                  **(self.target or {"conversation_id": self.current["id"]})}
        self.composer(False)

        def done(message):
            self.composer(True)
            self.edit.clear()
            self.priority.setCurrentIndex(0)
            self.set_reply(None)
            self.edit.setFocus()
            self.sent(message)

        def failed(error):  # the text stays in the box so that nothing is lost
            self.composer(True)
            self.window_.problem(error)
        background(self, lambda: self.client.post("/messages", **values), done, failed)

    def sent(self, message):
        if message.get("moderation"):
            self.window_.say(message["moderation"]["message"])
        self.show_conversation(message["conversation_id"])

    def show_conversation(self, cid: int):
        def done(rows):
            self.show_list(rows)
            if c := next((c for c in rows if c["id"] == cid), None):
                self.open(c, keep=bool(self.current and self.current["id"] == cid))
        self.run(self.client.conversations, done)

    def choose_target(self, title: str, then):
        people = [(u["full_name"], {"user_id": u["id"]}) for u in self.window_.users
                  if u["id"] != self.client.user["id"]]
        places = [(f"{d['name']} (department)", {"department_id": d["id"]}) for d in self.window_.departments]
        places += [(f"{g['name']} ({'team' if g['kind'] == 'team' else 'list'})", {"group_id": g["id"]})
                   for g in self.window_.groups]
        if self.window_.can("message.office"):
            places.append(("Everyone in the office", {"office": True}))
        options = dict(places + people)
        name, ok = QInputDialog.getItem(self, title, "Person, department or team", list(options), 0, False)
        if ok and name in options:
            then(options[name])

    def new_message(self):
        self.choose_target("New message", self.write_to)

    def write_to(self, target: dict):
        """Open the conversation with this person or department, or prepare to start one."""
        people = {"user_id": self.window_.users, "department_id": self.window_.departments,
                  "group_id": self.window_.groups}
        key, value = next(iter(target.items()))
        for i in range(self.list.count()):
            c = self.list.item(i).data(ID)
            if (key == "user_id" and c["kind"] == "direct" and any(m["id"] == value for m in c["members"])) or \
                    (key == "office" and c["kind"] == "office") or (key != "user_id" and c.get(key) == value):
                self.list.setCurrentRow(i)
                return self.open(c)
        row = next((x for x in people.get(key, []) if x["id"] == value), {"name": "Everyone in the office"})
        self.current, self.target, self.messages = None, target, []
        self.list.setCurrentRow(-1)
        self.heading.setText(row.get("full_name") or row["name"])
        self.join.hide()
        self.view.setHtml("<p>No messages yet. Write the first one below.</p>")
        self.composer(True)
        self.edit.setFocus()

    def new_group(self):
        def submit(d):
            name, members = d.name.text().strip(), d.checked(d.members)
            if not name or not members:
                raise ValueError("Enter a name and choose at least one person")
            return lambda: self.client.create_group(name, members)
        d = FormDialog(self, "New group", submit, "Create group")
        d.name = d.line("Name")
        d.members = d.checks("Members", [(u["full_name"], u["id"]) for u in self.window_.users
                                         if u["id"] != self.client.user["id"]])
        if d.exec():
            self.show_conversation(d.result_value["id"])

    def join_channel(self):
        cid = self.current["id"]
        self.run(lambda: self.client.post(f"/conversations/{cid}/join"), lambda c: (self.open(c), self.refresh()))

    def find(self):
        q = self.search.text().strip()
        if not q:
            return

        def done(rows):
            if not rows:
                return self.window_.say(f"No messages contain “{q}”")
            options = [f"{when(m['created_at'])}  {m['sender']['full_name'] if m['sender'] else 'Former employee'}: "
                       f"{' '.join(m['body'].split())[:90]}" for m in rows]
            choice, ok = QInputDialog.getItem(self, "Search results", f"{len(rows)} messages", options, 0, False)
            if ok:
                self.show_conversation(rows[options.index(choice)]["conversation_id"])
        self.run(lambda: self.client.search_messages(q), done)

    def event_received(self, name, data):
        if name == "message":
            if self.current and data["conversation_id"] == self.current["id"]:
                if not data["sender"] or data["sender"]["id"] != self.client.user["id"]:
                    self.current["unread"] = self.current.get("unread", 0) + 1
                self.load()
            self.reload_timer.start()
        elif name == "receipt" and self.current and data["conversation_id"] == self.current["id"]:
            self.load()
        elif name in ("conversation", "conversation.read", "directory"):
            self.reload_timer.start()


class RequestsPage(Page):
    title = "Requests"
    VIEWS = [("Everything I can see", "all"), ("Assigned to me", "assigned"), ("My department", "department"),
             ("Created by me", "created")]

    def __init__(self, window):
        super().__init__(window)
        self.current = None
        self.view = QComboBox()
        for text, value in self.VIEWS:
            self.view.addItem(text, value)
        self.open_only = QCheckBox("Open only")
        self.open_only.setChecked(True)
        self.view.currentIndexChanged.connect(lambda *_: self.refresh())
        self.open_only.toggled.connect(lambda *_: self.refresh())
        for w in (self.view, self.open_only, button("New request", self.new, primary=True)):
            self.head.addWidget(w)
        self.list = item_list()
        self.list.setMinimumWidth(260)
        self.list.itemClicked.connect(lambda item: self.open(item.data(ID)))
        self.list.itemActivated.connect(lambda item: self.open(item.data(ID)))
        self.detail = Cards()
        self.detail.fill([], "Choose a request to see its details and history.")
        splitter = QSplitter()
        splitter.addWidget(self.list)
        splitter.addWidget(self.detail)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([340, 580])
        self.box.addWidget(splitter, 1)

    def refresh(self):
        view, status = self.view.currentData(), "open" if self.open_only.isChecked() else ""
        self.run(lambda: self.client.requests(view=view, status=status), self.show_list)

    def show_list(self, rows):
        self.list.clear()
        for r in rows:
            to = " / ".join(x for x in (r["department"] and r["department"]["name"],
                                        r["assignee"] and r["assignee"]["full_name"]) if x)
            flags = [words(r["status"])] + ([words(r["priority"])] if r["priority"] != "normal" else []) + \
                (["Overdue"] if r["overdue"] else [])
            item = QListWidgetItem(f"{r['title']}\n{r['number']}  {to}  –  {', '.join(flags)}", self.list)
            item.setData(ID, r["id"])
            if r["overdue"] or r["priority"] == "critical":
                item.setForeground(QColor("#d9534f"))
            if r["id"] == self.current:
                self.list.setCurrentItem(item)
        if not rows:
            item = QListWidgetItem("No requests here", self.list)
            item.setFlags(Qt.ItemFlag.NoItemFlags)

    def open(self, request_id):
        if request_id is None:
            return
        self.current = request_id
        self.run(lambda: self.client.get_request(request_id), lambda r: self.show(r) if r["id"] == self.current else None)

    def show(self, r=None):
        if r is None:  # QWidget.show()
            return super().show()
        name = lambda u: u["full_name"] if u else "nobody"  # noqa: E731
        lines = [f"{words(r['status'])}, {r['priority']} priority" + (", overdue" if r["overdue"] else ""),
                 f"From {name(r['requester'])}", f"Department: {r['department']['name'] if r['department'] else 'none'}",
                 f"Assigned to {name(r['assignee'])}"] + ([f"Due {when(r['due_at'])}"] if r["due_at"] else [])
        actions = QWidget()
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        names = {"acknowledged": "Acknowledge", "in_progress": "Start work", "completed": "Complete",
                 "rejected": "Reject", "cancelled": "Cancel request"}
        for i, status in enumerate(r["allowed_statuses"]):
            row.addWidget(button(names[status], lambda s=status: self.step(r, s, names[s]), primary=i == 0 and
                                 status != "cancelled"))
        if r["can_reassign"]:
            row.addWidget(button("Reassign", lambda: self.reassign(r)))
        row.addStretch(1)
        history = []
        for e in r["history"]:
            what = {"created": f"created it for {e['new']}", "status": f"changed it to {e['new'].replace('_', ' ')}",
                    "assigned": f"moved it from {e['old']} to {e['new']}", "comment": "commented",
                    "edited": f"edited {e['new']}"}[e["kind"]]
            history.append(label(f"{name(e['actor'])} {what}, {when(e['created_at'])}" +
                                 (f"\n{e['text']}" if e["text"] else "")))
        comment = QLineEdit()
        comment.setPlaceholderText("Add a comment or progress update, then press Enter")
        comment.returnPressed.connect(lambda: comment.text().strip() and self.change(
            lambda text=comment.text(): self.client.comment(r["id"], text)))
        description = [label(r["description"])] if r["description"] else []
        self.detail.fill([label(f"{r['number']}: {r['title']}", "title"), label("\n".join(lines), "muted"), *description,
                          actions, comment, panel(label("History", "strong"), *history)], "")

    def change(self, func):
        def done(r):
            if r.get("moderation"):
                self.window_.say(r["moderation"]["message"])
            self.current = r["id"]
            self.show(r)
            self.refresh()
        self.run(func, done)

    def step(self, r, status, name):
        text, ok = QInputDialog.getMultiLineText(self, name, "Comment (optional)")
        if ok:
            self.change(lambda: self.client.set_request_status(r["id"], status, text))

    def reassign(self, r):
        def submit(d):
            department, user, text = d.department.currentData(), d.user.currentData(), d.comment.text()
            if department is None and user is None:
                raise ValueError("Choose a department or an employee")
            return lambda: self.client.reassign(r["id"], department=department, assignee=user, comment=text)
        d = FormDialog(self, "Reassign request", submit, "Reassign")
        d.department = d.choice("Department", [("None", None)] + [(x["name"], x["id"]) for x in self.window_.departments])
        d.user = d.choice("Employee", [("Anyone in the department", None)] + [
            (x["full_name"], x["id"]) for x in self.window_.users])
        d.comment = d.line("Comment")
        if d.exec():
            self.change(lambda: self.client.get_request(r["id"]))

    def new(self):
        if r := request_dialog(self, self.client, self.window_.users, self.window_.departments):
            self.change(lambda: r)

    def event_received(self, name, data):
        if name == "request":
            self.refresh()
            # Do not rebuild the panel under someone who is typing a comment.
            typing = [w for w in self.detail.findChildren(QLineEdit) if w.text()]
            if data["request"]["id"] == self.current and not typing:
                self.open(self.current)


class AnnouncementsPage(Page):
    title = "Announcements"

    def __init__(self, window):
        super().__init__(window)
        if window.can("announce.office") or window.can("announce.department"):
            self.head.addWidget(button("New announcement", self.new, primary=True))
        self.cards = Cards()
        self.box.addWidget(self.cards, 1)

    def refresh(self):
        self.run(self.client.announcements, self.show_rows)

    def show_rows(self, rows):
        cards = []
        for a in rows:
            by = a["author"]["full_name"] if a["author"] else "Former employee"
            info = f"{by}, {when(a['starts_at'])}" + (f", {a['priority']}" if a["priority"] != "normal" else "")
            card = panel(label(a["title"], "strong"), *([label(a["body"])] if a["body"] else []), label(info, "muted"))
            if not a["read"]:
                card.layout().addWidget(button("Mark as read", lambda i=a["id"]: self.run(
                    lambda: self.client.read_announcement(i), lambda _: self.refresh())))
            cards.append(card)
        self.cards.fill(cards, "No announcements yet.")
        self.window_.count(2, sum(not a["read"] for a in rows))

    def new(self):
        departments = self.window_.departments
        if not self.window_.can("announce.office"):
            own = self.client.user["department"]
            departments = [d for d in departments if own and d["id"] == own["id"]]
        if a := announcement_dialog(self, self.client, departments):
            self.window_.say(a["moderation"]["message"] if a["moderation"] else "Announcement published")
            self.refresh()

    def event_received(self, name, data):
        if name.startswith("announcement"):
            self.refresh()


class PeoplePage(Page):
    title = "People"

    def __init__(self, window):
        super().__init__(window)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a person or department")
        self.search.textChanged.connect(lambda *_: self.draw())
        self.head.addWidget(self.search)
        self.head.addWidget(button("Message", self.write, primary=True))
        self.list = item_list()
        self.list.itemActivated.connect(lambda *_: self.write())
        self.box.addWidget(self.list, 1)

    def refresh(self):
        self.window_.load_directory()

    def draw(self):
        q, selected = self.search.text().casefold(), self.list.currentItem()
        selected = selected and selected.data(ID)
        self.list.clear()
        for u in self.window_.users:
            department = u["department"]["name"] if u["department"] else ""
            if q not in f"{u['full_name']} {u['username']} {department} {u['title']}".casefold():
                continue
            state = dict((v, t) for t, v in AVAILABILITY)[u["availability"]] if u["online"] else "Offline"
            extra = f" – {u['status_text']}" if u["status_text"] else ""
            detail = ", ".join(x for x in (u["title"], department, u["phone"], u["email"]) if x)
            item = QListWidgetItem(f"{u['full_name']}   ({state}{extra})" + (f"\n{detail}" if detail else ""), self.list)
            item.setData(ID, u["id"])
            if not u["online"]:
                item.setForeground(QColor("#87939d"))
            if u["id"] == selected:
                self.list.setCurrentItem(item)

    def write(self):
        item = self.list.currentItem()
        if not item:
            return self.window_.say("Choose a person first")
        if item.data(ID) == self.client.user["id"]:
            return self.window_.say("That is you")
        self.window_.go(0)
        self.window_.pages[0].write_to({"user_id": item.data(ID)})


class NotificationsPage(Page):
    title = "Notifications"

    def __init__(self, window):
        super().__init__(window)
        self.head.addWidget(button("Mark all as read", lambda: self.run(
            self.client.read_notifications, lambda _: self.refresh())))
        self.list = item_list()
        self.list.itemActivated.connect(self.open)
        self.list.itemClicked.connect(self.open)
        self.box.addWidget(self.list, 1)
        self.timer = QTimer(self, singleShot=True, interval=250)
        self.timer.timeout.connect(self.refresh)

    def refresh(self):
        self.run(self.client.notifications, self.show_rows)

    def show_rows(self, data):
        self.list.clear()
        for n in data["items"]:
            item = QListWidgetItem(f"{n['title']}   {when(n['created_at'])}\n{' '.join(n['body'].split())[:140]}", self.list)
            item.setData(ID, n)
            if not n["read_at"]:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
        if not data["items"]:
            QListWidgetItem("Nothing yet", self.list).setFlags(Qt.ItemFlag.NoItemFlags)
        self.window_.count(4, data["unread"])

    def open(self, item):
        if n := item.data(ID):
            self.run(lambda: self.client.read_notifications([n["id"]]), lambda _: self.timer.start())
            self.window_.follow(n)

    def event_received(self, name, data):
        if name in ("notification", "conversation.read"):
            self.timer.start()


class SettingsPage(Page):
    title = "My settings"
    OPTIONS = [("messages", "New messages"), ("requests", "Requests assigned to me and updates to mine"),
               ("announcements", "Announcements"), ("reminders", "Pending and overdue requests"),
               ("desktop", "Show pop-ups on this desktop"), ("sound", "Play a sound")]

    def __init__(self, window):
        super().__init__(window)
        user = self.client.user
        self.availability = QComboBox()
        for text, value in AVAILABILITY:
            self.availability.addItem(text, value)
        self.availability.setCurrentIndex(self.availability.findData(user["availability"]))
        self.status = QLineEdit(user["status_text"])
        self.status.setPlaceholderText("For example: back at 14:00")
        self.status.setMaxLength(200)
        self.checks = {}
        for name, text in self.OPTIONS:
            self.checks[name] = QCheckBox(text)
            self.checks[name].setChecked(user["preferences"][name])
        self.minimum = QComboBox()
        for text, value in (("All priorities", "normal"), ("Urgent and critical", "urgent"), ("Critical only", "critical")):
            self.minimum.addItem(text, value)
        self.minimum.setCurrentIndex(self.minimum.findData(user["preferences"]["min_priority"]))
        cards = Cards()
        cards.fill([
            panel(label("Availability", "strong"), self.availability, self.status),
            panel(label("Notify me about", "strong"), *self.checks.values(), self.minimum,
                  label("Critical items always notify you.", "muted")),
            button("Save settings", self.save, primary=True),
            button("Change password", self.password), button("Sign out", window.sign_out)], "")
        self.box.addWidget(cards, 1)

    def password(self):
        if password_dialog(self, self.client):
            self.window_.say("Password changed. Other computers have been signed out.")

    def save(self):
        availability, text = self.availability.currentData(), self.status.text()
        preferences = {k: w.isChecked() for k, w in self.checks.items()} | {"min_priority": self.minimum.currentData()}

        def done(user):
            self.client.user = user
            self.status.setText(user["status_text"])
            self.window_.say("Settings saved")
        self.run(lambda: self.client.patch("/me", availability=availability, status_text=text, preferences=preferences), done)
