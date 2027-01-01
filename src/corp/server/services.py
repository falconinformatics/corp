"""Business rules for messaging, requests, announcements and notifications."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..constants import (DEFAULT_DISPLAY, DEFAULT_PREFERENCES, OPEN_STATUSES, PRIORITIES, TRANSITIONS)
from .core import ApiError, UnitOfWork, conflict, forbidden, invalid, not_found
from .models import (Announcement, AnnouncementRead, Conversation, Department, Device, Group, Message,
                     ModerationRecord, Notification, Receipt, Request, RequestEvent, Template, User,
                     conversation_members, group_members, utcnow)


def iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def get(uow: UnitOfWork, model, id_, label: str | None = None):
    row = uow.db.get(model, id_) if id_ is not None else None
    if row is None:
        raise not_found(label or model.__name__)
    return row


def active_user(uow: UnitOfWork, user_id: int) -> User:
    user = get(uow, User, user_id, "Employee")
    if user.status != "active":
        raise invalid(f"{user.full_name} does not have an active account")
    return user


# --- Serialisation -----------------------------------------------------------
def user_brief(user: User | None) -> dict | None:
    return user and {"id": user.id, "username": user.username, "full_name": user.full_name}


def user_out(uow: UnitOfWork, user: User, private: bool = False, online: set | None = None) -> dict:
    online = uow.core.hub.online_users() if online is None else online
    out = {
        **user_brief(user), "employee_id": user.employee_id, "title": user.title, "email": user.email,
        "phone": user.phone, "role": user.role, "status": user.status,
        "department": user.department and {"id": user.department.id, "name": user.department.name},
        "online": user.id in online, "availability": user.availability, "status_text": user.status_text,
        "last_seen_at": iso(user.last_seen_at),
    }
    if private:
        out |= {"preferences": {**DEFAULT_PREFERENCES, **user.preferences},
                "must_change_password": user.must_change_password, "created_at": iso(user.created_at)}
    return out


def message_out(m: Message) -> dict:
    reply = m.reply_to
    return {
        "id": m.id, "conversation_id": m.conversation_id, "sender": user_brief(m.sender), "body": m.body,
        "priority": m.priority, "forwarded_from": m.forwarded_from, "moderated": m.moderated,
        "reply_to": reply and {"id": reply.id, "sender": user_brief(reply.sender), "body": reply.body[:200]},
        "created_at": iso(m.created_at),
    }


def request_out(r: Request) -> dict:
    return {
        "id": r.id, "number": f"REQ-{r.id:05d}", "title": r.title, "description": r.description,
        "priority": r.priority, "status": r.status, "requester": user_brief(r.requester),
        "assignee": user_brief(r.assignee),
        "department": r.department and {"id": r.department.id, "name": r.department.name},
        "due_at": iso(r.due_at), "overdue": bool(r.due_at and r.status in OPEN_STATUSES and r.due_at < utcnow()),
        "show_on_walls": r.show_on_walls, "created_at": iso(r.created_at), "updated_at": iso(r.updated_at),
        "closed_at": iso(r.closed_at),
    }


def announcement_out(a: Announcement, read: bool | None = None) -> dict:
    return {
        "id": a.id, "title": a.title, "body": a.body, "priority": a.priority, "author": user_brief(a.author),
        "department_ids": a.department_ids, "user_ids": a.user_ids, "show_on_walls": a.show_on_walls,
        "duration": a.duration, "starts_at": iso(a.starts_at), "expires_at": iso(a.expires_at),
        "published": a.published, "withdrawn": a.withdrawn, "created_at": iso(a.created_at), "read": read,
    }


def notification_out(n: Notification) -> dict:
    return {"id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "priority": n.priority,
            "ref_type": n.ref_type, "ref_id": n.ref_id, "created_at": iso(n.created_at), "read_at": iso(n.read_at)}


def device_out(uow: UnitOfWork, d: Device, online: set | None = None) -> dict:
    online = uow.core.hub.online_devices() if online is None else online
    last = uow.db.get(User, d.last_user_id) if d.last_user_id else None
    return {"id": d.id, "name": d.name, "kind": d.kind, "status": d.status, "pairing_code": d.pairing_code,
            "ip": d.ip, "online": d.id in online, "last_user": user_brief(last),
            "display": {**DEFAULT_DISPLAY, **d.display} if d.kind == "wall" else None,
            "created_at": iso(d.created_at), "last_seen_at": iso(d.last_seen_at)}


# --- Notifications -------------------------------------------------------------
def notify(uow: UnitOfWork, user_ids, category: str, kind: str, title: str, body: str = "",
           priority: str = "normal", ref_type: str = "", ref_id: int | None = None) -> None:
    """category is a preference name, or "" for notices that cannot be switched off."""
    ids = set(user_ids)
    if not ids:
        return
    rows = []
    for user_id, status, saved in uow.db.execute(select(User.id, User.status, User.preferences)).all():
        if user_id not in ids or status != "active":
            continue
        prefs = {**DEFAULT_PREFERENCES, **saved}
        if category and priority != "critical":
            if not prefs[category] or PRIORITIES.index(priority) < PRIORITIES.index(prefs["min_priority"]):
                continue
        rows.append(Notification(user_id=user_id, kind=kind, title=title[:300], body=body[:500],
                                 priority=priority, ref_type=ref_type, ref_id=ref_id))
    uow.db.add_all(rows)
    uow.db.flush()
    for n in rows:
        uow.emit("notification", notification_out(n), users={n.user_id})


# --- Moderation ------------------------------------------------------------------
class Moderated:
    """Cleans the text fields of one submission and remembers what changed."""

    def __init__(self, uow: UnitOfWork, context: str):
        self.uow, self.context, self.terms = uow, context, []

    def __call__(self, text: str) -> str:
        uow, s = self.uow, self.uow.settings
        if not text or not s["moderation_enabled"]:
            return text
        result = uow.core.moderation(uow).check(text)
        if not result.matches:
            return text
        actor_id = uow.actor.id
        reason = ""
        if result.blocked:
            reason = "severe"
        elif s["moderation_repeat_limit"]:
            since = utcnow() - timedelta(minutes=s["moderation_repeat_window_minutes"])
            count = uow.db.scalar(select(func.count()).select_from(ModerationRecord).where(
                ModerationRecord.user_id == actor_id, ModerationRecord.created_at >= since))
            if count >= s["moderation_repeat_limit"]:
                reason = "repeated"
        record = ModerationRecord(
            user_id=actor_id, context=self.context, original=text, cleaned="" if reason else result.text,
            matches=[{"term": m.term, "category": m.category} for m in result.matches],
            action="blocked" if reason else "cleaned", reason=reason)
        if not reason:
            uow.db.add(record)
            self.terms += [m.category for m in result.matches]
            return result.text
        # The submission is refused, but the record of it must survive.
        uow.restart()
        uow.db.add(record)
        message = ("Not sent: it contains language that is not allowed." if reason == "severe" else
                   "Not sent: prohibited language was used repeatedly. Please rephrase and try again.")
        notify(uow, [actor_id], "", "moderation.blocked", "Your text was blocked", message, "urgent")
        uow.commit()
        raise ApiError(422, "blocked_by_moderation", message)

    def finish(self) -> dict | None:
        """Tell the sender, once, that something was changed."""
        if not self.terms:
            return None
        notice = "Prohibited language was removed from your text before it was sent."
        notify(self.uow, [self.uow.actor.id], "", "moderation.cleaned", "Your text was edited", notice)
        return {"changed": True, "categories": sorted(set(self.terms)), "message": notice}


def check_priority(uow: UnitOfWork, priority: str) -> None:
    if priority == "critical" and not uow.can("priority.critical"):
        raise forbidden("You may not send critical-priority items")


def render_template(uow: UnitOfWork, name: str, variables: dict[str, str]) -> tuple[str, str]:
    template = uow.db.scalar(select(Template).where(Template.name == name))
    if not template:
        raise not_found(f"Template {name!r}")

    def fill(text: str) -> str:
        def value(match):
            if match[1] not in variables:
                raise invalid(f"Template {name!r} needs a value for {match[1]!r}")
            return str(variables[match[1]])
        return re.sub(r"\{(\w+)\}", value, text)
    return fill(template.title), fill(template.body)


# --- Conversations ------------------------------------------------------------------
def member_ids(uow: UnitOfWork, c: Conversation) -> set[int]:
    query = select(User.id).where(User.status == "active")
    if c.kind == "department":
        query = query.where(User.department_id == c.department_id)
    elif c.kind == "team":
        query = query.join(group_members).where(group_members.c.group_id == c.group_id)
    elif c.kind != "office":
        query = query.join(conversation_members).where(conversation_members.c.conversation_id == c.id)
    return set(uow.db.scalars(query))


def membership_clause(user: User):
    """SQL condition: user belongs to the conversation now."""
    return or_(
        Conversation.kind == "office",
        and_(Conversation.kind == "department", Conversation.department_id == user.department_id),
        and_(Conversation.kind == "team", Conversation.group_id.in_(
            select(group_members.c.group_id).where(group_members.c.user_id == user.id))),
        Conversation.id.in_(select(conversation_members.c.conversation_id).where(
            conversation_members.c.user_id == user.id)),
    )


def visible_clause(user: User):
    """SQL condition on Message: sent by, delivered to, or in a conversation of, this user.

    Someone outside a department can write to it and see the answers addressed to them,
    without seeing the rest of that department's conversation.
    """
    return or_(
        Message.sender_id == user.id,
        exists().where(Receipt.message_id == Message.id, Receipt.user_id == user.id),
        Message.conversation_id.in_(select(Conversation.id).where(membership_clause(user))),
    )


def shared_conversation(uow: UnitOfWork, key: str, **values) -> Conversation:
    """The single conversation for a pair, department, team or the office."""
    found = uow.db.scalar(select(Conversation).where(Conversation.key == key))
    if found:
        return found
    try:
        with uow.db.begin_nested():
            c = Conversation(key=key, **values)
            uow.db.add(c)
        return c
    except IntegrityError:  # created concurrently
        return uow.db.scalar(select(Conversation).where(Conversation.key == key))


def direct_conversation(uow: UnitOfWork, other_id: int) -> Conversation:
    if other_id == uow.actor.id:
        raise invalid("You cannot message yourself")
    other = active_user(uow, other_id)
    a, b = sorted((uow.actor.id, other.id))
    return shared_conversation(uow, f"direct:{a}:{b}", kind="direct", members=[uow.actor, other])


def department_conversation(uow: UnitOfWork, department_id: int) -> Conversation:
    d = get(uow, Department, department_id)
    return shared_conversation(uow, f"department:{d.id}", kind="department", department_id=d.id, name=d.name)


def group_conversation(uow: UnitOfWork, group_id: int) -> Conversation:
    g = get(uow, Group, group_id)
    return shared_conversation(uow, f"team:{g.id}", kind="team", group_id=g.id, name=g.name)


def office_conversation(uow: UnitOfWork) -> Conversation:
    return shared_conversation(uow, "office", kind="office", name="Everyone", is_private=False)


def check_can_post(uow: UnitOfWork, c: Conversation, members: set[int]) -> None:
    me = uow.actor
    if c.archived:
        raise invalid("This conversation is archived")
    if c.kind == "department":
        uow.require("message.department" if me.department_id == c.department_id else "message.any_department")
    elif c.kind == "office":
        uow.require("message.office")
    elif c.kind == "team":
        uow.require("message.group")
    elif me.id not in members:
        raise not_found("Conversation")
    elif c.kind == "direct":
        uow.require("message.direct")
        if len(members) < 2:
            raise invalid("This person no longer has an active account")
    elif (c.posting == "managers" and me.role == "employee") or (c.posting == "admins" and me.role != "admin"):
        raise forbidden(f"Only {c.posting} can post here")


def post_message(uow: UnitOfWork, c: Conversation, body: str, *, priority="normal", reply_to_id=None,
                 forwarded_from="", moderate: Moderated) -> Message:
    members = member_ids(uow, c)
    check_can_post(uow, c, members)
    check_priority(uow, priority)
    me = uow.actor
    recipients = set(members)
    if reply_to_id is not None:
        original = uow.db.scalar(select(Message).where(Message.id == reply_to_id, visible_clause(me)))
        if not original or original.conversation_id != c.id:
            raise invalid("The message being replied to is not in this conversation")
        if original.sender and original.sender.status == "active":
            recipients.add(original.sender_id)
    recipients.discard(me.id)
    before = len(moderate.terms)
    body = moderate(body)
    if not body.strip():
        raise invalid("The message is empty")
    now = utcnow()
    m = Message(conversation_id=c.id, sender=me, body=body, priority=priority, reply_to_id=reply_to_id,
                forwarded_from=forwarded_from, moderated=len(moderate.terms) > before, created_at=now)
    c.last_message_at = now
    uow.db.add(m)
    uow.db.flush()
    uow.db.add_all(Receipt(message_id=m.id, user_id=u) for u in recipients)
    data = {**message_out(m), "conversation": {"id": c.id, "kind": c.kind, "name": c.name}}
    uow.emit("message", data, users=recipients | {me.id})
    uow.hook("message.created", data)
    where = "" if c.kind == "direct" else f" in {c.name or 'a group'}"
    notify(uow, recipients, "messages", "message", f"{me.full_name}{where}", body, priority, "conversation", c.id)
    if c.show_on_walls:
        uow.emit("wall.refresh", {}, walls=True)
    return m


def conversations_out(uow: UnitOfWork, rows: list[Conversation]) -> list[dict]:
    me, ids = uow.actor, [c.id for c in rows]
    db = uow.db
    unread = dict(db.execute(
        select(Message.conversation_id, func.count()).join(Receipt, Receipt.message_id == Message.id)
        .where(Receipt.user_id == me.id, Receipt.read_at.is_(None), Message.conversation_id.in_(ids))
        .group_by(Message.conversation_id)).all())
    last_ids = select(func.max(Message.id)).where(Message.conversation_id.in_(ids), visible_clause(me)) \
        .group_by(Message.conversation_id)
    last = {m.conversation_id: m for m in db.scalars(select(Message).where(Message.id.in_(last_ids)))}
    people: dict[int, list[User]] = {}
    for cid, user in db.execute(select(conversation_members.c.conversation_id, User).join(
            User, User.id == conversation_members.c.user_id).where(conversation_members.c.conversation_id.in_(ids))):
        people.setdefault(cid, []).append(user)
    mine = set(db.scalars(select(Conversation.id).where(Conversation.id.in_(ids), membership_clause(me))))
    out = []
    for c in rows:
        members = people.get(c.id, [])
        others = [u for u in members if u.id != me.id]
        name = c.name or ", ".join(u.full_name for u in others) or "Conversation"
        out.append({
            "id": c.id, "kind": c.kind, "name": name, "description": c.description, "is_private": c.is_private,
            "posting": c.posting, "show_on_walls": c.show_on_walls, "archived": c.archived,
            "department_id": c.department_id, "group_id": c.group_id, "created_by": c.created_by,
            "members": [user_brief(u) for u in members], "is_member": c.id in mine, "unread": unread.get(c.id, 0),
            "last_message": message_out(last[c.id]) if c.id in last else None,
            "last_message_at": iso(c.last_message_at),
        })
    return out


def mark_receipts(uow: UnitOfWork, message_ids: list[int], read: bool) -> int:
    """Record delivery or reading, and tell each sender."""
    now, me = utcnow(), uow.actor.id
    column = Receipt.read_at if read else Receipt.delivered_at
    rows = uow.db.execute(select(Receipt, Message.sender_id, Message.conversation_id)
                          .join(Message, Message.id == Receipt.message_id)
                          .where(Receipt.user_id == me, Receipt.message_id.in_(message_ids), column.is_(None))).all()
    changed: dict[tuple, list[int]] = {}
    for receipt, sender, conversation in rows:
        receipt.delivered_at = receipt.delivered_at or now
        if read:
            receipt.read_at = now
        changed.setdefault((sender, conversation), []).append(receipt.message_id)
    for (sender, conversation), ids in changed.items():
        uow.emit("receipt", {"conversation_id": conversation, "message_ids": ids, "user_id": me,
                             "state": "read" if read else "delivered", "at": iso(now)}, users={sender})
    return len(rows)


def read_conversation(uow: UnitOfWork, conversation_id: int) -> int:
    ids = list(uow.db.scalars(select(Message.id).join(Receipt, Receipt.message_id == Message.id).where(
        Message.conversation_id == conversation_id, Receipt.user_id == uow.actor.id, Receipt.read_at.is_(None))))
    count = mark_receipts(uow, ids, read=True)
    clear_notifications(uow, "conversation", conversation_id)
    uow.emit("conversation.read", {"conversation_id": conversation_id}, users={uow.actor.id})
    return count


def clear_notifications(uow: UnitOfWork, ref_type: str, ref_id: int) -> None:
    uow.db.execute(update(Notification).where(
        Notification.user_id == uow.actor.id, Notification.ref_type == ref_type, Notification.ref_id == ref_id,
        Notification.read_at.is_(None)).values(read_at=utcnow()))


# --- Requests -----------------------------------------------------------------------
def department_staff(uow: UnitOfWork, department_id: int | None) -> set[int]:
    if department_id is None:
        return set()
    return set(uow.db.scalars(select(User.id).where(User.department_id == department_id, User.status == "active")))


def manages(uow: UnitOfWork, r: Request) -> bool:
    me = uow.actor
    if me.role == "admin":
        return True
    departments = {r.department_id, r.assignee.department_id if r.assignee else None} - {None}
    return me.department_id in departments and uow.can("request.manage_department")


def handles(uow: UnitOfWork, r: Request) -> bool:
    """Assignee, a colleague when nobody has taken a department request yet, or a manager."""
    me = uow.actor
    if r.assignee_id is not None:
        return r.assignee_id == me.id or manages(uow, r)
    return (r.department_id is not None and r.department_id == me.department_id) or manages(uow, r)


def request_visible_clause(uow: UnitOfWork):
    me = uow.actor
    if me.role == "admin":
        return Request.id.is_not(None)
    options = [Request.requester_id == me.id, Request.assignee_id == me.id,
               Request.id.in_(select(RequestEvent.request_id).where(RequestEvent.actor_id == me.id))]
    if me.department_id is not None:
        options.append(Request.department_id == me.department_id)
        if uow.can("request.manage_department"):
            options.append(Request.assignee_id.in_(select(User.id).where(User.department_id == me.department_id)))
    return or_(*options)


def visible_request(uow: UnitOfWork, request_id: int) -> Request:
    r = uow.db.scalar(select(Request).where(Request.id == request_id, request_visible_clause(uow)))
    if not r:
        raise not_found("Request")
    return r


def request_detail(uow: UnitOfWork, r: Request) -> dict:
    events = uow.db.scalars(select(RequestEvent).where(RequestEvent.request_id == r.id).order_by(RequestEvent.id))
    allowed = []
    if r.status in OPEN_STATUSES:
        if handles(uow, r):
            allowed = [s for s in TRANSITIONS[r.status] if s != "cancelled"]
        if r.requester_id == uow.actor.id or uow.actor.role == "admin":
            allowed.append("cancelled")
    return {**request_out(r), "allowed_statuses": allowed,
            "can_reassign": r.status in OPEN_STATUSES and (handles(uow, r) or r.requester_id == uow.actor.id),
            "history": [{"id": e.id, "kind": e.kind, "actor": user_brief(e.actor), "old": e.old, "new": e.new,
                         "text": e.text, "created_at": iso(e.created_at)} for e in events]}


def request_changed(uow: UnitOfWork, r: Request, event: str) -> None:
    uow.db.flush()
    watchers = {r.requester_id, r.assignee_id} | department_staff(uow, r.department_id)
    data = request_out(r)
    uow.emit("request", {"change": event, "request": data}, users=watchers - {None})
    uow.emit("wall.refresh", {}, walls=True)
    uow.hook(f"request.{event}", data)


def log_request(uow: UnitOfWork, r: Request, kind: str, old="", new="", text="") -> None:
    r.updated_at = utcnow()
    uow.db.add(RequestEvent(request_id=r.id, actor_id=uow.actor.id if uow.actor else None, kind=kind,
                            old=old[:200], new=new[:200], text=text))


def target_name(r: Request) -> str:
    return " / ".join(x for x in (r.department and r.department.name, r.assignee and r.assignee.full_name) if x)


def notify_assigned(uow: UnitOfWork, r: Request) -> None:
    ids = {r.assignee_id} if r.assignee_id else department_staff(uow, r.department_id)
    who = r.requester.full_name if r.requester else "Someone"
    notify(uow, ids - {uow.actor.id}, "requests", "request.assigned", f"New request: {r.title}",
           f"REQ-{r.id:05d} from {who}", r.priority, "request", r.id)


def set_assignment(uow: UnitOfWork, r: Request, department_id: int | None, assignee_id: int | None) -> None:
    if department_id is None and assignee_id is None:
        raise invalid("Choose an employee or a department for this request")
    department = get(uow, Department, department_id) if department_id is not None else None
    assignee = active_user(uow, assignee_id) if assignee_id is not None else None
    if department and assignee and assignee.department_id != department.id:
        raise invalid(f"{assignee.full_name} is not in {department.name}")
    r.department, r.assignee = department, assignee


def create_request(uow: UnitOfWork, data, moderate: Moderated) -> Request:
    uow.require("request.create")
    check_priority(uow, data.priority)
    if data.due_at and data.due_at < utcnow():
        raise invalid("The deadline is in the past")
    title, description = moderate(data.title), moderate(data.description)
    if not title.strip():
        raise invalid("The title is empty")
    r = Request(title=title, description=description, priority=data.priority, requester=uow.actor,
                due_at=data.due_at, show_on_walls=data.show_on_walls)
    set_assignment(uow, r, data.department_id, data.assignee_id)
    uow.db.add(r)
    uow.db.flush()
    log_request(uow, r, "created", new=target_name(r))
    notify_assigned(uow, r)
    request_changed(uow, r, "created")
    return r


def change_status(uow: UnitOfWork, r: Request, status: str, comment: str, moderate: Moderated) -> None:
    me, old = uow.actor, r.status
    if status not in TRANSITIONS[old]:
        raise conflict(f"A request that is {old.replace('_', ' ')} cannot become {status.replace('_', ' ')}")
    if status == "cancelled":
        if r.requester_id != me.id and me.role != "admin":
            raise forbidden("Only the person who made the request can cancel it")
    elif not handles(uow, r):
        raise forbidden("This request is not assigned to you")
    comment = moderate(comment)
    now = utcnow()
    values = {"status": status, "updated_at": now}
    if status not in OPEN_STATUSES:
        values["closed_at"] = now
    if r.assignee_id is None and status != "cancelled" and me.department_id == r.department_id:
        values["assignee_id"] = me.id  # acknowledging a department request takes it on
    # Conditional update: when two people act at once only the first succeeds.
    done = uow.db.execute(update(Request).where(Request.id == r.id, Request.status == old).values(**values)
                          .execution_options(synchronize_session=False))
    if done.rowcount != 1:
        raise conflict("Someone else has just updated this request")
    uow.db.refresh(r)
    log_request(uow, r, "status", old, status, comment)
    label = {"acknowledged": "was acknowledged", "in_progress": "is in progress", "completed": "was completed",
             "rejected": "was rejected", "cancelled": "was cancelled"}[status]
    watchers = {r.requester_id, r.assignee_id}
    if status == "cancelled" and r.assignee_id is None:
        watchers |= department_staff(uow, r.department_id)
    notify(uow, watchers - {me.id, None}, "requests", f"request.{status}", f"{r.title} {label}",
           f"REQ-{r.id:05d} by {me.full_name}" + (f": {comment}" if comment else ""), r.priority, "request", r.id)
    request_changed(uow, r, status)


def reassign(uow: UnitOfWork, r: Request, data, moderate: Moderated) -> None:
    if r.status not in OPEN_STATUSES:
        raise conflict("This request is closed")
    if not handles(uow, r) and r.requester_id != uow.actor.id:
        raise forbidden("You cannot reassign this request")
    old, previous, comment = target_name(r), r.assignee_id, moderate(data.comment)
    set_assignment(uow, r, data.department_id, data.assignee_id)
    r.status, r.reminded_at = "new", None
    uow.db.flush()
    log_request(uow, r, "assigned", old, target_name(r), comment)
    notify_assigned(uow, r)
    notify(uow, {r.requester_id, previous} - {uow.actor.id, r.assignee_id, None}, "requests", "request.reassigned",
           f"{r.title} was reassigned", f"Now with {target_name(r)}", r.priority, "request", r.id)
    request_changed(uow, r, "reassigned")


def comment_request(uow: UnitOfWork, r: Request, text: str, moderate: Moderated) -> None:
    text = moderate(text)
    if not text.strip():
        raise invalid("The comment is empty")
    log_request(uow, r, "comment", text=text)
    watchers = {r.requester_id, r.assignee_id} if r.assignee_id else \
        {r.requester_id} | department_staff(uow, r.department_id)
    notify(uow, watchers - {uow.actor.id, None}, "requests", "request.comment", f"Comment on {r.title}",
           f"{uow.actor.full_name}: {text}", r.priority, "request", r.id)
    request_changed(uow, r, "commented")


# --- Announcements --------------------------------------------------------------------
def announcement_audience(uow: UnitOfWork, a: Announcement) -> set[int]:
    query = select(User.id).where(User.status == "active")
    if a.department_ids or a.user_ids:
        query = query.where(or_(User.department_id.in_(a.department_ids), User.id.in_(a.user_ids)))
    return set(uow.db.scalars(query))


def addressed_to(a: Announcement, user: User) -> bool:
    return (not a.department_ids and not a.user_ids) or user.department_id in a.department_ids \
        or user.id in a.user_ids


def create_announcement(uow: UnitOfWork, data, moderate: Moderated) -> Announcement:
    me = uow.actor
    own_only = data.department_ids and not data.user_ids and set(data.department_ids) == {me.department_id}
    uow.require("announce.department" if own_only and not uow.can("announce.office") else "announce.office")
    check_priority(uow, data.priority)
    for d in data.department_ids:
        get(uow, Department, d)
    for u in data.user_ids:
        active_user(uow, u)
    now = utcnow()
    starts = max(data.starts_at or now, now)
    if data.expires_at and data.expires_at <= starts:
        raise invalid("The expiry must be after the start")
    title, body = moderate(data.title), moderate(data.body)
    if not title.strip():
        raise invalid("The title is empty")
    a = Announcement(
        title=title, body=body, priority=data.priority, author=me, department_ids=data.department_ids,
        user_ids=data.user_ids, duration=data.duration, starts_at=starts, expires_at=data.expires_at,
        # Something addressed only to named people never goes on a shared screen.
        show_on_walls=data.show_on_walls and not (data.user_ids and not data.department_ids))
    uow.db.add(a)
    uow.db.flush()
    if starts <= now:
        publish_announcement(uow, a)
    return a


def publish_announcement(uow: UnitOfWork, a: Announcement) -> None:
    a.published = True
    audience = announcement_audience(uow, a)
    data = announcement_out(a)
    uow.emit("announcement", data, users=audience | {a.author_id})
    notify(uow, audience - {a.author_id}, "announcements", "announcement", a.title, a.body, a.priority,
           "announcement", a.id)
    uow.emit("wall.refresh", {}, walls=True)
    uow.hook("announcement.published", data)


def read_announcement(uow: UnitOfWork, a: Announcement) -> None:
    if not uow.db.get(AnnouncementRead, (a.id, uow.actor.id)):
        uow.db.add(AnnouncementRead(announcement_id=a.id, user_id=uow.actor.id))
    clear_notifications(uow, "announcement", a.id)


# --- Video walls -----------------------------------------------------------------------
def wall_state(uow: UnitOfWork, device: Device) -> dict:
    display = {**DEFAULT_DISPLAY, **device.display}
    now, db = utcnow(), uow.db
    only = set(display["department_ids"])
    announcements = [
        announcement_out(a) for a in db.scalars(select(Announcement).where(
            Announcement.published, ~Announcement.withdrawn, Announcement.show_on_walls,
            or_(Announcement.expires_at.is_(None), Announcement.expires_at > now),
            # Without an expiry an announcement leaves the walls after a day.
            or_(Announcement.expires_at.is_not(None), Announcement.starts_at > now - timedelta(days=1)))
            .order_by(Announcement.id.desc()).limit(50))
        if not only or not a.department_ids or only & set(a.department_ids)]
    for a in announcements:
        a.pop("user_ids")
    announcements.sort(key=lambda a: -PRIORITIES.index(a["priority"]))
    requests, mode = [], uow.settings["wall_requests"]
    if display["show_requests"] and mode != "off":
        query = select(Request).where(Request.status.in_(OPEN_STATUSES))
        if mode == "flagged":
            query = query.where(Request.show_on_walls)
        elif mode == "department":
            query = query.where(or_(Request.show_on_walls, Request.department_id.is_not(None)))
        if only:
            query = query.where(Request.department_id.in_(only))
        # Shared screens get the headline only, never the description or comments.
        requests = [{k: v for k, v in request_out(r).items() if k not in ("description", "history")}
                    for r in db.scalars(query.order_by(Request.id.desc()).limit(40))]
        requests.sort(key=lambda r: (-PRIORITIES.index(r["priority"]), not r["overdue"]))
    messages = [
        {"id": m.id, "body": m.body, "sender": user_brief(m.sender), "channel": m.conversation.name,
         "priority": m.priority}
        for m in db.scalars(select(Message).join(Conversation).where(
            Conversation.show_on_walls, ~Conversation.archived, Message.created_at > now - timedelta(hours=12))
            .order_by(Message.id.desc()).limit(10))]
    departments = [d.name for d in db.scalars(select(Department).where(Department.id.in_(only)))]
    return {"device": {"id": device.id, "name": device.name}, "display": display,
            "organisation": uow.settings["organisation_name"], "departments": departments,
            "announcements": announcements, "requests": requests, "messages": messages, "now": iso(now)}
