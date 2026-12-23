"""Our Bitrix24 Market application: installation, its page inside the portal, removal.

How a request proves where it came from:
- ``ONAPPINSTALL`` (``/hooks/bitrix24/events``) carries the installing administrator's refresh token: it is
  exchanged at the token server with our client secret, which works only for a token of our application and
  names its portal, and the portal must say the token's user is its administrator (``user.admin``): every
  employee who opened the application holds a refresh token of it too, and must not replace the portal's
  application token with one of their own. Then that token is kept as a hash, and the portal is asked to send
  ``ONAPPUNINSTALL`` and ``ONAPPUPDATE``. The administrator's tokens are used for that and dropped.
- An update of the application is the same installation over the existing one: ``ONAPPINSTALL`` again, and
  ``ONAPPUPDATE``, with a new application token, proven the same way. It replaces the hash and deletes
  nothing. An installation after a removal that never reached us looks the same but for one thing: the portal
  drops our subscriptions with the application and keeps them through updates. So a portal that had no
  ``ONAPPUNINSTALL`` of ours installs from scratch, and what is older goes
  (``ConnectionStore.record_install``).
- ``ONAPPUNINSTALL`` carries no token, only the portal's ``member_id`` and its application token: it erases
  the portal's connections only when that token matches the hash. It comes minutes after the removal, and the
  token does not change when the portal installs the same version again: a removal sent before the
  installation that stands now changes nothing (``ConnectionStore.uninstall``).
- The application page (``/b24/app``) is opened by the portal in its frame with the tokens of the user who
  opened it: the refresh token goes to the token server the same way, and its answer (portal, user) must
  match ``DOMAIN`` and ``member_id`` of the request and a portal where the application is installed. The
  ``DOMAIN`` of a request is checked against the cloud portals before anything is sent anywhere, and a
  browser's ``Origin``, when it sends one, must be that portal.

The page then gives the frame a session of its own (``security``) that holds this portal's connection with
the user's tokens, so the solutions write with the user's own rights in the portal.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

from alnuzum_crm.bitrix24 import portal_host
from alnuzum_crm.errors import CrmAuthError, CrmError
from alnuzum_crm.oauth import Bitrix24Grant
from alnuzum_crm.types import CrmKind
from alnuzum_platform.store import ConnectionRef, ConnectionStore

if TYPE_CHECKING:
    from alnuzum_platform.solutions import Solution
from alnuzum_platform.web.connectors import Connectors
from alnuzum_platform.web.i18n import texts
from alnuzum_platform.web.routes import HOOK_BODY_LIMIT, HookRefused, PageError, redirect
from alnuzum_platform.web.security import Sessions

log = logging.getLogger("alnuzum_platform.web.bitrix24")

#: languages of Bitrix24 portals that read our Russian pages; the rest get English
RU_PORTAL_LANGS = frozenset({"ru", "ua", "by", "kz", "uz", "kk"})


def _flat(prefix: str, value: Any, out: dict[str, str], depth: int = 0) -> None:
    if depth > 3 or len(out) > 100:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _flat(f"{prefix}[{k}]" if prefix else str(k), v, out, depth + 1)
    elif isinstance(value, str | int) and not isinstance(value, bool):
        out[prefix] = str(value)


async def event_fields(request: Request) -> dict[str, str]:
    """An event of the portal as flat keys (``auth[member_id]``): Bitrix24 posts a form, a JSON body is
    flattened the same way. Junk is a 400 or 413, never a 500."""
    declared = request.headers.get("content-length", "0")
    if not declared.isdigit() or int(declared) > HOOK_BODY_LIMIT:
        raise HookRefused(413)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > HOOK_BODY_LIMIT:
            raise HookRefused(413)
    out: dict[str, str] = {}
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            _flat("", json.loads(body or b"{}"), out)
        else:
            out = {k: v[-1] for k, v in parse_qs(body.decode(), max_num_fields=100).items()}
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HookRefused(400) from None
    return out


def sent_at(p: Mapping[str, str]) -> datetime | None:
    """When the portal sent an event. It sets ``ts`` as the event happens, before the event enters the cloud's
    queue, which may hold a removal for many minutes. None: no time, or not one."""
    ts = p.get("ts", "")
    return datetime.fromtimestamp(int(ts), UTC) if re.fullmatch(r"[0-9]{1,10}", ts) else None


# the portal's own JavaScript library: the installation step calls its installFinish
BX24_LIBRARY = "https://api.bitrix24.com/api/v1/"

# after the installation step's installFinish the portal opens the application page at once, and its
# ONAPPINSTALL may reach us a moment later: the first opening waits that long for the installation
INSTALL_WAIT = 25.0
INSTALL_POLL = 0.5


def portal_lang(value: str | None) -> str:
    return "ru" if (value or "ru").lower() in RU_PORTAL_LANGS else "en"


async def installed_soon(store: ConnectionStore, member_id: str) -> str | None:
    """The portal host of the installation, waiting up to ``INSTALL_WAIT`` seconds for its ONAPPINSTALL: the
    portal opens the application page right after the installation step, and the event may come later."""
    # a poll of the database: the event may come to another worker process
    deadline = time.monotonic() + INSTALL_WAIT
    while True:
        portal = await store.installed(member_id)
        if portal is not None or time.monotonic() >= deadline:
            return portal
        await asyncio.sleep(INSTALL_POLL)


def build_bitrix24_router(
    sessions: Sessions,
    connectors: Connectors,
    templates: Jinja2Templates,
    refs: tuple[ConnectionRef, ...] = (),
) -> APIRouter:
    """``refs``: the solutions' columns that name a connection, deleted with the portal's connections."""
    router = APIRouter()
    s = connectors.settings

    def store_of(request: Request) -> ConnectionStore:
        found: ConnectionStore | None = request.app.state.store
        if found is None:
            raise PageError(503, "e_unreachable", "e_unreachable")
        return found

    def page(request: Request, name: str, lang: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        base = {
            "t": texts(lang),
            "lang": lang,
            "other": "en" if lang == "ru" else "ru",
            "env": s.app_env,
            "csrf": "",
            "path": request.url.path,
        }
        return templates.TemplateResponse(request, name, base | ctx, status_code=status)

    async def install(store: ConnectionStore, p: Mapping[str, str], *, update: bool = False) -> str:
        member, app_token = p.get("auth[member_id]", ""), p.get("auth[application_token]", "")
        if not (member and app_token and p.get("auth[refresh_token]")):
            return "ignored"
        try:
            grant = await connectors.bitrix24_grant(p["auth[refresh_token]"])
        except CrmError:
            return "refused"
        if grant.member_id != member:
            return "refused"
        try:
            admin = await connectors.bitrix24_admin(grant)
        except CrmError:
            return "refused"
        if not admin:
            return "refused: not an administrator"
        try:
            fresh = await connectors.bitrix24_bind_uninstall(grant)
        except CrmError as exc:
            # without the event the portal's removal never reaches us and nothing would delete its data: the
            # installation does not count, and the application page asks to install again
            log.warning(
                "bitrix24 install: ONAPPUNINSTALL not bound (%s)", (exc.code or type(exc).__name__)[:40]
            )
            return "refused: removal event not bound"
        fresh = fresh and not update  # an update never deletes
        gone = await store.record_install(
            grant.member_id, grant.portal, app_token, refs, fresh=fresh, sent=sent_at(p)
        )
        try:
            await connectors.bitrix24_bind_update(grant)
        except CrmError as exc:
            # an update comes as ONAPPINSTALL too: the installation counts without this one
            log.warning("bitrix24 install: ONAPPUPDATE not bound (%s)", (exc.code or type(exc).__name__)[:40])
        if not fresh:
            return "updated, the portal's data kept"
        return f"installed, {gone} connection(s) of a lost removal deleted" if gone else "installed"

    async def install_step(request: Request, form: Mapping[str, str]) -> Response | None:
        """The portal also opens this address in its frame once, as the installation step of the Market
        application. A portal binds ``ONAPPINSTALL`` by itself only for an application without that step, so
        the step binds it here with the installing user's token (proven at the token server like an opening
        of the application page), and the page tells the portal's library that the installation is
        finished: the portal then posts ``ONAPPINSTALL``, which proves everything itself. Nothing is kept."""
        if request.headers.get("sec-fetch-dest") != "iframe":
            return None
        try:
            portal = portal_host(str(request.query_params.get("DOMAIN", "")))
        except ValueError:
            return None
        origin = request.headers.get("origin")
        if origin is not None and origin != f"https://{portal}":
            return None
        lang = portal_lang(request.query_params.get("LANG"))
        request.state.frame = portal
        refresh = form.get("REFRESH_ID", "")
        if not refresh or not connectors.bitrix24_app_on():
            raise PageError(403, "e_b24_t", "e_b24_open", lang)
        try:
            grant = await connectors.bitrix24_grant(refresh)
        except CrmAuthError:
            raise PageError(403, "e_b24_t", "e_b24_open", lang) from None
        except CrmError:
            raise PageError(503, "e_b24_t", "e_unreachable", lang) from None
        member = form.get("member_id", "")
        if grant.portal != portal or (member and member != grant.member_id):
            raise PageError(403, "e_b24_t", "e_b24_open", lang)
        try:
            await connectors.bitrix24_bind_install(grant)
        except CrmError:
            raise PageError(503, "e_b24_t", "e_unreachable", lang) from None
        request.state.scripts = (BX24_LIBRARY, "'self'")
        return page(request, "b24_install.html", lang, lib=BX24_LIBRARY)

    @router.post("/hooks/bitrix24/events")
    async def events(request: Request) -> Response:
        """Events of portals where the application is installed. Always 200 for what the portal may send
        (it would retry); nothing changes unless the request proves its portal."""
        p = await event_fields(request)
        event = p.get("event", "").upper()
        if not event and (step := await install_step(request, p)) is not None:
            log.info("bitrix24 install step shown")
            return step
        store = store_of(request)
        result = "ignored"
        if event in ("ONAPPINSTALL", "ONAPPUPDATE") and connectors.bitrix24_app_on():
            result = await install(store, p, update=event == "ONAPPUPDATE")
        elif event == "ONAPPUNINSTALL":
            member, app_token = p.get("auth[member_id]", ""), p.get("auth[application_token]", "")
            if member and app_token:
                done = await store.uninstall(member, app_token, refs, sent=sent_at(p))
                if done is None:
                    result = "refused"
                elif done.late:
                    result = "a late removal, installation kept"
                else:
                    result = f"uninstalled, {done.erased} connection(s) erased"
        sent = sent_at(p)
        age = "" if sent is None else f", sent {time.time() - sent.timestamp():.0f} s ago"
        log.info("bitrix24 event %s: %s%s", event[:20] or "-", result, age)
        return PlainTextResponse("ok")

    async def verified(request: Request, form: Mapping[str, Any], lang: str) -> tuple[str, Bitrix24Grant]:
        """The portal and the user of an opening of the application page, proven by the token server."""
        try:
            portal = portal_host(str(request.query_params.get("DOMAIN", "")))
        except ValueError:
            raise PageError(403, "e_b24_t", "e_b24_open", lang) from None
        origin = request.headers.get("origin")
        dest = request.headers.get("sec-fetch-dest")
        if (origin is not None and origin != f"https://{portal}") or (dest is not None and dest != "iframe"):
            raise PageError(403, "e_b24_t", "e_b24_open", lang)
        # from here on an error page may show in this portal's frame: it holds no session and no data
        request.state.frame = portal
        refresh = form.get("REFRESH_ID")
        if not isinstance(refresh, str) or not refresh:
            raise PageError(403, "e_b24_t", "e_b24_open", lang)
        try:
            grant = await connectors.bitrix24_grant(refresh)
        except CrmAuthError:
            raise PageError(403, "e_b24_t", "e_b24_open", lang) from None
        except CrmError:
            raise PageError(503, "e_b24_t", "e_unreachable", lang) from None
        member = form.get("member_id")
        if grant.portal != portal or (isinstance(member, str) and member and member != grant.member_id):
            raise PageError(403, "e_b24_t", "e_b24_open", lang)
        if await installed_soon(store_of(request), grant.member_id) is None:
            raise PageError(409, "e_b24_t", "e_b24_not_installed", lang)
        return portal, grant

    @router.api_route("/b24/app", methods=["GET", "POST"])
    async def app_page(request: Request) -> Response:
        lang = portal_lang(request.query_params.get("LANG"))
        if request.method == "GET":
            # somebody followed the address itself: the page lives inside a portal
            return page(request, "b24_about.html", lang)
        if not connectors.bitrix24_app_on():
            raise PageError(503, "e_b24_t", "e_b24_off", lang)
        form = await request.form()
        portal, grant = await verified(request, form, lang)
        store = store_of(request)
        # the frame's session goes on only for the same portal and the same user; anything else starts a new
        # one, so a frame session never holds two portals or two people
        framed = sessions.verify_frame(request.cookies.get(sessions.frame_cookie))
        sid = (
            framed[0]
            if framed is not None and framed[1] == portal and request.state.sid == framed[0]
            else None
        )
        if sid is not None:
            mine = [
                c
                for c in await store.list(Sessions.owner(sid))
                if c.crm is CrmKind.BITRIX24 and c.account == grant.member_id and c.status != "disabled"
            ]
            if not mine or any(c.meta.get("user") != grant.user_id for c in mine):
                sid = None
        sid = sid or sessions.new_sid()
        secrets = {
            "access_token": grant.tokens.access_token,
            "refresh_token": grant.tokens.refresh_token,
            "expires_at": grant.tokens.expires_at.isoformat(),
            "member_id": grant.member_id,
        }
        if grant.user_id:
            secrets["user_id"] = grant.user_id
        info = await store.put(
            Sessions.owner(sid),
            CrmKind.BITRIX24,
            portal,
            secrets,
            label=portal,
            account=grant.member_id,
            meta={
                "web": f"https://{portal}",
                "via": "app",
                "user": grant.user_id,
                "opened": int(time.time()),
            },
        )
        request.state.sid, request.state.frame, request.state.issue_frame = sid, portal, sid
        log.info("bitrix24 app opened: connection %s", info.id)
        return page(request, "b24_app.html", lang, portal=portal, conn=info)

    @router.get("/b24/go/{lang}/{slug}")
    async def go(request: Request, lang: str, slug: str) -> Response:
        """From the application page to a solution, inside the frame: when the frame's cookie came back,
        on to the solution; when the browser keeps no cookie in frames, say so instead of a blank solution."""
        # the address is built from our own values only: the language and the solution matched, not taken
        lang = "en" if lang == "en" else "ru"
        found: list[Solution] = list(templates.env.globals.get("solutions") or [])  # type: ignore[call-overload]
        solution = next((x for x in found if x.slug == slug), None)
        if solution is None:
            raise PageError(404, "e_404_t", "e_404", lang)
        if request.state.frame is None:
            return page(request, "b24_nocookie.html", lang, slug=solution.slug)
        return redirect(f"/{lang}/{solution.slug}")

    return router
