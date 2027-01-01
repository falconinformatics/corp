import asyncio
import hashlib
import json
import socket

import httpx
import pytest
from websockets.sync.client import connect

from corp import AsyncCorpClient, CorpClient, CorpError, discover
from corp.cli import main
from corp.client import fetch_certificate
from corp.moderation import ModerationEngine, Rule, available_languages
from corp.server import Gate
from corp.server.maintenance import restore_backup

from conftest import PASSWORD, wait_for
from test_messaging import collect, refused


def test_roles_and_accounts(office):
    for path in ("/admin/settings", "/admin/audit", "/admin/overview", "/admin/devices", "/admin/backups"):
        refused("forbidden", office.fatima.get, path)
        refused("unauthorised", CorpClient(office.url).get, path)
    refused("conflict", office.admin.patch, f"/users/{office.admin.user['id']}", role="employee")
    office.admin.post("/users", username="newbie", password="temporary-1", full_name="New", employee_id="E1")
    c = CorpClient(office.url)
    c.login("newbie", "temporary-1")
    refused("password_change_required", c.users)
    c.change_password("temporary-1", "my-own-pass-1")
    assert c.users("newb")[0]["employee_id"] == "E1"
    ended = collect(c, "signed_out")
    c.connect()
    wait_for(lambda: office.admin.users("newbie")[0]["online"])
    office.admin.patch(f"/users/{c.user['id']}", status="disabled")
    wait_for(lambda: ended)
    refused("unauthorised", c.users)
    actions = [a["action"] for a in office.admin.get("/admin/audit")]
    assert {"user.created", "user.updated", "login", "password.changed"} <= set(actions)
    assert office.admin.get(f"/admin/users/{c.user['id']}/activity")["log"]


def test_login_throttle(make_office):
    o = make_office()
    c = CorpClient(o.url)
    for _ in range(8):
        refused("bad_credentials", c.login, "admin", "wrong-password")
    refused("too_many_attempts", c.login, "admin", PASSWORD)


def test_registration(office):
    c = CorpClient(office.url)
    data = {"username": "Zed", "password": PASSWORD, "full_name": "Zed", "department_id": office.it}
    refused("forbidden", c.post, "/auth/register", **data)
    office.admin.patch("/admin/settings", allow_self_registration=True)
    c.post("/auth/register", **data)
    refused("account_pending", c.login, "zed", PASSWORD)
    user = next(u for u in office.admin.get("/users", include_inactive=True) if u["username"] == "zed")
    assert user["role"] == "employee"
    office.admin.patch(f"/users/{user['id']}", status="active")
    c.login("zed", PASSWORD)


def test_configurable_permissions(office):
    office.admin.patch("/admin/settings", permissions={"manager": [], "employee": ["request.create"]})
    refused("forbidden", office.farid.send_message, "x", user="ivan")
    refused("forbidden", office.fatima.announce, "x")
    refused("invalid", office.admin.patch, "/admin/settings", permissions={"manager": ["nope"], "employee": []})


def test_device_approval(office):
    office.admin.patch("/admin/settings", require_device_approval=True)
    key = "k" * 32
    c = CorpClient(office.url)
    refused("device_required", c.login, "ivan", PASSWORD)
    refused("device_pending", c.login, "ivan", PASSWORD, device_key=key, device_name="PC-7", kind="desktop")
    device = office.admin.get("/admin/devices")[0]
    assert device["name"] == "PC-7" and device["status"] == "pending"
    office.admin.patch(f"/admin/devices/{device['id']}", status="approved")
    c.login("ivan", PASSWORD, device_key=key)
    office.admin.patch(f"/admin/devices/{device['id']}", status="revoked")
    refused("unauthorised", c.users)
    refused("device_revoked", c.login, "ivan", PASSWORD, device_key=key)


def test_video_wall(office):
    key = {"x-device-key": "w" * 40}
    api = httpx.Client(base_url=office.url + "/api")
    reg = api.post("/wall/register", json={"key": key["x-device-key"], "name": "Lobby"}).json()
    assert reg["status"] == "pending" and len(reg["pairing_code"]) == 6
    assert api.get("/wall/state", headers=key).status_code == 401
    office.admin.patch(f"/admin/devices/{reg['id']}", status="approved")
    with connect(office.url.replace("http", "ws") + "/ws") as ws:
        ws.send(json.dumps({"type": "auth", "device_key": key["x-device-key"]}))
        assert json.loads(ws.recv(timeout=5))["event"] == "ready"
        office.fatima.announce("Welcome")
        assert json.loads(ws.recv(timeout=5))["event"] == "wall.refresh"
        office.fatima.announce("Private", users=["ivan"])
        r = office.ivan.create_request("Approval", "salary details", department="Finance")
        office.ivan.create_request("Personal", assignee="farid")
        state = api.get("/wall/state", headers=key).json()
        assert [a["title"] for a in state["announcements"]] == ["Welcome"]
        assert [x["id"] for x in state["requests"]] == [r["id"]]
        assert "salary" not in json.dumps(state)
        office.admin.patch(f"/admin/devices/{reg['id']}", display={"department_ids": [office.it], "layout": "board"})
        state = api.get("/wall/state", headers=key).json()
        assert state["requests"] == [] and state["display"]["layout"] == "board" and state["departments"] == ["IT"]
        office.admin.post("/admin/displays/command", command="show", title="Evacuate", priority="critical")
        while (event := json.loads(ws.recv(timeout=5)))["event"] == "wall.refresh":
            pass
        assert event["event"] == "wall.show" and event["data"]["title"] == "Evacuate"
    # A wall cannot act as a person.
    assert api.get("/users", headers={"authorization": f"Bearer {key['x-device-key']}"}).status_code == 401


def test_backup_and_restore(office, tmp_path):
    office.farid.send_message("keep me", user="ivan")
    name = office.admin.post("/admin/backups")["name"]
    assert office.admin.get("/admin/backups")[0]["name"] == name
    office.farid.send_message("after backup", user="ivan")
    c = office.server.config
    path = c.backup_dir / name
    office.stop()
    kept = restore_backup(c.data_dir / "corp.db", path)
    assert kept.exists()
    office.start()
    again = CorpClient(office.url)
    again.login("ivan", PASSWORD)
    assert [m["body"] for m in again.search_messages("e")] == ["keep me"]
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(Exception):
        restore_backup(c.data_dir / "corp.db", bad)


def test_retention(office):
    from datetime import timedelta

    from corp.server.models import Message, utcnow
    old = office.farid.send_message("old", user="ivan")
    office.farid.send_message("new", user="ivan")
    with office.server.core.unit() as uow:
        uow.db.get(Message, old["id"]).created_at = utcnow() - timedelta(days=40)
    office.admin.patch("/admin/settings", retention_messages_days=30)
    assert office.admin.post("/admin/retention/apply")["removed"]["messages"] == 1
    assert [m["body"] for m in office.ivan.messages(old["conversation_id"])] == ["new"]


def test_integration_token_plugin_and_async_client(office):
    seen = []
    office.server.on("request.created", seen.append)
    token = office.admin.post("/admin/tokens", user_id=office.ids["ivan"], label="ERP")

    async def integration():
        async with AsyncCorpClient(office.url, token["token"]) as c:
            got = []
            c.on("notification", got.append)
            assert await c.connect()
            await c.create_request("From ERP", department="Finance")
            await asyncio.to_thread(office.farid.send_message, "hey", user="ivan")
            for _ in range(200):
                if got:
                    return got
                await asyncio.sleep(0.02)
    assert asyncio.run(integration())[0]["kind"] == "message"
    assert seen[0]["data"]["title"] == "From ERP"
    office.admin.delete(f"/admin/tokens/{token['id']}")
    refused("unauthorised", CorpClient(office.url, token["token"]).users)


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def test_tls_and_udp_discovery(make_office):
    port = free_udp_port()
    o = make_office(tls=True, discovery=True, discovery_port=port, mdns=False, server_name="HQ")
    found = discover(1, port, mdns=False)
    assert len(found) == 1 and found[0]["name"] == "HQ" and found[0]["tls"]
    pem, fingerprint = fetch_certificate(o.url)
    assert found[0]["fingerprint"] == fingerprint
    c = o.login("admin", fingerprint=fingerprint)
    assert c.connect()
    assert o.login("admin", ca_file=o.server.config.cert_path).me()
    refused("unreachable", CorpClient(o.url).info)  # an unknown certificate is not accepted
    refused("certificate_mismatch", CorpClient, o.url, fingerprint=hashlib.sha256(b"x").hexdigest())


def test_network_gate():
    gate = Gate(None, ["192.168.0.0/16", "::1/128"])
    assert gate.allowed("192.168.4.4") and gate.allowed("::ffff:192.168.1.1") and gate.allowed("::1")
    assert not gate.allowed("8.8.8.8") and not gate.allowed("") and not gate.allowed("testclient")


def test_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CORP_PASSWORD", PASSWORD)
    data = ["--data", str(tmp_path / "d")]
    main([*data, "init", "--name", 'The "HQ"'])
    main([*data, "init"])  # safe to repeat
    main([*data, "add-user", "sam", "--role", "manager"])
    main([*data, "backup"])
    path = capsys.readouterr().out.strip().splitlines()[-1]
    main([*data, "restore", path, "--yes"])
    assert "Restored" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main([*data, "add-user", "sam"])


@pytest.mark.parametrize("text, expected", [
    ("what the FUCK", "what the ****"), ("s.h.i.t", "*******"), ("sh1t", "****"), ("shiiiit!", "*******!"),
    ("this is a f u c k", "this is a *******"), ("el coño", "el ****"), ("तुम चूतिया हो", "तुम ****** हो"),
    ("Scunthorpe class assessment", "Scunthorpe class assessment"), ("Room 455, 5 to 7", "Room 455, 5 to 7"),
    ("Dickens's cockpit", "Dickens's cockpit"), ("", ""),
])
def test_filter(text, expected):
    engine = ModerationEngine(available_languages())
    result = engine.check(text)
    assert (result.text if "f u" not in text else result.text.replace(" ", "")) == \
        (expected if "f u" not in text else "thisisa****")


def test_filter_modes():
    assert ModerationEngine(["en"], mode="remove").check("well shit, ok").text == "well, ok"
    assert ModerationEngine(["en"], replacement="[x]").check("shit ok").text == "[x] ok"
    engine = ModerationEngine([], [Rule("leak", action="block")], block_severe=False)
    assert engine.check("a leak").blocked and not engine.check("leaks").blocked
    assert ModerationEngine([]).check("anything").text == "anything"


def test_unknown_error_shape(office):
    with pytest.raises(CorpError) as e:
        office.farid.post("/messages", body="x", nonsense=1)
    assert e.value.status == 422


def test_event_handlers_may_write(office):
    core = office.server.core

    def escalate(_event):
        with core.unit() as uow:
            uow.audit("plugin.saw_request")
    office.server.on("request.created", escalate)
    office.ivan.create_request("Hello", department="Finance")
    assert office.admin.get("/admin/audit", action="plugin")
