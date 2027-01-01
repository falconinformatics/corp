"""The /ws endpoint.

The client's first frame authenticates it: {"type": "auth", "token": "..."} for a person or
{"type": "auth", "device_key": "..."} for a video wall. Credentials never appear in the URL.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select

from .core import ApiError, Core
from .hub import Connection
from .models import Device, Notification, User, utcnow
from .routes_admin import approved_wall
from .routing import authenticate, client_ip
from .services import mark_receipts, user_out

log = logging.getLogger("corp.realtime")
router = APIRouter()
AUTH_TIMEOUT = 10
HEARTBEAT = 20


def _authenticate(core: Core, frame: dict, ip: str) -> tuple[Connection, dict]:
    with core.unit(ip=ip) as uow:
        if frame.get("device_key"):
            device = approved_wall(uow, str(frame["device_key"]))
            device.ip, device.last_seen_at = ip, utcnow()
            return Connection(None, "wall", ip, device_id=device.id), {"device_id": device.id}
        authenticate(uow, str(frame.get("token") or ""))
        if uow.actor.must_change_password:
            raise ApiError(403, "password_change_required", "Choose a new password first")
        device = uow.db.get(Device, uow.token.device_id) if uow.token.device_id else None
        if device:
            device.ip, device.last_seen_at = ip, utcnow()
        uow.actor.last_seen_at = utcnow()
        unread = uow.db.scalar(select(func.count()).select_from(Notification).where(
            Notification.user_id == uow.actor.id, Notification.read_at.is_(None)))
        connection = Connection(None, device.kind if device else uow.token.label or "api", ip, user_id=uow.actor.id,
                                device_id=device and device.id, token_id=uow.token.id, expires_at=uow.token.expires_at)
        if connection.kind == "wall":  # only device-key connections may receive wall events
            connection.kind = "api"
        return connection, {"user": user_out(uow, uow.actor, private=True), "unread_notifications": unread}


def _presence(core: Core, user_id: int, online: bool) -> None:
    with core.unit() as uow:
        user = uow.db.get(User, user_id)
        if user:
            user.last_seen_at = utcnow()
            data = {"user_id": user_id, "online": online, "availability": user.availability,
                    "status_text": user.status_text}
            uow.emit("presence", data, everyone=True)
            uow.hook("presence", data)


def _acknowledge(core: Core, user_id: int, ids: list[int]) -> None:
    with core.unit() as uow:
        uow.actor = uow.db.get(User, user_id)
        if uow.actor:
            mark_receipts(uow, ids, read=False)


async def _send(ws: WebSocket, connection: Connection) -> None:
    while True:
        try:
            item = await asyncio.wait_for(connection.queue.get(), HEARTBEAT)
        except asyncio.TimeoutError:
            item = {"event": "heartbeat", "data": {}}  # lets clients notice a dead link
        if item is None:
            await ws.close(connection.close_code or 1000)
            return
        try:
            await ws.send_json(item)
        except Exception as e:  # the client has gone; the handler below cleans up
            log.debug("Connection %s closed while sending: %r", connection.id, e)
            return


async def _receive(ws: WebSocket, core: Core, connection: Connection) -> None:
    while True:
        frame = await ws.receive_json()
        if not isinstance(frame, dict):
            continue
        if frame.get("type") == "ack" and connection.user_id and isinstance(frame.get("message_ids"), list):
            ids = [i for i in frame["message_ids"][:500] if isinstance(i, int)]
            await asyncio.to_thread(_acknowledge, core, connection.user_id, ids)


@router.websocket("/ws")
async def websocket(ws: WebSocket):
    core: Core = ws.app.state.core
    await ws.accept()
    try:
        frame = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT)
        if not isinstance(frame, dict) or frame.get("type") != "auth":
            raise ApiError(401, "unauthorised", "Authenticate first")
        connection, ready = await asyncio.to_thread(_authenticate, core, frame, client_ip(ws))
    except ApiError as e:
        with suppress(Exception):
            await ws.send_json({"event": "error", "data": {"code": e.code, "message": e.message}})
            await ws.close(4401)
        return
    except (asyncio.TimeoutError, ValueError, KeyError, WebSocketDisconnect):
        with suppress(Exception):
            await ws.close(4400)
        return

    connection.websocket = ws
    tasks = []
    first = core.hub.add(connection)
    try:
        await ws.send_json({"event": "ready", "data": ready})
        tasks = [asyncio.create_task(_send(ws, connection)), asyncio.create_task(_receive(ws, core, connection))]
        if first:
            await asyncio.to_thread(_presence, core, connection.user_id, True)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if error and not isinstance(error, (WebSocketDisconnect, RuntimeError, ValueError, KeyError, OSError)):
                log.error("Connection %s failed", connection.id, exc_info=error)
    except (WebSocketDisconnect, RuntimeError, OSError):
        pass
    finally:
        last = core.hub.remove(connection)
        for task in tasks:
            task.cancel()
        with suppress(Exception):
            await ws.close()
        if last:
            await asyncio.to_thread(_presence, core, connection.user_id, False)
