"""Solutions plug into the platform: their pages share its sessions, CSRF, CRM connections and look.

A solution is a package that declares an entry point in the group ``alnuzum.solutions`` pointing at a
``Solution``. The platform gives it a ``Kit`` (the same helpers its own pages use) and mounts its router,
templates and static files; the solution's startup and sweep run with the platform's.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from alnuzum_platform.config import Settings
from alnuzum_platform.store import (
    ConnectionInfo,
    ConnectionNotFound,
    ConnectionRef,
    ConnectionStore,
    SealedColumn,
)
from alnuzum_platform.web.connectors import Connectors
from alnuzum_platform.web.i18n import counted, texts
from alnuzum_platform.web.routes import PageError
from alnuzum_platform.web.security import Sessions
from alnuzum_platform.web.seo import seo_of

log = logging.getLogger("alnuzum_platform.solutions")

GROUP = "alnuzum.solutions"


@dataclass
class Kit:
    settings: Settings
    sessions: Sessions
    connectors: Connectors
    templates: Jinja2Templates
    quota: int
    extra_texts: Callable[[str], dict[str, str]] = field(default=lambda lang: {})

    def texts(self, lang: str) -> dict[str, str]:
        return counted(texts(lang) | self.extra_texts(lang))

    def store_of(self, request: Request) -> ConnectionStore:
        found: ConnectionStore | None = request.app.state.store
        if found is None:
            raise PageError(503, "e_unreachable", "e_unreachable")
        return found

    def ensure_session(self, request: Request) -> str:
        if request.state.sid is None:
            request.state.sid = self.sessions.new_sid()
            request.state.issue_cookie = True
        sid: str = request.state.sid
        return sid

    def need_session(self, request: Request, lang: str) -> str:
        if request.state.sid is None:
            raise PageError(401, "e_401_t", "e_401", lang)
        sid: str = request.state.sid
        return sid

    def need_csrf(self, request: Request, form: Mapping[str, Any], lang: str) -> str:
        sid = request.state.sid
        origin = request.headers.get("origin")
        token = form.get("csrf")
        if (
            sid is None
            or (origin is not None and origin != self.settings.origin)
            or not self.sessions.csrf_ok(sid, token if isinstance(token, str) else None)
        ):
            raise PageError(403, "e_403_t", "e_403", lang)
        return str(sid)

    @staticmethod
    def owner(sid: str) -> str:
        return Sessions.owner(sid)

    async def own_connection(self, request: Request, lang: str, conn_id: Any) -> ConnectionInfo:
        """An active or broken connection of this session; anybody else's is a 404."""
        sid = self.need_session(request, lang)
        try:
            return await self.store_of(request).get(conn_id, Sessions.owner(sid))
        except ConnectionNotFound:
            raise PageError(404, "e_404_t", "e_404", lang) from None

    @staticmethod
    def portal_target(request: Request, own: Iterable[ConnectionInfo]) -> str:
        """The target ("where to write") a start page opens with inside a Bitrix24 portal's frame: that portal
        (``conn:<id>``), so nobody writes a real order into a demo account by not looking. Empty outside a
        frame: the page's own default stands."""
        frame = request.state.frame
        mine = (c for c in own if c.meta.get("via") == "app" and c.endpoint == frame)
        return next((f"conn:{c.id}" for c in mine), "") if frame else ""

    def page(self, request: Request, name: str, lang: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        sid = request.state.sid
        base = {
            "t": self.texts(lang),
            "lang": lang,
            "other": "en" if lang == "ru" else "ru",
            "env": self.settings.app_env,
            "csrf": self.sessions.csrf(sid) if sid else "",
            "quota": self.quota,
            "path": request.url.path,
            "seo": seo_of(request, self.settings, self.templates, lang, status),
        }
        return self.templates.TemplateResponse(request, name, base | ctx, status_code=status)


@dataclass
class Solution:
    """What a solution package exposes through its entry point."""

    slug: str  # the path segment of its pages: /{lang}/{slug}
    titles: dict[str, str]  # language -> name on the platform's home page
    templates: Path
    static: Path
    texts: Callable[[str], dict[str, str]]
    router: Callable[[Kit], APIRouter]
    startup: Callable[[FastAPI], Awaitable[None]] | None = None
    sweep: Callable[[FastAPI], Awaitable[None]] | None = None
    #: its columns sealed with the platform's keys: ``rotate-keys`` re-encrypts them too
    sealed: tuple[SealedColumn, ...] = ()
    #: its columns naming a connection otherwise than ``connection_id``: a Bitrix24 removal deletes them too
    connection_refs: tuple[ConnectionRef, ...] = ()
    #: whether it works with a CRM: one that does not is neither offered inside a Bitrix24 portal nor opens there
    crm: bool = True
    #: language -> a sentence or two about its start page for search engines; empty: the page is not indexed
    about: dict[str, str] = field(default_factory=dict)


def discover(names: list[str] | None = None, failed: list[str] | None = None) -> list[Solution]:
    """Installed solutions (``names`` limits them, ``[]`` turns them all off); the names of those that do not
    load go to ``failed`` when it is given."""
    found: list[Solution] = []
    for ep in entry_points(group=GROUP):
        if names is not None and ep.name not in names:
            continue
        try:
            item = ep.load()
        except Exception:
            log.exception("solution %s does not load", ep.name)
            if failed is not None:
                failed.append(ep.name)
            continue
        if isinstance(item, Solution):
            found.append(item)
    return sorted(found, key=lambda s: s.slug)
