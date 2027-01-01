import itertools
import threading
import time

import pytest

from corp import CorpClient, CorpServer, ServerConfig

PASSWORD = "correct-horse-1"


class Office:
    """A real server on a loopback port, with helpers to add people and sign them in."""

    def __init__(self, path, **config):
        options = {"tls": False, "discovery": False, "host": "127.0.0.1", "port": 0, "scheduler_seconds": 3600}
        self.server = CorpServer(ServerConfig(data_dir=path, **{**options, **config}))
        self.server.add_user("admin", PASSWORD, "Admin", role="admin")
        self.clients = []
        self.start()

    def start(self, port=0):
        self.server.config.port = port
        self.uvicorn = self.server.uvicorn_server(log_level="warning")
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.thread.start()
        wait_for(lambda: self.uvicorn.started)
        self.port = self.uvicorn.servers[0].sockets[0].getsockname()[1]
        scheme = "https" if self.server.config.tls else "http"
        self.url = f"{scheme}://127.0.0.1:{self.port}"

    def stop(self):
        self.uvicorn.should_exit = True
        self.thread.join(15)
        assert not self.thread.is_alive()

    def add(self, username, department=None, role="employee"):
        return self.server.add_user(username, PASSWORD, username.title(), department_id=department, role=role)

    def login(self, username, **options):
        client = CorpClient(self.url, **options)
        client.login(username, PASSWORD)
        self.clients.append(client)
        return client

    def close(self):
        for client in self.clients:
            client.close()
        if self.thread.is_alive():
            self.stop()


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.01)
    raise AssertionError("timed out waiting for a condition")


@pytest.fixture
def make_office(tmp_path):
    offices, n = [], itertools.count()

    def make(**config):
        offices.append(Office(tmp_path / f"data{next(n)}", **config))
        return offices[-1]
    yield make
    for office in offices:
        office.close()


@pytest.fixture
def office(make_office):
    """admin, plus finance (fatima: manager, farid) and it (ivan, irene)."""
    o = make_office()
    o.admin = o.login("admin")
    o.finance = o.admin.post("/departments", name="Finance")["id"]
    o.it = o.admin.post("/departments", name="IT")["id"]
    o.ids = {"fatima": o.add("fatima", o.finance, "manager"), "farid": o.add("farid", o.finance),
             "ivan": o.add("ivan", o.it), "irene": o.add("irene", o.it)}
    for name in o.ids:
        setattr(o, name, o.login(name))
    return o
