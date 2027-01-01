"""Messages, requests, announcements, notifications and templates."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Query
from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import func, or_, select, update

from ..constants import OPEN_STATUSES
from .core import UnitOfWork, conflict, forbidden, invalid, not_found
from .models import (Announcement, AnnouncementRead, Conversation, Message, Notification, Receipt, Request,
                     Template, User, utcnow)
from .routing import Body, Model, Name, Routes, Short, Title, When
from .services import (Moderated, active_user, addressed_to, announcement_audience, announcement_out, change_status,
                       check_priority, comment_request, conversations_out, create_announcement, create_request,
                       department_conversation, direct_conversation, get, group_conversation, iso, mark_receipts,
                       membership_clause, message_out, notification_out, notify, office_conversation, post_message,
                       read_announcement, read_conversation, reassign, render_template, request_changed,
                       request_detail, request_out, request_visible_clause, user_brief, visible_clause,
                       visible_request, log_request)

routes = Routes()
Priority = Literal["normal", "urgent", "critical"]
Limit = Annotated[int, Query(ge=1, le=200)]
Ids = Annotated[list[int], Field(max_length=5000)]


class Templated(Model):
    """Text given directly, or a template name with values for its placeholders."""
    template: Short | None = None
    variables: dict[str, str] = Field(default_factory=dict)


# --- Conversations -------------------------------------------------------------------
class ConversationIn(Model):
    name: Name
    kind: Literal["group", "channel"] = "group"
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    member_ids: Ids = []
    is_private: bool = True
    posting: Literal["everyone", "managers", "admins"] = "everyone"
    show_on_walls: bool = False


class ConversationPatch(Model):
    name: Name | None = None
    description: Annotated[str, StringConstraints(max_length=1000)] | None = None
    member_ids: Ids | None = None
    is_private: bool | None = None
    posting: Literal["everyone", "managers", "admins"] | None = None
    show_on_walls: bool | None = None
    archived: bool | None = None


def visible_conversation(uow: UnitOfWork, conversation_id: int) -> Conversation:
    c = uow.db.scalar(select(Conversation).where(Conversation.id == conversation_id, or_(
        membership_clause(uow.actor),
        (Conversation.kind == "channel") & ~Conversation.is_private,
        Conversation.id.in_(select(Message.conversation_id).where(visible_clause(uow.actor))))))
    if not c:
        raise not_found("Conversation")
    return c


def one(uow: UnitOfWork, c: Conversation) -> dict:
    uow.db.flush()
    return conversations_out(uow, [c])[0]


@routes.get("/conversations")
def list_conversations(uow: UnitOfWork, all_channels: bool = False):
    me = uow.actor
    if all_channels and me.role == "admin":
        query = select(Conversation).where(Conversation.kind.in_(("channel", "office", "department")))
    else:
        query = select(Conversation).where(~Conversation.archived, or_(
            membership_clause(me), (Conversation.kind == "channel") & ~Conversation.is_private,
            Conversation.id.in_(select(Message.conversation_id).where(visible_clause(me)))))
    return conversations_out(uow, list(uow.db.scalars(
        query.order_by(Conversation.last_message_at.desc().nulls_last(), Conversation.id.desc()))))


@routes.post("/conversations")
def create_conversation(uow: UnitOfWork, data: ConversationIn):
    channel = data.kind == "channel"
    uow.require("channel.create" if channel else "message.group")
    if not channel and (data.show_on_walls or not data.is_private or data.posting != "everyone"):
        raise invalid("Those options are only for channels")
    moderate = Moderated(uow, "conversation")
    members = [active_user(uow, i) for i in {*data.member_ids, uow.actor.id}]
    c = Conversation(**{**data.model_dump(exclude={"member_ids"}), "name": moderate(data.name),
                        "description": moderate(data.description)}, created_by=uow.actor.id, members=members)
    uow.db.add(c)
    uow.db.flush()
    moderate.finish()
    uow.audit("conversation.created", c.name, kind=c.kind)
    uow.emit("conversation", {"id": c.id}, **({"users": {m.id for m in members}} if c.is_private else {"everyone": True}))
    return one(uow, c)


@routes.get("/conversations/{conversation_id}")
def get_conversation(uow: UnitOfWork, conversation_id: int):
    return one(uow, visible_conversation(uow, conversation_id))


@routes.patch("/conversations/{conversation_id}")
def update_conversation(uow: UnitOfWork, conversation_id: int, data: ConversationPatch):
    me = uow.actor
    c = get(uow, Conversation, conversation_id) if me.role == "admin" else visible_conversation(uow, conversation_id)
    if me.role != "admin" and c.created_by != me.id:
        raise forbidden("Only its creator or an administrator can change this")
    sent = {k: v for k, v in data.sent().items() if v is not None}
    allowed = {"group": {"name", "description", "member_ids", "archived"}, "channel": set(ConversationPatch.model_fields),
               "office": {"show_on_walls"}, "department": {"show_on_walls"}}.get(c.kind, set())
    if set(sent) - allowed:
        raise invalid(f"Not available for this conversation: {', '.join(sorted(set(sent) - allowed))}")
    affected = {u.id for u in c.members}
    if "member_ids" in sent:
        c.members = [active_user(uow, i) for i in set(sent.pop("member_ids"))]
        affected |= {u.id for u in c.members}
    moderate = Moderated(uow, "conversation")
    for name, value in sent.items():
        setattr(c, name, moderate(value) if name in ("name", "description") else value)
    moderate.finish()
    uow.audit("conversation.updated", c.name, fields=sorted(data.model_fields_set))
    uow.emit("conversation", {"id": c.id}, **({"users": affected} if c.is_private else {"everyone": True}))
    uow.emit("wall.refresh", {}, walls=True)
    return one(uow, c)


@routes.post("/conversations/{conversation_id}/join")
def join_conversation(uow: UnitOfWork, conversation_id: int):
    c = visible_conversation(uow, conversation_id)
    if c.kind != "channel" or c.is_private:
        raise forbidden("You can only join public channels")
    if uow.actor not in c.members:
        c.members.append(uow.actor)
    return one(uow, c)


@routes.post("/conversations/{conversation_id}/leave")
def leave_conversation(uow: UnitOfWork, conversation_id: int):
    c = visible_conversation(uow, conversation_id)
    if c.kind not in ("channel", "group"):
        raise invalid("You cannot leave this conversation")
    if uow.actor in c.members:
        c.members.remove(uow.actor)
    return {"ok": True}


@routes.get("/conversations/{conversation_id}/messages")
def list_messages(uow: UnitOfWork, conversation_id: int, before: int | None = None, limit: Limit = 50):
    c = visible_conversation(uow, conversation_id)
    query = select(Message).where(Message.conversation_id == c.id)
    if c.kind != "channel" or c.is_private:
        query = query.where(visible_clause(uow.actor))
    if before is not None:
        query = query.where(Message.id < before)
    rows = list(uow.db.scalars(query.order_by(Message.id.desc()).limit(limit)))[::-1]
    return with_receipts(uow, rows)


def with_receipts(uow: UnitOfWork, rows: list[Message]) -> list[dict]:
    """Adds delivered/read totals to the caller's own messages."""
    own = [m.id for m in rows if m.sender_id == uow.actor.id]
    totals = {r[0]: r[1:] for r in uow.db.execute(
        select(Receipt.message_id, func.count(), func.count(Receipt.delivered_at), func.count(Receipt.read_at))
        .where(Receipt.message_id.in_(own)).group_by(Receipt.message_id))}
    out = []
    for m in rows:
        item = message_out(m)
        if m.id in totals or m.sender_id == uow.actor.id:
            n, delivered, read = totals.get(m.id, (0, 0, 0))
            item["receipts"] = {"recipients": n, "delivered": delivered, "read": read}
        out.append(item)
    return out


@routes.post("/conversations/{conversation_id}/read")
def mark_conversation_read(uow: UnitOfWork, conversation_id: int):
    visible_conversation(uow, conversation_id)
    return {"read": read_conversation(uow, conversation_id)}


# --- Messages -------------------------------------------------------------------------
class MessageIn(Templated):
    body: Body = ""
    priority: Priority = "normal"
    conversation_id: int | None = None
    user_id: int | None = None
    department_id: int | None = None
    group_id: int | None = None
    office: bool = False
    reply_to_id: int | None = None

    @model_validator(mode="after")
    def one_target(self):
        targets = [self.conversation_id, self.user_id, self.department_id, self.group_id, self.office or None]
        if sum(t is not None for t in targets) != 1:
            raise ValueError("Give exactly one of conversation_id, user_id, department_id, group_id or office")
        return self


class BroadcastIn(Templated):
    body: Body = ""
    priority: Priority = "normal"
    user_ids: Ids = []
    department_ids: Ids = []
    group_ids: Ids = []
    office: bool = False


class ForwardIn(Model):
    conversation_id: int | None = None
    user_id: int | None = None
    department_id: int | None = None
    group_id: int | None = None
    office: bool = False


def resolve_target(uow: UnitOfWork, data) -> Conversation:
    if data.conversation_id is not None:
        return visible_conversation(uow, data.conversation_id)
    if data.user_id is not None:
        return direct_conversation(uow, data.user_id)
    if data.department_id is not None:
        return department_conversation(uow, data.department_id)
    if data.group_id is not None:
        return group_conversation(uow, data.group_id)
    if data.office:
        return office_conversation(uow)
    raise invalid("Choose who to send this to")


def body_of(uow: UnitOfWork, data) -> str:
    return render_template(uow, data.template, data.variables)[1] if data.template else data.body


@routes.post("/messages")
def send_message(uow: UnitOfWork, data: MessageIn):
    moderate = Moderated(uow, "message")
    m = post_message(uow, resolve_target(uow, data), body_of(uow, data), priority=data.priority,
                     reply_to_id=data.reply_to_id, moderate=moderate)
    return {**with_receipts(uow, [m])[0], "moderation": moderate.finish()}


@routes.post("/messages/broadcast")
def broadcast(uow: UnitOfWork, data: BroadcastIn):
    """The same text to several employees, departments and groups at once."""
    targets = [direct_conversation(uow, i) for i in dict.fromkeys(data.user_ids)]
    targets += [department_conversation(uow, i) for i in dict.fromkeys(data.department_ids)]
    targets += [group_conversation(uow, i) for i in dict.fromkeys(data.group_ids)]
    if data.office:
        targets.append(office_conversation(uow))
    if not targets:
        raise invalid("Choose who to send this to")
    moderate, body = Moderated(uow, "broadcast"), body_of(uow, data)
    # Clean once, so one bad word sent to ten people is one offence, not ten.
    clean = moderate(body)
    sent = [post_message(uow, c, clean, priority=data.priority, moderate=moderate) for c in targets]
    if moderate.terms:
        for m in sent:
            m.moderated = True
    uow.audit("message.broadcast", f"{len(sent)} conversations")
    return {"messages": [message_out(m) for m in sent], "moderation": moderate.finish()}


@routes.get("/messages/search")
def search_messages(uow: UnitOfWork, q: Annotated[str, Query(min_length=1, max_length=200)] = "",
                    conversation_id: int | None = None, sender_id: int | None = None,
                    since: When | None = None, until: When | None = None, before: int | None = None,
                    limit: Limit = 50):
    query = select(Message).where(visible_clause(uow.actor))
    if q:
        query = query.where(Message.body.icontains(q, autoescape=True))
    if conversation_id is not None:
        query = query.where(Message.conversation_id == conversation_id)
    if sender_id is not None:
        query = query.where(Message.sender_id == sender_id)
    if since is not None:
        query = query.where(Message.created_at >= since)
    if until is not None:
        query = query.where(Message.created_at <= until)
    if before is not None:
        query = query.where(Message.id < before)
    return [message_out(m) for m in uow.db.scalars(query.order_by(Message.id.desc()).limit(limit))]


@routes.get("/messages/undelivered")
def undelivered(uow: UnitOfWork, limit: Limit = 200):
    """Messages that arrived while this user was offline, oldest first."""
    rows = uow.db.scalars(select(Message).join(Receipt, Receipt.message_id == Message.id).where(
        Receipt.user_id == uow.actor.id, Receipt.delivered_at.is_(None)).order_by(Message.id).limit(limit))
    return [{**message_out(m), "conversation": {"id": m.conversation.id, "kind": m.conversation.kind,
                                                "name": m.conversation.name}} for m in rows]


class MessageIds(Model):
    message_ids: Annotated[list[int], Field(max_length=500)]


@routes.post("/messages/delivered")
def mark_delivered(uow: UnitOfWork, data: MessageIds):
    return {"delivered": mark_receipts(uow, data.message_ids, read=False)}


def visible_message(uow: UnitOfWork, message_id: int) -> Message:
    m = uow.db.scalar(select(Message).where(Message.id == message_id, visible_clause(uow.actor)))
    if not m:
        raise not_found("Message")
    return m


@routes.post("/messages/{message_id}/forward")
def forward_message(uow: UnitOfWork, message_id: int, data: ForwardIn):
    original = visible_message(uow, message_id)
    moderate = Moderated(uow, "forward")
    source = original.forwarded_from or (original.sender.full_name if original.sender else "Former employee")
    m = post_message(uow, resolve_target(uow, data), original.body, priority="normal", forwarded_from=source,
                     moderate=moderate)
    return {**with_receipts(uow, [m])[0], "moderation": moderate.finish()}


@routes.get("/messages/{message_id}/receipts")
def message_receipts(uow: UnitOfWork, message_id: int):
    m = visible_message(uow, message_id)
    if m.sender_id != uow.actor.id:
        raise forbidden("Only the sender can see who has read a message")
    return [{"user": user_brief(u), "delivered_at": iso(r.delivered_at), "read_at": iso(r.read_at)}
            for r, u in uow.db.execute(select(Receipt, User).join(User, User.id == Receipt.user_id).where(
                Receipt.message_id == m.id).order_by(User.full_name))]


# --- Requests -----------------------------------------------------------------------------
class RequestIn(Model):
    title: Title
    description: Body = ""
    priority: Priority = "normal"
    department_id: int | None = None
    assignee_id: int | None = None
    due_at: When | None = None
    show_on_walls: bool = False


class RequestPatch(Model):
    title: Title | None = None
    description: Body | None = None
    priority: Priority | None = None
    due_at: When | None = None
    show_on_walls: bool | None = None


class StatusIn(Model):
    status: Literal["acknowledged", "in_progress", "completed", "rejected", "cancelled"]
    comment: Body = ""


class AssignIn(Model):
    department_id: int | None = None
    assignee_id: int | None = None
    comment: Body = ""


class CommentIn(Model):
    text: Body


@routes.get("/requests")
def list_requests(uow: UnitOfWork, view: Literal["all", "assigned", "created", "department"] = "all",
                  status: str = "", priority: Priority | None = None, department_id: int | None = None,
                  overdue: bool = False, q: str = "", before: int | None = None, limit: Limit = 100):
    me = uow.actor
    query = select(Request).where(request_visible_clause(uow))
    if view == "assigned":
        query = query.where(Request.assignee_id == me.id)
    elif view == "created":
        query = query.where(Request.requester_id == me.id)
    elif view == "department":
        query = query.where(Request.department_id == me.department_id)
    if status:
        wanted = OPEN_STATUSES if status == "open" else status.split(",")
        query = query.where(Request.status.in_(wanted))
    if priority:
        query = query.where(Request.priority == priority)
    if department_id is not None:
        query = query.where(Request.department_id == department_id)
    if overdue:
        query = query.where(Request.status.in_(OPEN_STATUSES), Request.due_at < utcnow())
    if q:
        query = query.where(or_(Request.title.icontains(q, autoescape=True),
                                Request.description.icontains(q, autoescape=True)))
    if before is not None:
        query = query.where(Request.id < before)
    return [request_out(r) for r in uow.db.scalars(query.order_by(Request.id.desc()).limit(limit))]


@routes.post("/requests")
def new_request(uow: UnitOfWork, data: RequestIn):
    moderate = Moderated(uow, "request")
    r = create_request(uow, data, moderate)
    notice = moderate.finish()
    uow.db.flush()
    return {**request_detail(uow, r), "moderation": notice}


@routes.get("/requests/{request_id}")
def get_request(uow: UnitOfWork, request_id: int):
    return request_detail(uow, visible_request(uow, request_id))


@routes.patch("/requests/{request_id}")
def edit_request(uow: UnitOfWork, request_id: int, data: RequestPatch):
    r, sent = visible_request(uow, request_id), data.sent()
    if r.requester_id != uow.actor.id and uow.actor.role != "admin":
        raise forbidden("Only the person who made the request can edit it")
    if r.status not in OPEN_STATUSES:
        raise conflict("This request is closed")
    sent = {k: v for k, v in sent.items() if v is not None or k == "due_at"}
    if "priority" in sent:
        check_priority(uow, sent["priority"])
    if sent.get("due_at") and sent["due_at"] < utcnow():
        raise invalid("The deadline is in the past")
    moderate = Moderated(uow, "request")
    for name, value in sent.items():
        setattr(r, name, moderate(value) if name in ("title", "description") else value)
    if "due_at" in sent:
        r.overdue_notified = False
    log_request(uow, r, "edited", new=", ".join(sorted(sent)))
    notice = moderate.finish()
    request_changed(uow, r, "edited")
    return {**request_detail(uow, r), "moderation": notice}


def act(uow: UnitOfWork, request_id: int, context: str, func, *args) -> dict:
    moderate, r = Moderated(uow, context), visible_request(uow, request_id)
    func(uow, r, *args, moderate)
    notice = moderate.finish()
    uow.db.flush()
    return {**request_detail(uow, r), "moderation": notice}


@routes.post("/requests/{request_id}/status")
def set_status(uow: UnitOfWork, request_id: int, data: StatusIn):
    return act(uow, request_id, "request", change_status, data.status, data.comment)


@routes.post("/requests/{request_id}/assign")
def assign_request(uow: UnitOfWork, request_id: int, data: AssignIn):
    return act(uow, request_id, "request", reassign, data)


@routes.post("/requests/{request_id}/comments")
def add_comment(uow: UnitOfWork, request_id: int, data: CommentIn):
    return act(uow, request_id, "comment", comment_request, data.text)


# --- Announcements ---------------------------------------------------------------------------
class AnnouncementIn(Templated):
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    body: Body = ""
    priority: Priority = "normal"
    department_ids: Ids = []
    user_ids: Ids = []
    show_on_walls: bool = True
    duration: Annotated[int, Field(ge=3, le=3600)] | None = None
    starts_at: When | None = None
    expires_at: When | None = None


@routes.get("/announcements")
def list_announcements(uow: UnitOfWork, include_all: bool = False, active: bool = False, limit: Limit = 50):
    me, now = uow.actor, utcnow()
    everything = include_all and me.role == "admin"
    query = select(Announcement).order_by(Announcement.id.desc())
    if not everything:
        query = query.where(~Announcement.withdrawn, or_(Announcement.published, Announcement.author_id == me.id))
    if active:
        query = query.where(or_(Announcement.expires_at.is_(None), Announcement.expires_at > now))
    rows = []
    for a in uow.db.scalars(query.execution_options(yield_per=100)):
        if everything or a.author_id == me.id or addressed_to(a, me):
            rows.append(a)
            if len(rows) == limit:
                break
    read = set(uow.db.scalars(select(AnnouncementRead.announcement_id).where(
        AnnouncementRead.user_id == me.id, AnnouncementRead.announcement_id.in_([a.id for a in rows]))))
    return [announcement_out(a, a.id in read or a.author_id == me.id) for a in rows]


@routes.post("/announcements")
def announce(uow: UnitOfWork, data: AnnouncementIn):
    if data.template:
        title, body = render_template(uow, data.template, data.variables)
        data = data.model_copy(update={"title": data.title or title or data.template, "body": body})
    moderate = Moderated(uow, "announcement")
    a = create_announcement(uow, data, moderate)
    notice = moderate.finish()
    uow.audit("announcement.created", a.title, priority=a.priority)
    return {**announcement_out(a, True), "moderation": notice}


def own_announcement(uow: UnitOfWork, announcement_id: int) -> Announcement:
    a = get(uow, Announcement, announcement_id)
    if a.author_id != uow.actor.id and uow.actor.role != "admin":
        raise forbidden("Only its author or an administrator can do this")
    return a


@routes.post("/announcements/{announcement_id}/read")
def mark_announcement_read(uow: UnitOfWork, announcement_id: int):
    a = get(uow, Announcement, announcement_id)
    if not a.published or not addressed_to(a, uow.actor):
        raise not_found("Announcement")
    read_announcement(uow, a)
    return {"ok": True}


@routes.get("/announcements/{announcement_id}/readers")
def announcement_readers(uow: UnitOfWork, announcement_id: int):
    a = own_announcement(uow, announcement_id)
    rows = uow.db.execute(select(User, AnnouncementRead.read_at).join(
        AnnouncementRead, AnnouncementRead.user_id == User.id).where(AnnouncementRead.announcement_id == a.id))
    return {"audience": len(announcement_audience(uow, a) - {a.author_id}),
            "readers": [{"user": user_brief(u), "read_at": iso(at)} for u, at in rows]}


@routes.post("/announcements/{announcement_id}/withdraw")
def withdraw_announcement(uow: UnitOfWork, announcement_id: int):
    a = own_announcement(uow, announcement_id)
    a.withdrawn = True
    uow.audit("announcement.withdrawn", a.title)
    uow.emit("announcement.withdrawn", {"id": a.id}, users=announcement_audience(uow, a) | {a.author_id})
    uow.emit("wall.refresh", {}, walls=True)
    return {"ok": True}


# --- Notifications ------------------------------------------------------------------------------
@routes.get("/notifications")
def list_notifications(uow: UnitOfWork, unread: bool = False, before: int | None = None, limit: Limit = 50):
    mine = select(Notification).where(Notification.user_id == uow.actor.id)
    query = mine.where(Notification.read_at.is_(None)) if unread else mine
    if before is not None:
        query = query.where(Notification.id < before)
    count = uow.db.scalar(select(func.count()).select_from(Notification).where(
        Notification.user_id == uow.actor.id, Notification.read_at.is_(None)))
    return {"unread": count, "items": [notification_out(n) for n in uow.db.scalars(
        query.order_by(Notification.id.desc()).limit(limit))]}


class NotificationIds(Model):
    ids: Annotated[list[int], Field(max_length=500)] | None = None  # None: all


@routes.post("/notifications/read")
def read_notifications(uow: UnitOfWork, data: NotificationIds):
    query = update(Notification).where(Notification.user_id == uow.actor.id, Notification.read_at.is_(None))
    if data.ids is not None:
        query = query.where(Notification.id.in_(data.ids))
    return {"read": uow.db.execute(query.values(read_at=utcnow())).rowcount}


class NotifyIn(Model):
    title: Title
    body: Body = ""
    priority: Priority = "normal"
    user_ids: Ids = []
    department_ids: Ids = []


@routes.post("/notifications")
def send_notification(uow: UnitOfWork, data: NotifyIn):
    """Custom alert, for managers and integrated applications."""
    uow.require("announce.office")
    check_priority(uow, data.priority)
    if not data.user_ids and not data.department_ids:
        raise invalid("Choose who to notify")
    moderate = Moderated(uow, "notification")
    title, body = moderate(data.title), moderate(data.body)
    ids = set(data.user_ids) | set(uow.db.scalars(select(User.id).where(User.department_id.in_(data.department_ids))))
    notify(uow, ids, "announcements", "custom", title, body, data.priority)
    return {"ok": True, "moderation": moderate.finish()}


# --- Templates ----------------------------------------------------------------------------------
class TemplateIn(Model):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    title: Annotated[str, StringConstraints(max_length=200)] = ""
    body: Annotated[str, StringConstraints(min_length=1, max_length=10_000)]


def template_out(t: Template) -> dict:
    return {"id": t.id, "name": t.name, "title": t.title, "body": t.body}


@routes.get("/templates")
def list_templates(uow: UnitOfWork):
    return [template_out(t) for t in uow.db.scalars(select(Template).order_by(Template.name))]


@routes.post("/templates", admin=True)
def save_template(uow: UnitOfWork, data: TemplateIn):
    """Creates the template, or replaces the one with the same name."""
    t = uow.db.scalar(select(Template).where(Template.name == data.name)) or Template(name=data.name)
    t.title, t.body = data.title, data.body
    uow.db.add(t)
    uow.db.flush()
    uow.audit("template.saved", t.name)
    return template_out(t)


@routes.delete("/templates/{template_id}", admin=True)
def delete_template(uow: UnitOfWork, template_id: int):
    t = get(uow, Template, template_id)
    uow.db.delete(t)
    uow.audit("template.deleted", t.name)
    return {"ok": True}
