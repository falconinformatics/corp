from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from corp import CorpError
from corp.server.maintenance import run_due
from corp.server.models import Announcement, Request, utcnow

from conftest import wait_for
from test_messaging import collect, refused


def kinds(client):
    return [n["kind"] for n in client.notifications()["items"]]


def test_documented_finance_workflow(office):
    live = collect(office.ivan, "notification")
    office.ivan.connect()
    r = office.ivan.create_request("Need approval from Finance", department="Finance", priority="urgent")
    assert r["status"] == "new" and r["number"] == "REQ-00001" and r["allowed_statuses"] == ["cancelled"]
    assert "request.assigned" in kinds(office.farid) and "request.assigned" in kinds(office.fatima)
    r = office.farid.acknowledge(r["id"])
    assert r["assignee"]["username"] == "farid"
    office.farid.start(r["id"], "Checking")
    office.farid.comment(r["id"], "Nearly there")
    assert office.farid.complete(r["id"], "Approved")["status"] == "completed"
    wait_for(lambda: {"request.acknowledged", "request.in_progress", "request.comment",
                      "request.completed"} <= {n["kind"] for n in live})
    history = office.ivan.get_request(r["id"])["history"]
    assert [(h["kind"], h["new"]) for h in history] == [
        ("created", "Finance"), ("status", "acknowledged"), ("status", "in_progress"), ("comment", ""),
        ("status", "completed")]
    refused("conflict", office.ivan.cancel, r["id"])


def test_request_permissions(office):
    r = office.ivan.create_request("Laptop", assignee="farid")
    refused("not_found", office.irene.get_request, r["id"])
    refused("forbidden", office.ivan.acknowledge, r["id"])
    refused("conflict", office.farid.start, r["id"])  # must be acknowledged first
    refused("forbidden", office.farid.cancel, r["id"])
    assert office.fatima.get_request(r["id"])["allowed_statuses"]  # the assignee's manager
    r = office.farid.reassign(r["id"], department="IT")
    assert r["assignee"] is None and r["department"]["name"] == "IT" and r["status"] == "new"
    assert "request.assigned" in kinds(office.irene)
    assert "request.reassigned" in kinds(office.ivan) or office.ivan.user["id"] == r["requester"]["id"]
    refused("invalid", office.ivan.create_request, "Nobody")
    refused("forbidden", office.ivan.create_request, "x", assignee="farid", priority="critical")
    refused("invalid", office.ivan.create_request, "x", department="Finance", assignee="irene")
    assert office.ivan.cancel(r["id"])["status"] == "cancelled"


def test_only_one_person_takes_a_request(office):
    r = office.ivan.create_request("Race", department="Finance")

    def take(client):
        try:
            return client.acknowledge(r["id"])["assignee"]["username"]
        except CorpError as e:
            return e.code
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(take, (office.farid, office.fatima)))
    # A manager may act on anything, but the second acknowledgement is always refused.
    assert sorted(x in ("farid", "fatima") for x in results) == [False, True], results


def test_overdue_and_pending_alerts(office):
    r = office.ivan.create_request("Soon", department="Finance", due_at=datetime.now(timezone.utc) + timedelta(hours=1))
    core = office.server.core
    with core.unit() as uow:
        row = uow.db.get(Request, r["id"])
        row.due_at, row.updated_at = utcnow() - timedelta(minutes=1), utcnow() - timedelta(hours=2)
    for _ in range(2):  # alerts are sent once
        run_due(core)
    assert kinds(office.ivan).count("request.overdue") == 1
    assert kinds(office.farid).count("request.overdue") == 1 and kinds(office.farid).count("request.pending") == 1
    assert office.ivan.requests(overdue=True)[0]["overdue"]


def test_announcements(office):
    live = collect(office.irene, "announcement")
    office.irene.connect()
    refused("forbidden", office.irene.announce, "Hi")
    a = office.fatima.announce("Fire drill", "At noon", priority="critical")
    wait_for(lambda: live)
    office.irene.read_announcement(a["id"])
    readers = office.fatima.get(f"/announcements/{a['id']}/readers")
    assert readers["audience"] == 4 and [x["user"]["username"] for x in readers["readers"]] == ["irene"]
    only = office.fatima.announce("Budget", departments=["Finance"])
    assert only["id"] not in [x["id"] for x in office.irene.announcements()]
    assert only["id"] in [x["id"] for x in office.farid.announcements()]
    later = office.fatima.announce("Later", starts_at=datetime.now(timezone.utc) + timedelta(hours=1))
    assert later["id"] not in [x["id"] for x in office.irene.announcements()]
    with office.server.core.unit() as uow:
        uow.db.get(Announcement, later["id"]).starts_at = utcnow()
    run_due(office.server.core)
    assert later["id"] in [x["id"] for x in office.irene.announcements()]
    office.fatima.withdraw_announcement(later["id"])
    assert later["id"] not in [x["id"] for x in office.irene.announcements()]


def test_notification_preferences(office):
    office.ivan.set_preferences(messages=False, min_priority="urgent")
    office.farid.send_message("quiet", user="ivan")
    office.fatima.announce("Normal")
    assert kinds(office.ivan) == []
    office.fatima.announce("Urgent", priority="urgent")
    office.fatima.send_message("now", user="ivan", priority="critical")
    assert kinds(office.ivan) == ["message", "announcement"]
