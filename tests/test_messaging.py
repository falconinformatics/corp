from datetime import datetime, timedelta

import pytest

from corp import CorpError

from conftest import wait_for


def collect(client, event):
    items = []
    client.on(event, items.append)
    return items


def refused(code, func, *args, **kwargs):
    with pytest.raises(CorpError) as e:
        func(*args, **kwargs)
    assert e.value.code == code, e.value
    return e.value


def test_direct_message_live_delivery_and_receipts(office):
    got, receipts = collect(office.ivan, "message"), collect(office.farid, "receipt")
    assert office.ivan.connect() and office.farid.connect()
    sent = office.farid.send_message("Hello Ivan", user="ivan")
    wait_for(lambda: got)
    assert got[0]["body"] == "Hello Ivan" and got[0]["sender"]["username"] == "farid"
    wait_for(lambda: any(r["state"] == "delivered" for r in receipts))
    office.ivan.mark_read(sent["conversation_id"])
    wait_for(lambda: any(r["state"] == "read" for r in receipts))
    assert office.farid.messages(sent["conversation_id"])[0]["receipts"] == {"recipients": 1, "delivered": 1, "read": 1}
    assert office.farid.message_receipts(sent["id"])[0]["read_at"]
    refused("forbidden", office.ivan.message_receipts, sent["id"])
    reply = office.ivan.send_message("Hi", conversation=sent["conversation_id"], reply_to=sent["id"])
    assert reply["reply_to"]["body"] == "Hello Ivan"


def test_private_conversations_are_private(office):
    m = office.farid.send_message("secret plan", user="ivan")
    refused("not_found", office.irene.messages, m["conversation_id"])
    refused("not_found", office.admin.messages, m["conversation_id"])
    refused("not_found", office.irene.forward_message, m["id"], user="fatima")
    refused("not_found", office.irene.send_message, "x", conversation=m["conversation_id"])
    assert office.irene.search_messages("secret") == []
    assert len(office.ivan.search_messages("SECRET")) == 1
    assert office.ivan.search_messages("%") == []
    assert len(office.ivan.search_messages("plan", since=datetime.now() - timedelta(hours=1))) == 1
    assert office.ivan.search_messages("plan", until=datetime.now() - timedelta(hours=1)) == []


def test_department_message_from_outside(office):
    m = office.ivan.send_message("Question for finance", department="Finance")
    internal = office.farid.send_message("internal finance note", department="Finance")
    assert {r["user"]["username"] for r in office.ivan.message_receipts(m["id"])} == {"fatima", "farid"}
    # The outsider sees their own message and answers to it, nothing else.
    answer = office.fatima.send_message("Here you go", department="Finance", reply_to=m["id"])
    assert [x["id"] for x in office.ivan.messages(m["conversation_id"])] == [m["id"], answer["id"]]
    assert office.ivan.search_messages("internal") == []
    refused("invalid", office.ivan.send_message, "x", department="Finance", reply_to=internal["id"])


def test_groups_channels_and_office(office):
    g = office.farid.create_group("Lunch", members=["ivan"])
    office.ivan.send_message("pizza?", conversation=g["id"])
    assert [c["unread"] for c in office.farid.conversations() if c["id"] == g["id"]] == [1]
    refused("forbidden", office.farid.create_channel, "News")
    ch = office.fatima.create_channel("News", posting="managers")
    refused("not_found", office.ivan.send_message, "x", conversation=ch["id"])
    office.ivan.post(f"/conversations/{ch['id']}/join")
    refused("forbidden", office.ivan.send_message, "x", conversation=ch["id"])
    office.fatima.send_message("Welcome", conversation=ch["id"])
    assert office.irene.messages(ch["id"])[0]["body"] == "Welcome"  # public channel
    refused("forbidden", office.ivan.send_message, "x", office=True)
    m = office.fatima.send_message("All hands", office=True)
    assert len(office.fatima.message_receipts(m["id"])) == 4


def test_team_and_broadcast_and_forward_and_templates(office):
    office.admin.post("/groups", name="Oncall", kind="list", member_ids=[office.ids["ivan"], office.ids["farid"]])
    m = office.irene.send_message("help", group="Oncall")
    assert len(office.irene.message_receipts(m["id"])) == 2
    out = office.fatima.broadcast("Server down", users=["ivan"], departments=["IT"], groups=["Oncall"])
    assert len(out["messages"]) == 3
    f = office.ivan.forward_message(m["id"], user="fatima")
    assert f["forwarded_from"] == "Irene" and f["body"] == "help"
    office.admin.save_template("meeting", "Meeting in {room}", title="Meeting")
    t = office.farid.send_message(user="ivan", template="meeting", variables={"room": "B2"})
    assert t["body"] == "Meeting in B2"
    refused("invalid", office.farid.send_message, user="ivan", template="meeting")


def test_moderation_cleans_notifies_and_blocks(office):
    m = office.farid.send_message("this is shit work", user="ivan")
    assert m["body"] == "this is **** work" and m["moderated"] and m["moderation"]["changed"]
    assert office.ivan.messages(m["conversation_id"])[0]["body"] == "this is **** work"
    assert office.farid.notifications()["items"][0]["kind"] == "moderation.cleaned"
    refused("blocked_by_moderation", office.farid.send_message, "kill yourself", user="ivan")
    assert len(office.ivan.messages(m["conversation_id"])) == 1
    records = office.admin.get("/admin/moderation/records")
    assert [r["action"] for r in records] == ["blocked", "cleaned"]
    assert records[1]["original"] == "this is shit work"
    office.admin.post("/admin/moderation/rules", term="Project Zeus", action="replace", replacement="[internal]")
    office.admin.post("/admin/moderation/rules", term="stupid", action="allow")
    m = office.farid.send_message("project  zeus is not stupid", user="ivan")
    assert m["body"] == "[internal] is not stupid"
    # Requests, comments and announcements go through the same filter.
    r = office.farid.create_request("Fix the shit printer", "fuck", department="IT")
    assert r["title"] == "Fix the **** printer" and r["description"] == "****"
    assert office.fatima.announce("Damn bullshit")["title"] == "Damn ********"


def test_repeated_offences_are_blocked(office):
    office.admin.patch("/admin/settings", moderation_repeat_limit=2)
    for _ in range(2):
        office.farid.send_message("shit", user="ivan")
    assert "repeatedly" in str(refused("blocked_by_moderation", office.farid.send_message, "shit", user="ivan"))
    office.farid.send_message("clean", user="ivan")


def test_reconnect_collects_missed_messages(make_office):
    o = make_office()
    o.add("ann")
    o.add("bob")
    ann, bob = o.login("ann"), o.login("bob")
    got, state = collect(bob, "message"), collect(bob, "connection")
    bob.connect()
    ann.send_message("one", user="bob")
    wait_for(lambda: len(got) == 1)
    o.stop()
    wait_for(lambda: state[-1]["online"] is False)
    o.start(port=o.port)
    wait_for(lambda: state[-1]["online"] or ann.send_message("two", user="bob"))
    wait_for(lambda: bob.connected, 30)
    ann.send_message("three", user="bob")
    wait_for(lambda: got[-1]["body"] == "three")
    ids = [m["id"] for m in got]
    assert len(ids) == len(set(ids)) and ids == sorted(ids)
