"""HTTP side of the platform.

``/health`` is public. ``/connections`` is an internal API for the solutions' backends: it needs
``Authorization: Bearer <ADMIN_TOKEN>``, and with ``ADMIN_TOKEN`` unset or shorter than 32 characters it
refuses everyone. The pages (``web``) connect CRMs from the browser under a session cookie. Answers
never carry secrets.
"""

import asyncio
import contextlib
import hmac
import logging
import sys
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, TextIO

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader
from pydantic import BaseModel, Field
from starlette.requests import Request as StarletteRequest

from alnuzum_crm.bitrix24 import application_gone, lacked
from alnuzum_crm.errors import CrmAuthError, CrmError
from alnuzum_crm.types import CrmKind
from alnuzum_platform.config import Settings, get_settings
from alnuzum_platform.crypto import Keyring
from alnuzum_platform.db import POOL_SHARE, make_engine, make_sessionmaker, ping
from alnuzum_platform.rest_journal import RestJournal
from alnuzum_platform.solutions import Kit, Solution, discover
from alnuzum_platform.store import (
    ConnectionDisabled,
    ConnectionInfo,
    ConnectionNotFound,
    ConnectionRef,
    ConnectionStore,
)
from alnuzum_platform.web.bitrix24_app import build_bitrix24_router, sweep_portals
from alnuzum_platform.web.connectors import Connectors
from alnuzum_platform.web.i18n import percent
from alnuzum_platform.web.routes import (
    HookRefused,
    PageError,
    build_router,
    outside_portals,
    render_error,
)
from alnuzum_platform.web.security import SESSION_DAYS, RateLimiter, Sessions, make_middleware
from alnuzum_platform.web.seo import build_seo_router

WEB = Path(__file__).parent / "web"
# a connection its session has not opened for this long is erased: the cookie is gone by then
EXPIRE_DAYS = SESSION_DAYS
# a round asks so many connections at once: a check that refreshes its tokens holds a database connection
# until the token server has answered, so no more of them than the pool can spare
AT_ONCE = POOL_SHARE
# and each for so many seconds: 500 connections that answer in a second take two minutes, 500 that never
# answer take an hour and a half
CHECK_TIME = 45.0
# how long the keys that are due wait for the round that asks with them: one may be the last key of a portal
# whose removal never reached us, and without it nobody finds that removal
ASKED_FIRST = 600.0
# at the end of the service: for the exchanges of tokens under way, whose new token would be lost. Docker
# kills the process ten seconds after it was told to stop
EXCHANGE_WAIT = 8.0

log = logging.getLogger("alnuzum_platform")


class ConnectionIn(BaseModel):
    owner: str = Field(min_length=1, max_length=128)
    crm: CrmKind
    endpoint: str = Field(default="", max_length=300)
    label: str = Field(default="", max_length=200)
    secrets: dict[str, str]


class ConnectionOut(BaseModel):
    id: uuid.UUID
    owner: str
    crm: CrmKind
    label: str
    endpoint: str
    status: str
    access_expires_at: datetime | None
    created_at: datetime | None

    @classmethod
    def of(cls, info: ConnectionInfo) -> "ConnectionOut":
        fields = set(cls.model_fields)
        return cls(**{k: v for k, v in info.__dict__.items() if k in fields})


def quiet_http_logs() -> None:
    """httpx logs request URLs at INFO, and a Bitrix24 webhook URL holds its token."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class _Ours(logging.Filter):
    """INFO and up of the platform and the solutions (loggers ``alnuzum_*``); of anything else WARNING
    and up."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or record.name.startswith("alnuzum_")


def configure_logs(stream: TextIO | None = None) -> logging.Handler:
    """The container's log: the lines of ``alnuzum_*`` loggers from INFO (a sweep round, a startup), of the
    libraries from WARNING, on stdout with the time and the logger's name. httpx and httpcore stay at
    WARNING (``quiet_http_logs``) and their INFO would not pass the filter either: a Bitrix24 webhook URL
    holds its token."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(_Ours())
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    quiet_http_logs()
    return handler


async def _check(store: ConnectionStore, connectors: Connectors, info: ConnectionInfo) -> bool:
    """One connection of a round; whether its access is lost."""
    try:
        secrets = await store.secrets(info.id)
        async with asyncio.timeout(CHECK_TIME), connectors.adapter(info, secrets, store) as crm:
            await crm.account()
    except TimeoutError:
        # its exchange of tokens goes on and holds the row: to wait for it in the database takes a second
        # connection
        await store.exchanges_over(CHECK_TIME, info.id)
        await store.mark(info.id, error="unavailable")
    except (CrmAuthError, ConnectionDisabled):
        await store.mark(info.id, status="reauth_required", error="auth")
        return True
    except CrmError as exc:
        # whatever the status of that answer: only a lost connection makes the sweep ask about its portal
        gone = application_gone(exc)
        code = "auth" if gone else (exc.code or type(exc).__name__)[:40]
        await store.mark(info.id, status="reauth_required" if gone else None, error=code)
        return gone
    except ConnectionNotFound:
        raise
    except Exception:  # one broken connection must not stop the round; no details: they may hold data
        log.warning("sweep: connection %s failed", info.id)
        await store.mark(info.id, error="internal")
    else:
        await store.mark(info.id)
    return False


async def sweep(
    store: ConnectionStore, connectors: Connectors, refs: Iterable[ConnectionRef] = ()
) -> tuple[int, int]:
    """Check every active connection once: access removed on the CRM side (an uninstalled amoCRM
    integration, a deleted Bitrix24 webhook, a revoked Zoho or Odoo key) turns it to
    ``reauth_required``. A portal that removed our Bitrix24 application is erased whole, with the rows the
    solutions name its connections in (``refs``). Then ``erase_old``. Returns (checked, lost). The service
    runs the two apart (``sweep_forever``): what is due does not wait for anybody's server."""
    found = await ask_crms(store, connectors, refs)
    await erase_old(store, connectors)
    return found


async def erase_old(store: ConnectionStore, connectors: Connectors) -> None:
    """The keys nobody has used for ``EXPIRE_DAYS``, and old OAuth windows."""
    for kind, held in await store.expire_unseen(EXPIRE_DAYS):
        await connectors.revoke(kind, held)
    await store.purge_states()


async def ask_crms(
    store: ConnectionStore, connectors: Connectors, refs: Iterable[ConnectionRef] = ()
) -> tuple[int, int]:
    """The half of a round that waits for the servers of others."""
    active = await store.list_active(boxes=connectors.settings.bitrix24_app_self_hosted)
    several = asyncio.Semaphore(AT_ONCE)

    async def check(info: ConnectionInfo) -> bool:
        async with several:
            # erased meanwhile (a portal's removal event): nothing to mark
            with contextlib.suppress(ConnectionNotFound):
                return await _check(store, connectors, info)
        return False

    # a server its customer runs may take as long as it likes to answer: the others do not wait for it
    checked, lost = len(active), sum(await asyncio.gather(*(check(i) for i in active)))
    await sweep_portals(store, connectors, refs)
    return checked, lost


async def _ask_round(app: FastAPI, store: ConnectionStore) -> None:
    try:
        checked, lost = await ask_crms(store, app.state.connectors, app.state.connection_refs)
        log.info("sweep: %d checked, %d lost access", checked, lost)
    except Exception:
        log.exception("sweep round failed")


async def sweep_forever(app: FastAPI, minutes: int, solutions: list[Solution] | None = None) -> None:
    """Every ``minutes``: the CRMs are asked in a task of its own, one round at a time, and what is erased by
    its age goes at once, however long somebody's server takes to answer; keys wait ``ASKED_FIRST``."""
    asking: asyncio.Task[None] | None = None
    try:
        while True:
            await asyncio.sleep(minutes * 60)
            store: ConnectionStore | None = app.state.store
            if store is not None:
                if asking is None or asking.done():
                    asking = asyncio.create_task(_ask_round(app, store))
                else:
                    log.warning("sweep: the last round is still asking")
            # apart from the round: a failure there must not keep the journal beyond the days the policy names
            try:
                await app.state.rest_journal.purge()
            except Exception:
                log.exception("sweep of the bitrix24 journal failed")
            for solution in solutions or []:
                if solution.sweep is not None:
                    try:
                        await solution.sweep(app)
                    except Exception:
                        log.exception("sweep of %s failed", solution.slug)
            if store is not None and asking is not None:
                await asyncio.wait({asking}, timeout=ASKED_FIRST)
                try:
                    await erase_old(store, app.state.connectors)
                except Exception:
                    log.exception("sweep of old connections failed")
    finally:
        if asking is not None:
            asking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asking


def create_app(
    settings: Settings | None = None,
    *,
    transport: object | None = None,
    solutions: list[Solution] | None = None,
) -> FastAPI:
    """``transport`` (an ``httpx.AsyncBaseTransport``) replaces the network of CRM calls in tests;
    ``solutions`` replaces the installed ones (``[]``: the platform alone)."""
    settings = settings or get_settings()
    quiet_http_logs()
    connectors = Connectors(settings, transport=transport)  # type: ignore[arg-type]
    web_on = settings.strong(settings.session_secret)
    sessions = Sessions(settings.session_secret.get_secret_value(), secure=settings.secure_cookies)
    templates = Jinja2Templates(directory=str(WEB / "templates"))
    found = discover() if solutions is None else solutions
    templates.env.loader = ChoiceLoader(
        [FileSystemLoader(str(WEB / "templates")), *(FileSystemLoader(str(s.templates)) for s in found)]
    )
    templates.env.globals["solutions"] = found
    templates.env.filters["pct"] = percent  # a share as a percent in the page's language
    templates.env.filters["lacked"] = lacked  # the method a portal does not have, from a run's error

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        app.state.engine = engine
        maker = make_sessionmaker(engine)
        keys = settings.secret_keys.get_secret_value()
        app.state.store = ConnectionStore(maker, Keyring.from_env(keys)) if keys else None
        app.state.sessionmaker = maker
        journal = app.state.rest_journal = RestJournal(maker)
        connectors.on_bitrix24 = journal.record
        writing = asyncio.create_task(journal.run())
        for solution in found:
            if solution.startup is not None:
                try:
                    await solution.startup(app)
                except Exception:
                    log.exception("startup of %s failed", solution.slug)
        task = None
        if settings.sweep_minutes > 0:
            task = asyncio.create_task(sweep_forever(app, settings.sweep_minutes, found))
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        writing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await writing
        await journal.close()
        if app.state.store is not None and not await app.state.store.exchanges_over(EXCHANGE_WAIT):
            log.warning("stopped in the middle of an exchange of tokens")
        await engine.dispose()

    app = FastAPI(
        title="Al-Nuzum platform", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.connectors = connectors
    refs = tuple(ref for solution in found for ref in solution.connection_refs)
    app.state.connection_refs = refs
    app.state.store = None
    limiter = RateLimiter(settings.rate_per_minute, settings.rate_post_per_minute)
    app.state.limiter = limiter
    app.middleware("http")(
        make_middleware(lambda _: sessions if web_on else None, limiter, connectors.bitrix24_takes)
    )

    @app.exception_handler(PageError)
    async def page_error(request: StarletteRequest, exc: PageError) -> HTMLResponse:
        return render_error(templates, request, exc, settings.app_env)

    @app.exception_handler(HookRefused)
    async def hook_refused(request: StarletteRequest, exc: HookRefused) -> PlainTextResponse:
        return PlainTextResponse("refused", status_code=exc.status)

    def admin(authorization: Annotated[str | None, Header()] = None) -> None:
        expected = settings.admin_token.get_secret_value()
        scheme, _, given = (authorization or "").partition(" ")
        ok = (
            settings.strong(settings.admin_token)
            and scheme.lower() == "bearer"
            and hmac.compare_digest(given.encode(), expected.encode())
        )
        if not ok:
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})

    def store(request: Request) -> ConnectionStore:
        found: ConnectionStore | None = request.app.state.store
        if found is None:
            raise HTTPException(503, "SECRET_KEYS is not configured")
        return found

    Admin = Annotated[None, Depends(admin)]
    Store = Annotated[ConnectionStore, Depends(store)]

    @app.get("/health")
    async def health() -> JSONResponse:
        ok = await ping(app.state.engine)
        return JSONResponse(
            {"status": "ok" if ok else "db_unavailable", "version": settings.app_version},
            status_code=200 if ok else 503,
        )

    @app.get("/connections")
    async def list_connections(
        _: Admin, st: Store, owner: Annotated[str, Query(min_length=1)]
    ) -> list[ConnectionOut]:
        return [ConnectionOut.of(c) for c in await st.list(owner)]

    @app.post("/connections", status_code=201)
    async def create_connection(_: Admin, st: Store, body: ConnectionIn) -> ConnectionOut:
        try:
            info = await st.create(body.owner, body.crm, body.endpoint, body.secrets, label=body.label)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return ConnectionOut.of(info)

    @app.post("/connections/{conn_id}/disable", status_code=204)
    async def disable_connection(
        _: Admin, st: Store, conn_id: uuid.UUID, owner: Annotated[str, Query(min_length=1)]
    ) -> Response:
        try:
            await st.disable(conn_id, owner)
        except ConnectionNotFound:
            raise HTTPException(404, "not found") from None
        return Response(status_code=204)

    for solution in found:
        app.mount(f"/static/{solution.slug}", StaticFiles(directory=str(solution.static)), name=solution.slug)
    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    if web_on:
        for solution in found:
            kit = Kit(
                settings, sessions, connectors, templates, settings.quota_writes_per_day, solution.texts
            )
            guard = [] if solution.crm else [Depends(outside_portals)]
            app.include_router(solution.router(kit), dependencies=guard)
        app.include_router(build_seo_router(settings, templates))
        app.include_router(build_bitrix24_router(sessions, connectors, templates, refs))
        app.include_router(build_router(settings.quota_writes_per_day, sessions, connectors, templates))
    return app


def serve_app() -> FastAPI:
    """What ``alnuzum-platform serve`` runs: the container's log, then the app."""
    configure_logs()
    app = create_app()
    # a logger of ours that prints for itself where nothing configures logging (the spend journal of
    # order-to-deal) would print each line twice: from here on the shared handler prints it, with the time
    for name, logger in list(logging.root.manager.loggerDict.items()):
        if name.startswith("alnuzum_") and isinstance(logger, logging.Logger):
            for own in list(logger.handlers):
                logger.removeHandler(own)
    return app
