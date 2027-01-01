"""Python API for applications and the desktop client."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import socket
import ssl
import threading
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect as ws_connect

log = logging.getLogger("corp.client")
DEAD_AFTER = 50  # the server sends a heartbeat every 20 seconds


class CorpError(Exception):
    """A refused request. `code` is stable; the message is for people."""

    def __init__(self, code: str, message: str, status: int = 0):
        super().__init__(message)
        self.code, self.status = code, status


def fetch_certificate(url: str, timeout: float = 5) -> tuple[str, str]:
    """(PEM, SHA-256 fingerprint) a server presents, unverified - show it to the user before trusting it."""
    parts = urlsplit(url)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((parts.hostname, parts.port or 443), timeout) as raw:
        with context.wrap_socket(raw, server_hostname=parts.hostname) as s:
            der = s.getpeercert(binary_form=True)
    return ssl.DER_cert_to_PEM_cert(der), hashlib.sha256(der).hexdigest()


def _tls_context(url: str, ca_file, ca_data: str | None, fingerprint: str | None):
    if not url.startswith("https"):
        return None
    if fingerprint and not ca_data:
        ca_data, actual = fetch_certificate(url)
        if actual != fingerprint.replace(":", "").lower():
            raise CorpError("certificate_mismatch", "The server's certificate does not match the expected fingerprint")
    if not ca_file and not ca_data:
        return ssl.create_default_context()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(ca_file) if ca_file else None, cadata=ca_data)
    # Only the pinned certificate can pass, so a changed LAN address need not invalidate it.
    context.check_hostname = False
    return context


class CorpClient:
    """Thread-safe client.

    Every method returns plain dictionaries from the REST API. `connect()` starts a background
    thread which delivers live events to handlers registered with `on()`, reconnects after
    network interruptions, and collects messages that arrived in the meantime.

    Events: message, request, announcement, announcement.withdrawn, notification, receipt,
    presence, conversation, conversation.read, directory, settings, plus the local events
    `connection` ({"online": bool}) and `signed_out`. "*" receives everything.
    """

    def __init__(self, url: str, token: str | None = None, *, ca_file: str | Path | None = None,
                 ca_data: str | None = None, fingerprint: str | None = None, timeout: float = 15):
        self.url = url.rstrip("/")
        self.token = token
        self.user: dict | None = None
        self._tls = _tls_context(self.url, ca_file, ca_data, fingerprint)
        # trust_env off: LAN traffic must not be sent through an internet proxy.
        self._http = httpx.Client(base_url=f"{self.url}/api", verify=self._tls or True, timeout=timeout,
                                  trust_env=False)
        self._lock = threading.Lock()
        self._active, self._closed = 0, False
        self._handlers: dict[str, list[Callable[[dict], Any]]] = defaultdict(list)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._ws = None
        self._seen: deque[int] = deque(maxlen=1000)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # --- HTTP ---------------------------------------------------------------------
    def request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        params = {k: v for k, v in (params or {}).items() if v is not None}
        with self._lock:
            if self._closed:
                raise CorpError("closed", "This client has been closed")
            self._active += 1
        try:
            response = self._http.request(method, path, params=params, json=json, headers=headers)
        except httpx.HTTPError as e:
            raise CorpError("unreachable", f"Cannot reach the CORP server: {e}") from e
        finally:
            with self._lock:
                self._active -= 1
                last = self._closed and not self._active
            if last:
                self._http.close()
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.is_success:
            return data
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, dict) else {}
        raise CorpError(error.get("code", "error"), error.get("message", f"Server error {response.status_code}"),
                        response.status_code)

    def get(self, path: str, **params):
        return self.request("GET", path, params=params)

    def post(self, path: str, **data):
        return self.request("POST", path, json=_plain(data))

    def patch(self, path: str, **data):
        return self.request("PATCH", path, json=_plain(data))

    def delete(self, path: str):
        return self.request("DELETE", path)

    # --- Session --------------------------------------------------------------------
    def info(self) -> dict:
        return self.get("/info")

    def login(self, username: str, password: str, *, device_key: str | None = None, device_name: str = "",
              kind: str = "api") -> dict:
        result = self.post("/auth/login", username=username, password=password, device_key=device_key,
                           device_name=device_name, kind=kind)
        self.token, self.user = result["token"], result["user"]
        return self.user

    def logout(self) -> None:
        self.disconnect()
        try:
            self.post("/auth/logout")
        finally:
            self.token = self.user = None

    def me(self) -> dict:
        self.user = self.get("/me")
        return self.user

    def change_password(self, current: str, new: str) -> None:
        self.post("/me/password", current_password=current, new_password=new)

    def set_status(self, availability: str | None = None, text: str | None = None) -> dict:
        return self.patch("/me", **_given(availability=availability, status_text=text))

    def set_preferences(self, **preferences) -> dict:
        return self.patch("/me", preferences=preferences)["preferences"]

    # --- Directory --------------------------------------------------------------------
    def users(self, q: str = "", department: int | str | None = None) -> list[dict]:
        return self.get("/users", q=q, department_id=self._department(department))

    def departments(self) -> list[dict]:
        return self.get("/departments")

    def groups(self) -> list[dict]:
        return self.get("/groups")

    def _named(self, path: str, value, *keys: str) -> int | None:
        if value is None or isinstance(value, int):
            return value
        for item in self.get(path):
            if any(str(item[k]).casefold() == str(value).casefold() for k in keys):
                return item["id"]
        raise CorpError("not_found", f"Nothing called {value!r} in {path.strip('/')}", 404)

    def _user(self, value):
        return self._named("/users", value, "username")

    def _department(self, value):
        return self._named("/departments", value, "name")

    def _group(self, value):
        return self._named("/groups", value, "name")

    def _target(self, user, department, group, conversation, office) -> dict:
        target = _given(user_id=self._user(user), department_id=self._department(department),
                        group_id=self._group(group), conversation_id=conversation)
        if office:
            target["office"] = True
        return target

    # --- Messages ------------------------------------------------------------------------
    def send_message(self, body: str = "", *, user: int | str | None = None, department: int | str | None = None,
                     group: int | str | None = None, conversation: int | None = None, office: bool = False,
                     priority: str = "normal", reply_to: int | None = None, template: str | None = None,
                     variables: dict | None = None) -> dict:
        """Send to one target. Users go by id or username; departments and groups by id or name."""
        return self.post("/messages", body=body, priority=priority, reply_to_id=reply_to, template=template,
                         variables=variables or {}, **self._target(user, department, group, conversation, office))

    def broadcast(self, body: str = "", *, users=(), departments=(), groups=(), office: bool = False,
                  priority: str = "normal", template: str | None = None, variables: dict | None = None) -> dict:
        return self.post("/messages/broadcast", body=body, priority=priority, office=office, template=template,
                         variables=variables or {}, user_ids=[self._user(u) for u in users],
                         department_ids=[self._department(d) for d in departments],
                         group_ids=[self._group(g) for g in groups])

    def forward_message(self, message_id: int, *, user=None, department=None, group=None, conversation=None,
                        office: bool = False) -> dict:
        return self.post(f"/messages/{message_id}/forward",
                         **self._target(user, department, group, conversation, office))

    def conversations(self) -> list[dict]:
        return self.get("/conversations")

    def create_group(self, name: str, members=(), **options) -> dict:
        return self.post("/conversations", name=name, kind="group", member_ids=[self._user(m) for m in members],
                         **options)

    def create_channel(self, name: str, members=(), *, private: bool = False, **options) -> dict:
        return self.post("/conversations", name=name, kind="channel", is_private=private,
                         member_ids=[self._user(m) for m in members], **options)

    def messages(self, conversation: int, *, before: int | None = None, limit: int = 50) -> list[dict]:
        return self.get(f"/conversations/{conversation}/messages", before=before, limit=limit)

    def mark_read(self, conversation: int) -> int:
        return self.post(f"/conversations/{conversation}/read")["read"]

    def message_receipts(self, message_id: int) -> list[dict]:
        return self.get(f"/messages/{message_id}/receipts")

    def search_messages(self, q: str, **filters) -> list[dict]:
        return self.get("/messages/search", q=q, **_plain(filters))

    # --- Requests --------------------------------------------------------------------------
    def create_request(self, title: str, description: str = "", *, department: int | str | None = None,
                       assignee: int | str | None = None, priority: str = "normal", due_at: datetime | None = None,
                       show_on_walls: bool = False) -> dict:
        return self.post("/requests", title=title, description=description, priority=priority, due_at=due_at,
                         department_id=self._department(department), assignee_id=self._user(assignee),
                         show_on_walls=show_on_walls)

    def requests(self, **filters) -> list[dict]:
        """Filters: view (all, assigned, created, department), status ("open" or a list), q, overdue..."""
        return self.get("/requests", **filters)

    def get_request(self, request_id: int) -> dict:
        return self.get(f"/requests/{request_id}")

    def update_request(self, request_id: int, **changes) -> dict:
        return self.patch(f"/requests/{request_id}", **changes)

    def set_request_status(self, request_id: int, status: str, comment: str = "") -> dict:
        return self.post(f"/requests/{request_id}/status", status=status, comment=comment)

    def acknowledge(self, request_id: int, comment: str = "") -> dict:
        return self.set_request_status(request_id, "acknowledged", comment)

    def start(self, request_id: int, comment: str = "") -> dict:
        return self.set_request_status(request_id, "in_progress", comment)

    def complete(self, request_id: int, comment: str = "") -> dict:
        return self.set_request_status(request_id, "completed", comment)

    def reject(self, request_id: int, comment: str = "") -> dict:
        return self.set_request_status(request_id, "rejected", comment)

    def cancel(self, request_id: int, comment: str = "") -> dict:
        return self.set_request_status(request_id, "cancelled", comment)

    def reassign(self, request_id: int, *, department=None, assignee=None, comment: str = "") -> dict:
        return self.post(f"/requests/{request_id}/assign", department_id=self._department(department),
                         assignee_id=self._user(assignee), comment=comment)

    def comment(self, request_id: int, text: str) -> dict:
        return self.post(f"/requests/{request_id}/comments", text=text)

    # --- Announcements and notifications ------------------------------------------------------
    def announce(self, title: str = "", body: str = "", *, departments=(), users=(), priority: str = "normal",
                 show_on_walls: bool = True, duration: int | None = None, starts_at: datetime | None = None,
                 expires_at: datetime | None = None, template: str | None = None,
                 variables: dict | None = None) -> dict:
        """Announce to the whole office, or only to the given departments and users."""
        return self.post("/announcements", title=title, body=body, priority=priority, show_on_walls=show_on_walls,
                         duration=duration, starts_at=starts_at, expires_at=expires_at, template=template,
                         variables=variables or {}, department_ids=[self._department(d) for d in departments],
                         user_ids=[self._user(u) for u in users])

    def announcements(self, **filters) -> list[dict]:
        return self.get("/announcements", **filters)

    def read_announcement(self, announcement_id: int) -> None:
        self.post(f"/announcements/{announcement_id}/read")

    def withdraw_announcement(self, announcement_id: int) -> None:
        self.post(f"/announcements/{announcement_id}/withdraw")

    def notify(self, title: str, body: str = "", *, users=(), departments=(), priority: str = "normal") -> dict:
        return self.post("/notifications", title=title, body=body, priority=priority,
                         user_ids=[self._user(u) for u in users],
                         department_ids=[self._department(d) for d in departments])

    def notifications(self, unread: bool = False, **filters) -> dict:
        return self.get("/notifications", unread=unread, **filters)

    def read_notifications(self, ids: list[int] | None = None) -> None:
        self.post("/notifications/read", ids=ids)

    def templates(self) -> list[dict]:
        return self.get("/templates")

    def save_template(self, name: str, body: str, title: str = "") -> dict:
        return self.post("/templates", name=name, body=body, title=title)

    # --- Live events ------------------------------------------------------------------------------
    def on(self, event: str, handler: Callable[[dict], Any] | None = None):
        """Register handler(data) for an event ("*" handlers receive {"event", "data"}).

        Handlers run on the connection thread, one at a time. Usable as a decorator.
        """
        if handler is None:
            return lambda f: (self._handlers[event].append(f), f)[1]
        self._handlers[event].append(handler)
        return handler

    def connect(self, wait: float | None = 10) -> bool:
        """Start receiving events. Returns whether the connection was up within `wait` seconds."""
        if not self.token:
            raise CorpError("unauthorised", "Sign in first")
        if not (self._thread and self._thread.is_alive()):
            self._stop.clear()
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="corp-events", daemon=True)
            self._thread.start()
        return self._ready.wait(wait) if wait else self._ready.is_set()

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    def run_forever(self) -> None:
        """Connect and block until interrupted, disconnected or signed out."""
        self.connect(wait=None)
        while self._thread and self._thread.is_alive():
            self._thread.join(0.5)

    def disconnect(self) -> None:
        self._stop.set()
        ws, thread = self._ws, self._thread
        if ws:
            try:
                ws.close()
            except Exception:
                log.debug("Closing the connection failed", exc_info=True)
        if thread and thread is not threading.current_thread():
            thread.join(5)

    def close(self) -> None:
        """Disconnect and refuse new requests. Requests still running in other threads finish first."""
        self.disconnect()
        with self._lock:
            self._closed = True
            idle = not self._active
        # Closing sockets another thread is using would let it read or close whatever file or
        # connection is given the same descriptor next, so the last request closes them instead.
        if idle:
            self._http.close()

    def _emit(self, event: str, data: dict) -> None:
        for handler in tuple(self._handlers.get(event, ())):
            self._safely(handler, data)
        for handler in tuple(self._handlers.get("*", ())):
            self._safely(handler, {"event": event, "data": data})

    @staticmethod
    def _safely(handler, data) -> None:
        try:
            handler(data)
        except Exception:
            log.exception("An event handler failed")

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                keep_going = self._session()
            except (OSError, WebSocketException, ValueError, CorpError) as e:
                log.info("Connection lost: %s", e)
                keep_going = True
            if self._ready.is_set():
                attempt = 0
                self._ready.clear()
                self._emit("connection", {"online": False})
            self._ws = None
            if not keep_going:
                return
            attempt += 1
            # Jitter stops a whole office from reconnecting at the same instant.
            self._stop.wait(min(30, 0.5 * 2 ** min(attempt, 6)) * random.uniform(0.5, 1))

    def _session(self) -> bool:
        """One connection, until it drops. False means do not reconnect."""
        with ws_connect("ws" + self.url[4:] + "/ws", ssl=self._tls, open_timeout=10, close_timeout=2,
                        proxy=None, max_size=1 << 22) as ws:
            self._ws = ws
            if self._stop.is_set():
                return False
            ws.send(json.dumps({"type": "auth", "token": self.token}))
            first = json.loads(ws.recv(timeout=15))
            if first["event"] != "ready":
                self._emit("signed_out", first["data"])
                return False
            self._ready.set()
            self._emit("connection", {"online": True, **first["data"]})
            self._catch_up()
            try:
                while not self._stop.is_set():
                    frame = json.loads(ws.recv(timeout=DEAD_AFTER))
                    event, data = frame["event"], frame["data"]
                    if event == "heartbeat":
                        continue
                    if event == "message":
                        if data["id"] in self._seen:
                            continue
                        self._seen.append(data["id"])
                        if not (self.user and data["sender"] and data["sender"]["id"] == self.user["id"]):
                            ws.send(json.dumps({"type": "ack", "message_ids": [data["id"]]}))
                    self._emit(event, data)
            except ConnectionClosed as e:
                if e.rcvd and e.rcvd.code == 4401:
                    self._emit("signed_out", {"code": "session_ended", "message": "Your session has ended"})
                    return False
                raise
        return not self._stop.is_set()

    def _catch_up(self) -> None:
        """Deliver messages sent while this client was disconnected."""
        while not self._stop.is_set():
            missed = self.get("/messages/undelivered", limit=200)
            if not missed:
                return
            for message in missed:
                if message["id"] not in self._seen:
                    self._seen.append(message["id"])
                    self._emit("message", message)
            self.post("/messages/delivered", message_ids=[m["id"] for m in missed])


class AsyncCorpClient:
    """asyncio flavour of CorpClient: same methods, awaited. Handlers run on the event loop."""

    def __init__(self, *args, **kwargs):
        self.sync = CorpClient(*args, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await asyncio.to_thread(self.sync.close)

    def __getattr__(self, name):
        target = getattr(self.sync, name)
        if name.startswith("_") or not callable(target):
            return target

        async def call(*args, **kwargs):
            return await asyncio.to_thread(target, *args, **kwargs)
        return call

    def on(self, event: str, handler=None):
        if handler is None:
            return lambda f: (self.on(event, f), f)[1]
        loop = asyncio.get_running_loop()

        def deliver(data):
            if asyncio.iscoroutinefunction(handler):
                asyncio.run_coroutine_threadsafe(handler(data), loop)
            else:
                loop.call_soon_threadsafe(handler, data)
        self.sync.on(event, deliver)
        return handler


def _given(**values) -> dict:
    return {k: v for k, v in values.items() if v is not None}


def _plain(values: dict) -> dict:
    return {k: v.astimezone().isoformat() if isinstance(v, datetime) else v for k, v in values.items()}
