"""Binds plain functions taking a UnitOfWork to authenticated HTTP routes."""
from __future__ import annotations

import functools
import inspect
from datetime import datetime, timezone
from typing import Annotated, get_type_hints

from fastapi import APIRouter, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from .core import ApiError, Core, UnitOfWork, forbidden
from .models import AuthToken, User, utcnow
from .security import token_hash

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Body = Annotated[str, StringConstraints(max_length=10_000)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
When = Annotated[datetime, AfterValidator(
    lambda d: d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc))]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def sent(self) -> dict:
        """Only the fields present in the request body."""
        return self.model_dump(exclude_unset=True)


def authenticate(uow: UnitOfWork, token: str) -> None:
    row = uow.db.scalar(select(AuthToken).where(AuthToken.token_hash == token_hash(token))) if token else None
    user = uow.db.get(User, row.user_id) if row else None
    if not user or user.status != "active" or (row.expires_at and row.expires_at <= utcnow()):
        raise ApiError(401, "unauthorised", "Sign in to continue")
    uow.actor, uow.token = user, row


def bearer(header: str | None) -> str:
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def client_ip(connection) -> str:
    return connection.client.host if connection.client else ""


class Routes:
    def __init__(self):
        self.router = APIRouter(prefix="/api")

    def _bind(self, method: str, path: str, admin=False, public=False, limited=False, write=None):
        """limited: still usable while a password change is outstanding."""
        write = method != "GET" if write is None else write

        def decorate(func):
            hints = get_type_hints(func, include_extras=True)
            parameters = [p.replace(annotation=hints.get(p.name, p.annotation), kind=p.KEYWORD_ONLY)
                          for p in list(inspect.signature(func).parameters.values())[1:]]

            # The whole transaction runs in this one worker thread: holding a lock across
            # several thread-pool hops could deadlock when many clients write at once.
            @functools.wraps(func)
            def endpoint(_request: Request, **kwargs):
                core: Core = _request.app.state.core
                with core.unit(write, client_ip(_request)) as uow:
                    if not public:
                        authenticate(uow, bearer(_request.headers.get("authorization")))
                        if uow.actor.must_change_password and not limited:
                            raise ApiError(403, "password_change_required", "Choose a new password first")
                        if admin and uow.actor.role != "admin":
                            raise forbidden("Administrators only")
                    return func(uow, **kwargs)

            endpoint.__signature__ = inspect.Signature(
                [inspect.Parameter("_request", inspect.Parameter.KEYWORD_ONLY, annotation=Request), *parameters])
            del endpoint.__wrapped__
            endpoint.__annotations__ = {}
            self.router.add_api_route(path, endpoint, methods=[method], name=func.__name__,
                                      tags=["admin" if path.startswith("/admin") else path.split("/")[1]],
                                      response_model=None)
            return func
        return decorate

    def get(self, path, **kw): return self._bind("GET", path, **kw)
    def post(self, path, **kw): return self._bind("POST", path, **kw)
    def patch(self, path, **kw): return self._bind("PATCH", path, **kw)
    def delete(self, path, **kw): return self._bind("DELETE", path, **kw)
