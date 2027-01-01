"""Live WebSocket connections and event fan-out."""
from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from datetime import datetime

from .models import utcnow

log = logging.getLogger("corp.hub")
QUEUE_LIMIT = 500


@dataclass(eq=False)
class Connection:
    websocket: object
    kind: str  # desktop | wall | api | web
    ip: str
    user_id: int | None = None
    device_id: int | None = None
    token_id: int | None = None
    expires_at: datetime | None = None
    connected_at: datetime = field(default_factory=utcnow)
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(QUEUE_LIMIT))
    close_code: int | None = None
    id: int = field(default_factory=itertools.count(1).__next__)


class Hub:
    """All mutation happens on the event loop; publish/close may be called from any thread."""

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self._connections: dict[int, Connection] = {}

    def add(self, connection: Connection) -> bool:
        """Returns True when this is the user's first connection."""
        first = connection.user_id is not None and connection.user_id not in self.online_users()
        self._connections[connection.id] = connection
        return first

    def remove(self, connection: Connection) -> bool:
        """Returns True when the user has no connection left."""
        self._connections.pop(connection.id, None)
        return connection.user_id is not None and connection.user_id not in self.online_users()

    def snapshot(self) -> list[Connection]:
        return list(self._connections.values())

    def online_users(self) -> set[int]:
        return {c.user_id for c in self.snapshot() if c.user_id is not None}

    def online_devices(self) -> set[int]:
        return {c.device_id for c in self.snapshot() if c.device_id is not None}

    def _call(self, func, *args):
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(func, *args)

    def publish(self, event: str, data: dict, *, users=None, devices=None, walls=False, everyone=False):
        self._call(self._publish, event, data, users, devices, walls, everyone)

    def _publish(self, event, data, users, devices, walls, everyone):
        payload = {"event": event, "data": data}
        for c in self.snapshot():
            if ((c.user_id is not None and (everyone or (users and c.user_id in users)))
                    or (c.kind == "wall" and (walls or (devices and c.device_id in devices)))):
                try:
                    c.queue.put_nowait(payload)
                except asyncio.QueueFull:
                    # It will reconnect and resynchronise, which is better than stalling others.
                    log.warning("Dropping slow connection %s", c.id)
                    self._close(c, 1013)

    def close(self, *, user_id=None, device_id=None, token_ids=None, code=4401, keep_token=None):
        def run():
            for c in self.snapshot():
                if ((user_id is not None and c.user_id == user_id and c.token_id != keep_token)
                        or (device_id is not None and c.device_id == device_id)
                        or (token_ids and c.token_id in token_ids)):
                    self._close(c, code)
        self._call(run)

    def close_expired(self):
        now = utcnow()
        for c in self.snapshot():
            if c.expires_at and c.expires_at <= now:
                self._close(c, 4401)

    def close_all(self):
        for c in self.snapshot():
            self._close(c, 1012)

    @staticmethod
    def _close(connection: Connection, code: int):
        connection.close_code = code
        while not connection.queue.empty():
            connection.queue.get_nowait()
        connection.queue.put_nowait(None)
