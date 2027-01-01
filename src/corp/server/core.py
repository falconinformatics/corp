"""Shared server state and the unit of work every operation runs in."""
from __future__ import annotations

import logging
import threading
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Callable

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import ServerConfig
from ..constants import DEFAULT_SETTINGS
from ..moderation import ModerationEngine, Rule
from .hub import Hub
from .models import AuditLog, Base, Meta, ModerationRule, User
from .security import LoginThrottle

log = logging.getLogger("corp.server")
SCHEMA_VERSION = 1


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what} not found")


def forbidden(message: str = "You do not have permission to do this") -> ApiError:
    return ApiError(403, "forbidden", message)


def invalid(message: str) -> ApiError:
    return ApiError(422, "invalid", message)


def conflict(message: str) -> ApiError:
    return ApiError(409, "conflict", message)


def make_engine(url: str):
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _connect(dbapi, _):
        dbapi.isolation_level = None  # SQLAlchemy's BEGIN below is the only one
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=30000"):
            dbapi.execute(f"PRAGMA {pragma}")

    @event.listens_for(engine, "begin")
    def _begin(conn):
        # Writers take the lock up front; upgrading a read transaction can fail under load.
        write = conn.get_execution_options().get("corp_write")
        conn.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")

    return engine


class FairLock:
    """First come, first served. SQLite's own lock is polled, so under load a writer can starve."""

    def __init__(self):
        self._guard, self._waiting, self._held = threading.Lock(), deque(), False

    def acquire(self) -> None:
        with self._guard:
            if not self._held:
                self._held = True
                return
            turn = threading.Event()
            self._waiting.append(turn)
        turn.wait()

    def release(self) -> None:
        with self._guard:
            if self._waiting:
                self._waiting.popleft().set()  # ownership passes straight to the next writer
            else:
                self._held = False


class UnitOfWork:
    """One transaction. Events, audit hooks and socket closes go out only after it commits."""

    def __init__(self, core: "Core", db: Session, ip: str = ""):
        self.core, self.db, self.ip = core, db, ip
        self.actor: User | None = None
        self.token = None
        self._after: list[Callable[[], None]] = []
        self._settings: dict | None = None
        self._release: Callable[[], None] | None = None

    def unlock(self) -> None:
        release, self._release = self._release, None
        if release:
            release()

    @property
    def settings(self) -> dict:
        if self._settings is None:
            self._settings = self.core.read_settings(self.db)
        return self._settings

    def can(self, permission: str, user: User | None = None) -> bool:
        user = user or self.actor
        return user.role == "admin" or permission in self.settings["permissions"].get(user.role, ())

    def require(self, permission: str) -> None:
        if not self.can(permission):
            raise forbidden()

    def after_commit(self, func: Callable[[], None]) -> None:
        self._after.append(func)

    def emit(self, name: str, data: dict, **target) -> None:
        self._after.append(lambda: self.core.hub.publish(name, data, **target))

    def hook(self, name: str, data: dict) -> None:
        """Tell in-process handlers registered with CorpServer.on()."""
        self._after.append(lambda: self.core.fire(name, data))

    def audit(self, action: str, target: str = "", /, **detail) -> None:
        self.db.add(AuditLog(
            actor_id=self.actor.id if self.actor else None,
            actor_name=self.actor.username if self.actor else "system",
            action=action, target=target[:200], detail=detail, ip=self.ip))

    def restart(self) -> None:
        """Discard everything so far and begin again (used to record a refused message)."""
        self.db.rollback()
        self._after.clear()
        self.db.connection(execution_options={"corp_write": True})

    def commit(self) -> None:
        self.db.commit()
        self.unlock()  # handlers below may start transactions of their own
        pending, self._after = self._after, []
        for func in pending:
            func()


class Core:
    def __init__(self, config: ServerConfig):
        self.config = config
        config.data_dir.mkdir(parents=True, exist_ok=True)
        self.engine = make_engine(config.db_url)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        self._writer = FairLock() if self.engine.dialect.name == "sqlite" else None
        self.hub = Hub()
        self.throttle = LoginThrottle()
        self.ip_throttle = LoginThrottle(limit=40)
        self._handlers: dict[str, list[Callable]] = defaultdict(list)
        self._moderation: tuple[object, ModerationEngine] | None = None
        self._moderation_lock = threading.Lock()
        Base.metadata.create_all(self.engine)
        with self.unit(write=True) as uow:
            meta = uow.db.get(Meta, "schema")
            if meta is None:
                uow.db.add(Meta(key="schema", value={"version": SCHEMA_VERSION}))
            elif meta.value["version"] > SCHEMA_VERSION:
                raise RuntimeError("This database was created by a newer version of CORP")

    @contextmanager
    def unit(self, write: bool = True, ip: str = ""):
        with self._sessions() as db:
            uow = UnitOfWork(self, db, ip)
            if write and self._writer:
                self._writer.acquire()
                uow._release = self._writer.release
            try:
                db.connection(execution_options={"corp_write": write})
                yield uow
                uow.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                uow.unlock()

    # Settings ----------------------------------------------------------------
    @staticmethod
    def read_settings(db: Session) -> dict:
        row = db.get(Meta, "settings")
        return {**DEFAULT_SETTINGS, **(row.value if row else {})}

    @staticmethod
    def write_settings(db: Session, values: dict) -> None:
        row = db.get(Meta, "settings")
        if row:
            row.value = {**row.value, **values}
        else:
            db.add(Meta(key="settings", value=values))

    # Moderation --------------------------------------------------------------
    def moderation(self, uow: UnitOfWork) -> ModerationEngine:
        s = uow.settings
        rules = uow.db.execute(select(ModerationRule.term, ModerationRule.category, ModerationRule.action,
                                      ModerationRule.replacement).order_by(ModerationRule.id)).all()
        key = (tuple(s["moderation_languages"]), s["moderation_mode"], s["moderation_replacement"],
               s["moderation_block_severe"], tuple(tuple(r) for r in rules))
        with self._moderation_lock:
            if self._moderation is None or self._moderation[0] != key:
                self._moderation = (key, ModerationEngine(
                    key[0], [Rule(r.term, r.category, r.action, r.replacement) for r in rules if r.action != "allow"],
                    [r.term for r in rules if r.action == "allow"],
                    mode=key[1], replacement=key[2], block_severe=key[3]))
            return self._moderation[1]

    # In-process event handlers -------------------------------------------------
    def on(self, name: str, handler: Callable[[dict], None]) -> None:
        self._handlers[name].append(handler)

    def fire(self, name: str, data: dict) -> None:
        for handler in (*self._handlers.get(name, ()), *self._handlers.get("*", ())):
            try:
                handler({"event": name, "data": data})
            except Exception:
                log.exception("Event handler for %s failed", name)
