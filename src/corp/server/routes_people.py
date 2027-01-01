"""Sign-in, profiles, employees, departments, teams and lists."""
from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Literal

from pydantic import Field, StringConstraints
from sqlalchemy import delete, func, or_, select

from .. import __version__
from ..constants import DEFAULT_PREFERENCES, PERMISSIONS
from .core import ApiError, UnitOfWork, conflict, forbidden, invalid
from .models import AuthToken, Department, Device, Group, User, utcnow
from .routing import Model, Name, Routes, Short
from .security import DUMMY_HASH, hash_password, new_token, token_hash, verify_password
from .services import Moderated, get, notify, user_brief, user_out

routes = Routes()
Username = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[\w.\-]{2,64}$")]
Password = Annotated[str, StringConstraints(min_length=8, max_length=200)]
Role = Literal["admin", "manager", "employee"]


@routes.get("/info", public=True)
def info(uow: UnitOfWork):
    return {"product": "CORP", "version": __version__, "name": uow.core.config.server_name,
            "organisation": uow.settings["organisation_name"],
            "self_registration": uow.settings["allow_self_registration"]}


# --- Sign-in ---------------------------------------------------------------------
class Login(Model):
    username: Short
    password: Annotated[str, StringConstraints(max_length=200)]
    device_key: Annotated[str, StringConstraints(min_length=16, max_length=200)] | None = None
    device_name: Short = ""
    kind: Literal["desktop", "api", "web"] = "api"


def register_device(uow: UnitOfWork, key: str, name: str, kind: str) -> Device:
    device = uow.db.scalar(select(Device).where(Device.key_hash == token_hash(key)))
    if device is None:
        approved = kind != "wall" and not uow.settings["require_device_approval"]
        device = Device(key_hash=token_hash(key), name=name or "Unnamed device", kind=kind,
                        status="approved" if approved else "pending")
        uow.db.add(device)
        uow.db.flush()
        uow.audit("device.registered", device.name, device_id=device.id, kind=kind)
        if not approved:
            admins = uow.db.scalars(select(User.id).where(User.role == "admin"))
            notify(uow, admins, "", "device.pending", f"New {kind} waiting for approval", device.name,
                   ref_type="device", ref_id=device.id)
    device.ip, device.last_seen_at = uow.ip, utcnow()
    return device


@routes.post("/auth/login", public=True, write=False)
def login(uow: UnitOfWork, data: Login):
    core, ip = uow.core, uow.ip
    username = data.username.lower()
    key = f"{username}|{ip}"
    if core.throttle.blocked(key) or core.ip_throttle.blocked(ip):
        raise ApiError(429, "too_many_attempts", "Too many failed attempts. Try again in a few minutes.")
    user = uow.db.scalar(select(User).where(User.username == username))
    # Hashing is slow on purpose, so it happens before the write lock is taken below.
    valid = verify_password(data.password, user.password_hash if user else DUMMY_HASH)
    user_id = user.id if user else None
    uow.db.rollback()
    with core.unit(ip=ip) as w:
        user = w.db.get(User, user_id) if user_id else None
        if not valid or not user:
            core.throttle.fail(key)
            core.ip_throttle.fail(ip)
            w.audit("login.failed", username)
            w.commit()
            raise ApiError(401, "bad_credentials", "The username or password is incorrect")
        if user.status != "active":
            raise ApiError(403, f"account_{user.status}", "This account is waiting for approval"
                           if user.status == "pending" else "This account is disabled")
        core.throttle.clear(key)
        w.actor = user
        device = None
        # Administrators are exempt so that they can always reach the approval screen.
        if data.device_key:
            device = register_device(w, data.device_key, data.device_name, data.kind)
            if device.status != "approved" and not (user.role == "admin" and device.status == "pending"):
                w.commit()
                raise ApiError(403, f"device_{device.status}", "This computer is waiting for an administrator's approval"
                               if device.status == "pending" else "This computer has been blocked")
            device.last_user_id = user.id
        elif w.settings["require_device_approval"] and user.role != "admin":
            raise ApiError(403, "device_required", "Sign in from a registered device")
        token = new_token()
        expires = utcnow() + timedelta(hours=core.config.token_hours)
        w.db.add(AuthToken(token_hash=token_hash(token), user_id=user.id, device_id=device and device.id,
                           label=data.device_name or data.kind, expires_at=expires))
        user.last_seen_at = utcnow()
        w.audit("login", user.username, kind=data.kind)
        return {"token": token, "expires_at": expires.isoformat(), "user": user_out(w, user, private=True)}


@routes.post("/auth/logout", limited=True)
def logout(uow: UnitOfWork):
    uow.db.delete(uow.token)
    uow.audit("logout", uow.actor.username)
    token_id = uow.token.id
    uow.after_commit(lambda: uow.core.hub.close(token_ids={token_id}))
    return {"ok": True}


class Registration(Model):
    username: Username
    password: Password
    full_name: Name
    employee_id: Short | None = None
    email: Short = ""
    department_id: int | None = None


@routes.get("/auth/departments", public=True)
def registration_departments(uow: UnitOfWork):
    if not uow.settings["allow_self_registration"]:
        raise forbidden("Registration is closed")
    return [{"id": d.id, "name": d.name} for d in uow.db.scalars(select(Department).order_by(Department.name))]


@routes.post("/auth/register", public=True)
def register(uow: UnitOfWork, data: Registration):
    if not uow.settings["allow_self_registration"]:
        raise forbidden("Registration is closed. Ask an administrator for an account.")
    if uow.core.ip_throttle.blocked(uow.ip):
        raise ApiError(429, "too_many_attempts", "Too many attempts. Try again later.")
    uow.core.ip_throttle.fail(uow.ip)
    user = add_user(uow, data.model_dump(), status="pending")
    admins = uow.db.scalars(select(User.id).where(User.role == "admin"))
    notify(uow, admins, "", "user.pending", "New employee waiting for approval", user.full_name,
           ref_type="user", ref_id=user.id)
    return {"ok": True, "status": "pending"}


# --- Own profile -------------------------------------------------------------------
class Preferences(Model):
    messages: bool | None = None
    requests: bool | None = None
    announcements: bool | None = None
    reminders: bool | None = None
    desktop: bool | None = None
    sound: bool | None = None
    min_priority: Literal["normal", "urgent", "critical"] | None = None


class Profile(Model):
    availability: Literal["available", "busy", "away", "dnd"] | None = None
    status_text: Annotated[str, StringConstraints(max_length=200)] | None = None
    phone: Annotated[str, StringConstraints(max_length=40)] | None = None
    preferences: Preferences | None = None


@routes.get("/me", limited=True)
def me(uow: UnitOfWork):
    permissions = sorted(PERMISSIONS) if uow.actor.role == "admin" else uow.settings["permissions"][uow.actor.role]
    return {**user_out(uow, uow.actor, private=True), "permissions": permissions}


@routes.patch("/me")
def update_me(uow: UnitOfWork, data: Profile):
    user, sent = uow.actor, {k: v for k, v in data.sent().items() if v is not None}
    moderate = Moderated(uow, "status")
    if "status_text" in sent:
        sent["status_text"] = moderate(sent["status_text"])
    preferences = {k: v for k, v in (sent.pop("preferences", None) or {}).items() if v is not None}
    if preferences:
        user.preferences = {**DEFAULT_PREFERENCES, **user.preferences, **preferences}
    for name, value in sent.items():
        setattr(user, name, value)
    moderate.finish()
    if "availability" in sent or "status_text" in sent:
        announce_presence(uow, user)
    return user_out(uow, user, private=True)


def announce_presence(uow: UnitOfWork, user: User):
    uow.emit("presence", {"user_id": user.id, "online": user.id in uow.core.hub.online_users(),
                          "availability": user.availability, "status_text": user.status_text}, everyone=True)


class PasswordChange(Model):
    current_password: str
    new_password: Password


@routes.post("/me/password", limited=True)
def change_password(uow: UnitOfWork, data: PasswordChange):
    user = uow.actor
    key = f"{user.username}|{uow.ip}"
    if uow.core.throttle.blocked(key):
        raise ApiError(429, "too_many_attempts", "Too many failed attempts. Try again in a few minutes.")
    if not verify_password(data.current_password, user.password_hash):
        uow.core.throttle.fail(key)
        raise invalid("The current password is incorrect")
    if data.new_password == data.current_password:
        raise invalid("Choose a password different from the current one")
    user.password_hash, user.must_change_password = hash_password(data.new_password), False
    end_sessions(uow, user, keep=uow.token.id)
    uow.audit("password.changed", user.username)
    return {"ok": True}


def end_sessions(uow: UnitOfWork, user: User, keep: int | None = None, integrations: bool = False):
    query = delete(AuthToken).where(AuthToken.user_id == user.id, AuthToken.id != (keep or 0))
    if not integrations:
        query = query.where(AuthToken.kind == "session")
    uow.db.execute(query)
    user_id = user.id
    uow.after_commit(lambda: uow.core.hub.close(user_id=user_id, keep_token=keep))


# --- Employees -----------------------------------------------------------------------
class NewUser(Model):
    username: Username
    password: Password
    full_name: Name
    employee_id: Short | None = None
    title: Short = ""
    email: Short = ""
    phone: Annotated[str, StringConstraints(max_length=40)] = ""
    role: Role = "employee"
    department_id: int | None = None
    must_change_password: bool = True


class UserPatch(Model):
    full_name: Name | None = None
    employee_id: Short | None = None
    title: Short | None = None
    email: Short | None = None
    phone: Annotated[str, StringConstraints(max_length=40)] | None = None
    role: Role | None = None
    status: Literal["active", "disabled"] | None = None
    department_id: int | None = None
    password: Password | None = None


def add_user(uow: UnitOfWork, values: dict, status: str = "active") -> User:
    values = {**values, "employee_id": values.get("employee_id") or None}
    password = values.pop("password")
    if uow.db.scalar(select(User.id).where(User.username == values["username"])):
        raise conflict("That username is already taken")
    if values["employee_id"] and uow.db.scalar(select(User.id).where(User.employee_id == values["employee_id"])):
        raise conflict("That employee ID is already in use")
    if values.get("department_id") is not None:
        values["department"] = get(uow, Department, values["department_id"])
    user = User(**values, password_hash=hash_password(password), status=status, preferences={})
    uow.db.add(user)
    uow.db.flush()
    uow.audit("user.created", user.username, role=user.role, status=status)
    return user


@routes.get("/users")
def list_users(uow: UnitOfWork, q: str = "", department_id: int | None = None, include_inactive: bool = False):
    query = select(User).order_by(User.full_name)
    if not (include_inactive and uow.actor.role == "admin"):
        query = query.where(User.status == "active")
    if department_id is not None:
        query = query.where(User.department_id == department_id)
    if q:
        query = query.where(or_(*(c.icontains(q, autoescape=True) for c in
                                  (User.full_name, User.username, User.employee_id, User.title))))
    online = uow.core.hub.online_users()
    return [user_out(uow, u, online=online) for u in uow.db.scalars(query)]


@routes.get("/users/{user_id}")
def get_user(uow: UnitOfWork, user_id: int):
    return user_out(uow, get(uow, User, user_id, "Employee"))


@routes.post("/users", admin=True)
def create_user(uow: UnitOfWork, data: NewUser):
    user = add_user(uow, data.model_dump())
    uow.emit("directory", {}, everyone=True)
    return user_out(uow, user)


@routes.patch("/users/{user_id}", admin=True)
def update_user(uow: UnitOfWork, user_id: int, data: UserPatch):
    user, sent = get(uow, User, user_id, "Employee"), data.sent()
    password = sent.pop("password", None)
    for name in ("full_name", "title", "email", "phone", "role", "status"):
        if name in sent and sent[name] is None:
            sent.pop(name)
    was_active_admin = user.role == "admin" and user.status == "active"
    still = sent.get("role", user.role) == "admin" and sent.get("status", user.status) == "active"
    if was_active_admin and not still and uow.db.scalar(select(func.count()).select_from(User).where(
            User.role == "admin", User.status == "active")) <= 1:
        raise conflict("This is the only administrator account")
    if "employee_id" in sent:
        sent["employee_id"] = sent["employee_id"] or None
        if sent["employee_id"] and uow.db.scalar(select(User.id).where(
                User.employee_id == sent["employee_id"], User.id != user.id)):
            raise conflict("That employee ID is already in use")
    if "department_id" in sent:
        department_id = sent.pop("department_id")
        user.department = get(uow, Department, department_id) if department_id is not None else None
    for name, value in sent.items():
        setattr(user, name, value)
    if password:
        user.password_hash, user.must_change_password = hash_password(password), True
    if password or user.status != "active":
        end_sessions(uow, user, integrations=True)
    uow.db.flush()
    uow.audit("user.updated", user.username, fields=sorted(data.model_fields_set))
    uow.emit("directory", {}, everyone=True)
    return user_out(uow, user)


# --- Departments ------------------------------------------------------------------------
class DepartmentIn(Model):
    name: Name
    description: Annotated[str, StringConstraints(max_length=1000)] = ""


def unique_name(uow: UnitOfWork, model, name: str, except_id: int = 0):
    if uow.db.scalar(select(model.id).where(func.lower(model.name) == name.lower(), model.id != except_id)):
        raise conflict(f"There is already a {model.__name__.lower()} called {name}")


@routes.get("/departments")
def list_departments(uow: UnitOfWork):
    counts = dict(uow.db.execute(select(User.department_id, func.count()).where(User.status == "active")
                                 .group_by(User.department_id)).all())
    return [{"id": d.id, "name": d.name, "description": d.description, "members": counts.get(d.id, 0)}
            for d in uow.db.scalars(select(Department).order_by(Department.name))]


@routes.post("/departments", admin=True)
def create_department(uow: UnitOfWork, data: DepartmentIn):
    unique_name(uow, Department, data.name)
    d = Department(**data.model_dump())
    uow.db.add(d)
    uow.db.flush()
    uow.audit("department.created", d.name)
    uow.emit("directory", {}, everyone=True)
    return {"id": d.id, "name": d.name, "description": d.description, "members": 0}


@routes.patch("/departments/{department_id}", admin=True)
def update_department(uow: UnitOfWork, department_id: int, data: DepartmentIn):
    from .models import Conversation
    d = get(uow, Department, department_id)
    unique_name(uow, Department, data.name, d.id)
    d.name, d.description = data.name, data.description
    if c := uow.db.scalar(select(Conversation).where(Conversation.key == f"department:{d.id}")):
        c.name = d.name
    uow.audit("department.updated", d.name)
    uow.emit("directory", {}, everyone=True)
    return {"id": d.id, "name": d.name, "description": d.description}


@routes.delete("/departments/{department_id}", admin=True)
def delete_department(uow: UnitOfWork, department_id: int):
    from ..constants import OPEN_STATUSES
    from .models import Conversation, Request
    d = get(uow, Department, department_id)
    if uow.db.scalar(select(func.count()).select_from(User).where(User.department_id == d.id)):
        raise conflict("Move this department's employees first")
    if uow.db.scalar(select(func.count()).select_from(Request).where(
            Request.department_id == d.id, Request.status.in_(OPEN_STATUSES))):
        raise conflict("This department still has open requests")
    # Keep the conversation: it is part of the communication record.
    if c := uow.db.scalar(select(Conversation).where(Conversation.key == f"department:{d.id}")):
        c.key, c.department_id, c.archived = None, None, True
        uow.db.flush()
    uow.db.delete(d)
    uow.audit("department.deleted", d.name)
    uow.emit("directory", {}, everyone=True)
    return {"ok": True}


# --- Teams and distribution lists ---------------------------------------------------------
class GroupIn(Model):
    name: Name
    kind: Literal["team", "list"] = "team"
    department_id: int | None = None
    member_ids: list[int] = Field(default_factory=list, max_length=5000)


def group_out(g: Group) -> dict:
    return {"id": g.id, "name": g.name, "kind": g.kind, "department_id": g.department_id,
            "members": [user_brief(u) for u in sorted(g.members, key=lambda u: u.full_name)]}


def fill_group(uow: UnitOfWork, g: Group, data: GroupIn):
    from .models import Conversation
    if data.department_id is not None:
        get(uow, Department, data.department_id)
    g.name, g.kind, g.department_id = data.name, data.kind, data.department_id
    g.members = list(uow.db.scalars(select(User).where(User.id.in_(data.member_ids))))
    uow.db.flush()
    if c := uow.db.scalar(select(Conversation).where(Conversation.key == f"team:{g.id}")):
        c.name = g.name
    uow.emit("directory", {}, everyone=True)


@routes.get("/groups")
def list_groups(uow: UnitOfWork):
    return [group_out(g) for g in uow.db.scalars(select(Group).order_by(Group.name))]


@routes.post("/groups", admin=True)
def create_group(uow: UnitOfWork, data: GroupIn):
    unique_name(uow, Group, data.name)
    g = Group(name=data.name)
    uow.db.add(g)
    fill_group(uow, g, data)
    uow.audit("group.created", g.name, kind=g.kind)
    return group_out(g)


@routes.patch("/groups/{group_id}", admin=True)
def update_group(uow: UnitOfWork, group_id: int, data: GroupIn):
    g = get(uow, Group, group_id)
    unique_name(uow, Group, data.name, g.id)
    fill_group(uow, g, data)
    uow.audit("group.updated", g.name)
    return group_out(g)


@routes.delete("/groups/{group_id}", admin=True)
def delete_group(uow: UnitOfWork, group_id: int):
    from .models import Conversation
    g = get(uow, Group, group_id)
    if c := uow.db.scalar(select(Conversation).where(Conversation.key == f"team:{g.id}")):
        c.key, c.group_id, c.archived = None, None, True
        uow.db.flush()
    uow.db.delete(g)
    uow.audit("group.deleted", g.name)
    uow.emit("directory", {}, everyone=True)
    return {"ok": True}
