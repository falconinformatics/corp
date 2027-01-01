"""The central CORP server."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from importlib import import_module
from importlib.metadata import entry_points
from pathlib import Path
from typing import Callable

import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import __version__
from ..config import ServerConfig
from ..discovery import Advertiser
from . import realtime, routes_admin, routes_comms, routes_people
from .core import ApiError, Core
from .maintenance import scheduler
from .models import User
from .security import certificate_fingerprint, generate_certificate

log = logging.getLogger("corp.server")
WEB = Path(__file__).parent.parent / "web"
CSP = ("default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class Gate:
    """Refuses addresses outside the allowed networks and adds security headers."""

    def __init__(self, app, networks: list[str]):
        self.app = app
        self.networks = [ipaddress.ip_network(n, strict=False) for n in networks]

    def allowed(self, host: str) -> bool:
        if not self.networks:
            return True
        try:
            address = ipaddress.ip_address(host.split("%")[0])
        except ValueError:
            return False
        address = getattr(address, "ipv4_mapped", None) or address
        return any(address.version == n.version and address in n for n in self.networks)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if not self.allowed((scope.get("client") or ("",))[0]):
            if scope["type"] == "websocket":
                await receive()
                return await send({"type": "websocket.close", "code": 1008})
            response = JSONResponse({"error": {"code": "network_not_allowed",
                                               "message": "This network is not authorised"}}, 403)
            return await response(scope, receive, send)

        async def secured(message):
            if message["type"] == "http.response.start":
                docs = scope["path"] in ("/docs", "/openapi.json")
                message["headers"] = [*message["headers"], (b"x-content-type-options", b"nosniff"),
                                      (b"referrer-policy", b"no-referrer"), (b"cache-control", b"no-cache"),
                                      *([] if docs else [(b"content-security-policy", CSP.encode())])]
            await send(message)
        await self.app(scope, receive, secured if scope["type"] == "http" else send)


class CorpServer:
    """A configured server. `.app` is the ASGI application; `.run()` serves it.

    Extend it from a plugin - a function taking this object, listed under `plugins` in
    corp.toml or published as a `corp.plugins` entry point - using `on()` for events and
    `app.include_router()` for extra HTTP endpoints.
    """

    def __init__(self, config: ServerConfig | None = None, **overrides):
        self.config = config or ServerConfig(**overrides)
        self.core = Core(self.config)
        self.app = self._build()
        self._load_plugins()

    def on(self, event: str, handler: Callable[[dict], None] | None = None):
        """Call handler({"event", "data"}) after an event commits; "*" receives all.

        Events: message.created, announcement.published, presence and request.<change>, where
        change is created, edited, commented, reassigned or a status. Usable as a decorator.
        """
        if handler is None:
            return lambda f: (self.core.on(event, f), f)[1]
        self.core.on(event, handler)
        return handler

    def add_user(self, username: str, password: str, full_name: str = "", **values) -> int:
        """Create an account directly, for provisioning scripts."""
        with self.core.unit() as uow:
            data = routes_people.NewUser(username=username, password=password, full_name=full_name or username,
                                         **{"must_change_password": False, **values})
            return routes_people.add_user(uow, data.model_dump()).id

    def has_admin(self) -> bool:
        with self.core.unit(write=False) as uow:
            return uow.db.scalar(select(User.id).where(User.role == "admin", User.status == "active")) is not None

    def prepare_tls(self) -> None:
        c = self.config
        if c.tls and not c.cert_path.exists():
            if c.tls_cert:
                raise FileNotFoundError(f"TLS certificate not found: {c.cert_path}")
            generate_certificate(c.cert_path, c.key_path)

    def _load_plugins(self) -> None:
        for path in self.config.plugins:
            module, _, name = path.partition(":")
            getattr(import_module(module), name or "setup")(self)
        for entry in entry_points(group="corp.plugins"):
            entry.load()(self)

    def _build(self) -> FastAPI:
        core, config = self.core, self.config

        @asynccontextmanager
        async def lifespan(_app):
            core.hub.loop = asyncio.get_running_loop()
            advertiser = None
            if config.discovery:
                info = {"name": config.server_name, "port": config.port, "tls": config.tls, "version": __version__,
                        "fingerprint": certificate_fingerprint(config.cert_path) if config.tls else "",
                        "id": secrets.token_hex(8)}
                advertiser = Advertiser(info, config.discovery_port, config.mdns)
                await advertiser.start()
            task = asyncio.create_task(scheduler(core))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                if advertiser:
                    await advertiser.stop()
                core.engine.dispose()

        app = FastAPI(title="CORP", version=__version__, lifespan=lifespan, redoc_url=None)
        app.state.core = core
        app.add_middleware(Gate, networks=config.allowed_networks)

        def error(status, code, message):
            return JSONResponse({"error": {"code": code, "message": message}}, status)

        @app.exception_handler(ApiError)
        async def api_error(_request, e: ApiError):
            return error(e.status, e.code, e.message)

        @app.exception_handler(RequestValidationError)
        async def validation_error(_request, e: RequestValidationError):
            parts = []
            for item in e.errors():
                where = ".".join(str(x) for x in item["loc"][1:])
                parts.append(f"{where}: {item['msg']}" if where else item["msg"])
            return error(422, "invalid", "; ".join(parts))

        @app.exception_handler(IntegrityError)
        async def integrity_error(_request, _e):
            return error(409, "conflict", "This conflicts with a change that was just made. Try again.")

        for module in (routes_people, routes_comms, routes_admin):
            app.include_router(module.routes.router)
        app.include_router(realtime.router)

        @app.get("/", include_in_schema=False)
        async def root():
            return RedirectResponse("/admin/")

        for name in ("admin", "wall"):
            app.mount(f"/{name}", StaticFiles(directory=WEB / name, html=True), name=name)
        return app

    def uvicorn_server(self, **options) -> uvicorn.Server:
        self.prepare_tls()
        c = self.config
        tls = {"ssl_certfile": str(c.cert_path), "ssl_keyfile": str(c.key_path)} if c.tls else {}
        # Proxy headers stay off: they would let any client forge its address past the network check.
        config = uvicorn.Config(self.app, host=c.host, port=c.port, proxy_headers=False, ws_max_size=1 << 20,
                                timeout_graceful_shutdown=5, **{"log_level": "info", **tls, **options})
        server = uvicorn.Server(config)
        shutdown = server.shutdown

        async def close_sockets_first(sockets=None):
            self.core.hub.close_all()
            await shutdown(sockets)
        server.shutdown = close_sockets_first
        return server

    def run(self, **options) -> None:
        self.uvicorn_server(**options).run()
