"""Administration: settings, devices, displays, moderation, audit, monitoring, backups."""
from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import Header, Query
from fastapi.responses import FileResponse
from pydantic import Field, StringConstraints
from sqlalchemy import func, select

from ..constants import OPEN_STATUSES, PERMISSIONS, REQUEST_STATUSES
from ..moderation import available_languages
from . import maintenance
from .core import ApiError, UnitOfWork, invalid, not_found
from .models import (Announcement, AuditLog, AuthToken, Device, Message, ModerationRecord, ModerationRule,
                     Request, User, utcnow)
from .routes_people import register_device
from .routing import Body, Model, Name, Routes, Short, Title
from .security import new_token, token_hash
from .services import device_out, get, iso, user_brief, wall_state

routes = Routes()
Limit = Annotated[int, Query(ge=1, le=500)]
Days = Annotated[int, Field(ge=0, le=36500)]


# --- Settings ------------------------------------------------------------------------
class Permissions(Model):
    manager: list[str]
    employee: list[str]


class SettingsPatch(Model):
    organisation_name: Name | None = None
    permissions: Permissions | None = None
    allow_self_registration: bool | None = None
    require_device_approval: bool | None = None
    wall_requests: Literal["off", "flagged", "department", "all"] | None = None
    moderation_enabled: bool | None = None
    moderation_languages: list[str] | None = None
    moderation_mode: Literal["mask", "remove"] | None = None
    moderation_replacement: Annotated[str, StringConstraints(min_length=1, max_length=40)] | None = None
    moderation_block_severe: bool | None = None
    moderation_repeat_limit: Annotated[int, Field(ge=0, le=1000)] | None = None
    moderation_repeat_window_minutes: Annotated[int, Field(ge=1, le=43200)] | None = None
    pending_reminder_minutes: Annotated[int, Field(ge=0, le=43200)] | None = None
    retention_messages_days: Days | None = None
    retention_requests_days: Days | None = None
    retention_notifications_days: Days | None = None
    retention_audit_days: Days | None = None
    retention_moderation_days: Days | None = None
    backup_interval_hours: Annotated[int, Field(ge=0, le=8760)] | None = None
    backup_keep: Annotated[int, Field(ge=1, le=1000)] | None = None


@routes.get("/admin/settings", admin=True)
def get_settings(uow: UnitOfWork):
    c = uow.core.config
    return {"settings": uow.settings, "languages": available_languages(),
            "permissions": [{"name": k, "description": v[0]} for k, v in PERMISSIONS.items()],
            "server": {"name": c.server_name, "host": c.host, "port": c.port, "tls": c.tls, "discovery": c.discovery,
                       "discovery_port": c.discovery_port, "mdns": c.mdns, "allowed_networks": c.allowed_networks,
                       "database": uow.core.engine.dialect.name, "config_file": str(c.data_dir.resolve() / "corp.toml")}}


@routes.patch("/admin/settings", admin=True)
def update_settings(uow: UnitOfWork, data: SettingsPatch):
    sent = {k: v for k, v in data.sent().items() if v is not None}
    for names in sent.get("permissions", {}).values():
        if set(names) - set(PERMISSIONS):
            raise invalid(f"Unknown permission: {', '.join(sorted(set(names) - set(PERMISSIONS)))}")
    if set(sent.get("moderation_languages", ())) - set(available_languages()):
        raise invalid("Unknown moderation language")
    uow.core.write_settings(uow.db, sent)
    uow.db.flush()
    uow.audit("settings.updated", ", ".join(sorted(sent)), **sent)
    uow.emit("settings", {}, everyone=True)
    uow.emit("wall.refresh", {}, walls=True)
    return uow.core.read_settings(uow.db)


# --- Overview -----------------------------------------------------------------------------
@routes.get("/admin/overview", admin=True)
def overview(uow: UnitOfWork):
    db, hub, now = uow.db, uow.core.hub, utcnow()

    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(*where))

    day = now - timedelta(days=1)
    by_status = dict(db.execute(select(Request.status, func.count()).group_by(Request.status)).all())
    since = (now - timedelta(days=13)).replace(hour=0, minute=0, second=0, microsecond=0)
    daily = {(since + timedelta(days=i)).date().isoformat(): 0 for i in range(14)}
    for day_name, n in db.execute(select(func.date(Message.created_at), func.count()).where(
            Message.created_at >= since).group_by(func.date(Message.created_at))):
        if str(day_name) in daily:
            daily[str(day_name)] = n
    names = {u.id: u for u in db.scalars(select(User).where(User.id.in_(hub.online_users())))}
    devices = {d.id: d for d in db.scalars(select(Device).where(Device.id.in_(hub.online_devices())))}
    return {
        "employees": count(User, User.status == "active"), "pending_employees": count(User, User.status == "pending"),
        "online": len(names), "devices": count(Device, Device.status == "approved"),
        "pending_devices": count(Device, Device.status == "pending"),
        "messages_24h": count(Message, Message.created_at >= day),
        "open_requests": sum(by_status.get(s, 0) for s in OPEN_STATUSES),
        "overdue_requests": count(Request, Request.status.in_(OPEN_STATUSES), Request.due_at < now),
        "active_announcements": count(Announcement, Announcement.published, ~Announcement.withdrawn,
                                      Announcement.expires_at.is_(None) | (Announcement.expires_at > now)),
        "moderation_unreviewed": count(ModerationRecord, ~ModerationRecord.reviewed),
        "requests_by_status": {s: by_status.get(s, 0) for s in REQUEST_STATUSES},
        "messages_by_day": [{"date": d, "count": n} for d, n in daily.items()],
        "connections": [{"kind": c.kind, "ip": c.ip, "user": user_brief(names.get(c.user_id)),
                         "device": devices[c.device_id].name if c.device_id in devices else None,
                         "since": iso(c.connected_at)} for c in hub.snapshot()],
    }


@routes.get("/admin/audit", admin=True)
def audit_log(uow: UnitOfWork, actor_id: int | None = None, action: str = "", before: int | None = None,
              limit: Limit = 100):
    query = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if actor_id is not None:
        query = query.where(AuditLog.actor_id == actor_id)
    if action:
        query = query.where(AuditLog.action.startswith(action, autoescape=True))
    if before is not None:
        query = query.where(AuditLog.id < before)
    return [{"id": a.id, "actor": a.actor_name, "actor_id": a.actor_id, "action": a.action, "target": a.target,
             "detail": a.detail, "ip": a.ip, "created_at": iso(a.created_at)} for a in uow.db.scalars(query)]


@routes.get("/admin/users/{user_id}/activity", admin=True)
def user_activity(uow: UnitOfWork, user_id: int):
    user = get(uow, User, user_id, "Employee")

    def count(model, column):
        return uow.db.scalar(select(func.count()).select_from(model).where(column == user.id))
    return {"user": user_brief(user), "last_seen_at": iso(user.last_seen_at),
            "messages_sent": count(Message, Message.sender_id), "requests_created": count(Request, Request.requester_id),
            "requests_assigned": count(Request, Request.assignee_id),
            "moderation_records": count(ModerationRecord, ModerationRecord.user_id),
            "log": audit_log(uow, actor_id=user.id, limit=100)}


# --- Integration tokens --------------------------------------------------------------------
class TokenIn(Model):
    user_id: int
    label: Name
    days: Annotated[int, Field(ge=1, le=3650)] | None = None


@routes.get("/admin/tokens", admin=True)
def list_tokens(uow: UnitOfWork):
    return [{"id": t.id, "label": t.label, "user": user_brief(u), "created_at": iso(t.created_at),
             "expires_at": iso(t.expires_at)} for t, u in uow.db.execute(
        select(AuthToken, User).join(User, User.id == AuthToken.user_id).where(AuthToken.kind == "integration"))]


@routes.post("/admin/tokens", admin=True)
def create_token(uow: UnitOfWork, data: TokenIn):
    """A long-lived token that lets another application act as the given account."""
    user = get(uow, User, data.user_id, "Employee")
    if user.must_change_password:
        raise invalid("This account must choose its own password before it can be used by an integration")
    token = new_token()
    row = AuthToken(token_hash=token_hash(token), user_id=user.id, label=data.label, kind="integration",
                    expires_at=utcnow() + timedelta(days=data.days) if data.days else None)
    uow.db.add(row)
    uow.db.flush()
    uow.audit("token.created", data.label, user=user.username)
    return {"id": row.id, "token": token}


@routes.delete("/admin/tokens/{token_id}", admin=True)
def revoke_token(uow: UnitOfWork, token_id: int):
    row = get(uow, AuthToken, token_id, "Token")
    if row.kind != "integration":
        raise not_found("Token")
    uow.db.delete(row)
    uow.audit("token.revoked", row.label)
    uow.after_commit(lambda: uow.core.hub.close(token_ids={token_id}))
    return {"ok": True}


# --- Devices and displays ---------------------------------------------------------------------
class DisplayIn(Model):
    layout: Literal["split", "focus", "board", "ticker"] | None = None
    theme: Literal["dark", "light"] | None = None
    duration: Annotated[int, Field(ge=3, le=3600)] | None = None
    department_ids: list[int] | None = None
    show_requests: bool | None = None
    show_ticker: bool | None = None
    show_clock: bool | None = None
    ticker_speed: Annotated[int, Field(ge=20, le=600)] | None = None
    text_scale: Annotated[float, Field(ge=0.5, le=3)] | None = None
    screen_index: Annotated[int, Field(ge=0, le=63)] | None = None
    screen_count: Annotated[int, Field(ge=1, le=64)] | None = None


class DevicePatch(Model):
    name: Name | None = None
    status: Literal["approved", "revoked"] | None = None
    display: DisplayIn | None = None


@routes.get("/admin/devices", admin=True)
def list_devices(uow: UnitOfWork):
    online = uow.core.hub.online_devices()
    return [device_out(uow, d, online) for d in uow.db.scalars(select(Device).order_by(Device.id.desc()))]


@routes.patch("/admin/devices/{device_id}", admin=True)
def update_device(uow: UnitOfWork, device_id: int, data: DevicePatch):
    d = get(uow, Device, device_id)
    if data.name:
        d.name = data.name
    if data.display:
        if d.kind != "wall":
            raise invalid("Only video walls have display settings")
        display = {**d.display, **{k: v for k, v in data.display.sent().items() if v is not None}}
        if display.get("screen_index", 0) >= display.get("screen_count", 1):
            raise invalid("The screen position must be within the number of screens")
        d.display = display
    if data.status and data.status != d.status:
        d.status = data.status
        uow.audit(f"device.{data.status}", d.name)
        if data.status == "revoked":
            uow.db.query(AuthToken).filter(AuthToken.device_id == d.id).delete()
            uow.after_commit(lambda: uow.core.hub.close(device_id=device_id))
    if data.name or data.display:
        uow.audit("device.updated", d.name)
    uow.emit("wall.refresh", {}, devices={d.id})
    return device_out(uow, d)


@routes.delete("/admin/devices/{device_id}", admin=True)
def delete_device(uow: UnitOfWork, device_id: int):
    d = get(uow, Device, device_id)
    uow.db.delete(d)
    uow.audit("device.removed", d.name)
    uow.after_commit(lambda: uow.core.hub.close(device_id=device_id))
    return {"ok": True}


class DisplayCommand(Model):
    command: Literal["identify", "reload", "show", "clear"]
    device_ids: list[int] | None = None  # None: every wall
    title: Title | None = None
    body: Body = ""
    priority: Literal["normal", "urgent", "critical"] = "normal"
    duration: Annotated[int, Field(ge=3, le=3600)] = 20


@routes.post("/admin/displays/command", admin=True)
def command_displays(uow: UnitOfWork, data: DisplayCommand):
    """Act on walls immediately: identify, reload, or put text full screen."""
    if data.command == "show" and not data.title:
        raise invalid("Enter the text to show")
    target = {"walls": True} if data.device_ids is None else {"devices": set(data.device_ids)}
    uow.emit(f"wall.{data.command}", {"title": data.title, "body": data.body, "priority": data.priority,
                                      "duration": data.duration}, **target)
    uow.audit(f"display.{data.command}", data.title or "", devices=data.device_ids)
    return {"ok": True}


class WallIn(Model):
    key: Annotated[str, StringConstraints(min_length=32, max_length=200)]
    name: Short = "Video wall"


@routes.post("/wall/register", public=True)
def register_wall(uow: UnitOfWork, data: WallIn):
    """A new display shows the returned code until an administrator approves it."""
    device = uow.db.scalar(select(Device).where(Device.key_hash == token_hash(data.key)))
    if device is None:
        pending = uow.db.scalar(select(func.count()).select_from(Device).where(
            Device.kind == "wall", Device.status == "pending"))
        if pending >= 50:
            raise ApiError(429, "too_many_pending", "Too many displays are waiting for approval")
        device = register_device(uow, data.key, data.name, "wall")
        device.pairing_code = f"{secrets.randbelow(10 ** 6):06d}"
    elif device.kind != "wall":
        raise not_found("Display")
    return {"id": device.id, "status": device.status, "pairing_code": device.pairing_code}


@routes.get("/wall/state", public=True)
def get_wall_state(uow: UnitOfWork, x_device_key: Annotated[str, Header()] = ""):
    return wall_state(uow, approved_wall(uow, x_device_key))


def approved_wall(uow: UnitOfWork, key: str) -> Device:
    device = uow.db.scalar(select(Device).where(Device.key_hash == token_hash(key), Device.kind == "wall"))
    if not device or device.status != "approved":
        raise ApiError(401, "display_not_approved", "This display is not approved")
    return device


# --- Moderation -----------------------------------------------------------------------------------
class RuleIn(Model):
    term: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    category: Short = "custom"
    action: Literal["mask", "remove", "replace", "block", "allow"] = "mask"
    replacement: Short = ""


def rule_out(r: ModerationRule) -> dict:
    return {"id": r.id, "term": r.term, "category": r.category, "action": r.action, "replacement": r.replacement}


@routes.get("/admin/moderation/rules", admin=True)
def list_rules(uow: UnitOfWork):
    return [rule_out(r) for r in uow.db.scalars(select(ModerationRule).order_by(ModerationRule.term))]


@routes.post("/admin/moderation/rules", admin=True)
def save_rule(uow: UnitOfWork, data: RuleIn):
    """Creates the rule, or replaces the one for the same term."""
    term = data.term.casefold()
    if data.action == "replace" and not data.replacement:
        raise invalid("Enter the replacement text")
    if not any(c.isalnum() for c in term):
        raise invalid("The term must contain letters or digits")
    r = uow.db.scalar(select(ModerationRule).where(ModerationRule.term == term)) or ModerationRule(term=term)
    r.category, r.action, r.replacement = data.category or "custom", data.action, data.replacement
    uow.db.add(r)
    uow.db.flush()
    uow.audit("moderation.rule_saved", term, action=data.action)
    return rule_out(r)


@routes.delete("/admin/moderation/rules/{rule_id}", admin=True)
def delete_rule(uow: UnitOfWork, rule_id: int):
    r = get(uow, ModerationRule, rule_id, "Rule")
    uow.db.delete(r)
    uow.audit("moderation.rule_deleted", r.term)
    return {"ok": True}


class TestText(Model):
    text: Body


@routes.post("/admin/moderation/test", admin=True, write=False)
def test_moderation(uow: UnitOfWork, data: TestText):
    result = uow.core.moderation(uow).check(data.text)
    return {"text": result.text, "blocked": result.blocked,
            "matches": [{"term": m.term, "category": m.category, "severe": m.severe} for m in result.matches]}


@routes.get("/admin/moderation/records", admin=True)
def list_records(uow: UnitOfWork, unreviewed: bool = False, user_id: int | None = None, before: int | None = None,
                 limit: Limit = 100):
    query = select(ModerationRecord).order_by(ModerationRecord.id.desc()).limit(limit)
    if unreviewed:
        query = query.where(~ModerationRecord.reviewed)
    if user_id is not None:
        query = query.where(ModerationRecord.user_id == user_id)
    if before is not None:
        query = query.where(ModerationRecord.id < before)
    return [{"id": r.id, "user": user_brief(r.user), "context": r.context, "original": r.original,
             "cleaned": r.cleaned, "matches": r.matches, "action": r.action, "reason": r.reason,
             "reviewed": r.reviewed, "created_at": iso(r.created_at)} for r in uow.db.scalars(query)]


@routes.post("/admin/moderation/records/{record_id}/review", admin=True)
def review_record(uow: UnitOfWork, record_id: int):
    get(uow, ModerationRecord, record_id, "Record").reviewed = True
    uow.audit("moderation.reviewed", f"record {record_id}")
    return {"ok": True}


# --- Backups and retention ----------------------------------------------------------------------------
@routes.get("/admin/backups", admin=True)
def get_backups(uow: UnitOfWork):
    return [{"name": p.name, "size": p.stat().st_size} for p in maintenance.list_backups(uow.core)]


@routes.post("/admin/backups", admin=True, write=False)
def make_backup(uow: UnitOfWork):
    core, actor_id, ip = uow.core, uow.actor.id, uow.ip
    uow.db.rollback()
    path = maintenance.create_backup(core)
    with core.unit(ip=ip) as w:
        w.actor = w.db.get(User, actor_id)
        w.audit("backup.created", path.name)
    return {"name": path.name, "size": path.stat().st_size}


@routes.get("/admin/backups/{name}", admin=True, write=True)
def download_backup(uow: UnitOfWork, name: str):
    path = next((p for p in maintenance.list_backups(uow.core) if p.name == name), None)
    if not path:
        raise not_found("Backup")
    uow.audit("backup.downloaded", name)
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@routes.post("/admin/retention/apply", admin=True, write=False)
def apply_retention_now(uow: UnitOfWork):
    core = uow.core
    uow.db.rollback()
    return {"removed": maintenance.apply_retention(core)}
