"""Background work: reminders, scheduled announcements, retention and backups."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, or_, select

from ..constants import OPEN_STATUSES
from .core import ApiError, Core
from .models import (Announcement, AuditLog, AuthToken, Message, ModerationRecord, Notification, Request, utcnow)
from .services import department_staff, notify, publish_announcement

log = logging.getLogger("corp.maintenance")
_backup_lock = threading.Lock()


def run_due(core: Core) -> None:
    """Everything that depends on the time having passed."""
    now = utcnow()
    with core.unit() as uow:
        db = uow.db
        for a in db.scalars(select(Announcement).where(
                ~Announcement.published, ~Announcement.withdrawn, Announcement.starts_at <= now)):
            publish_announcement(uow, a)
        for a in db.scalars(select(Announcement).where(
                Announcement.published, Announcement.expires_at <= now,
                Announcement.expires_at > now - timedelta(seconds=core.config.scheduler_seconds * 2))):
            uow.emit("wall.refresh", {}, walls=True)

        for r in db.scalars(select(Request).where(
                Request.status.in_(OPEN_STATUSES), Request.due_at <= now, ~Request.overdue_notified)):
            r.overdue_notified = True
            responsible = {r.assignee_id} if r.assignee_id else department_staff(uow, r.department_id)
            notify(uow, (responsible | {r.requester_id}) - {None}, "reminders", "request.overdue",
                   f"Overdue: {r.title}", f"REQ-{r.id:05d} has passed its deadline", "urgent", "request", r.id)
            uow.emit("wall.refresh", {}, walls=True)

        minutes = uow.settings["pending_reminder_minutes"]
        if minutes:
            cutoff = now - timedelta(minutes=minutes)
            for r in db.scalars(select(Request).where(
                    Request.status == "new", Request.updated_at <= cutoff,
                    or_(Request.reminded_at.is_(None), Request.reminded_at <= cutoff))):
                r.reminded_at = now
                responsible = {r.assignee_id} if r.assignee_id else department_staff(uow, r.department_id)
                notify(uow, responsible, "reminders", "request.pending", f"Waiting for a response: {r.title}",
                       f"REQ-{r.id:05d} has not been acknowledged", r.priority, "request", r.id)
        db.execute(delete(AuthToken).where(AuthToken.expires_at <= now))


def apply_retention(core: Core) -> dict:
    removed = {}
    with core.unit() as uow:
        s, now = uow.settings, utcnow()
        for name, model, column in (
                ("messages", Message, Message.created_at), ("requests", Request, Request.closed_at),
                ("notifications", Notification, Notification.created_at), ("audit", AuditLog, AuditLog.created_at),
                ("moderation", ModerationRecord, ModerationRecord.created_at)):
            days = s[f"retention_{name}_days"]
            if days:
                result = uow.db.execute(delete(model).where(column < now - timedelta(days=days))
                                        .execution_options(synchronize_session=False))
                removed[name] = result.rowcount
        if any(removed.values()):
            uow.audit("retention.applied", **removed)
    return removed


# --- Backup -----------------------------------------------------------------------
def database_file(core: Core) -> Path:
    if core.engine.dialect.name != "sqlite":
        raise ApiError(501, "unsupported", "Built-in backup covers SQLite. Use pg_dump for PostgreSQL.")
    return Path(core.engine.url.database)


def _copy(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b)


def check_backup(path: Path) -> None:
    with closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("The backup file is damaged")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"users", "messages", "requests", "meta"} <= tables:
            raise ValueError("This is not a CORP backup")


def create_backup(core: Core) -> Path:
    source = database_file(core)
    with _backup_lock:
        core.config.backup_dir.mkdir(parents=True, exist_ok=True)
        target = core.config.backup_dir / f"corp-{utcnow():%Y%m%d-%H%M%S-%f}.db"
        partial = target.with_suffix(".partial")
        _copy(source, partial)
        check_backup(partial)
        partial.replace(target)
        with core.unit(write=False) as uow:
            keep = uow.settings["backup_keep"]
        for old in list_backups(core)[max(keep, 1):]:
            old.unlink(missing_ok=True)
    return target


def list_backups(core: Core) -> list[Path]:
    return sorted(core.config.backup_dir.glob("corp-*.db"), reverse=True)


def restore_backup(database: Path, backup: Path) -> Path | None:
    """Replace the database with a backup. Returns where the previous one was kept."""
    check_backup(backup)
    kept = None
    if database.exists():
        kept = database.with_name(f"{database.stem}-before-restore-{utcnow():%Y%m%d-%H%M%S}.db")
        _copy(database, kept)
    database.parent.mkdir(parents=True, exist_ok=True)
    _copy(backup, database)
    return kept


def _backup_if_due(core: Core) -> None:
    if core.engine.dialect.name != "sqlite":
        return
    with core.unit(write=False) as uow:
        hours = uow.settings["backup_interval_hours"]
    if not hours:
        return
    latest = next(iter(list_backups(core)), None)
    if latest is None or utcnow().timestamp() - latest.stat().st_mtime >= hours * 3600:
        create_backup(core)


async def scheduler(core: Core) -> None:
    last_daily = 0.0
    loop = asyncio.get_running_loop()
    while True:
        core.hub.close_expired()
        jobs = [run_due, _backup_if_due]
        if not last_daily or loop.time() - last_daily >= 3600:
            last_daily = loop.time()
            jobs.append(apply_retention)
        for job in jobs:
            try:
                await asyncio.to_thread(job, core)
            except Exception:
                log.exception("Scheduled job %s failed", job.__name__)
        await asyncio.sleep(core.config.scheduler_seconds)
