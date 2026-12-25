"""Our Bitrix24 Market application: installation, its page inside the portal, removal.

A portal is the ``member_id`` the token server names for a token, and nothing else. The one a request names is
sent by whoever sent the token: it proves nothing and decides nothing. It may also be another one honestly: a
self-hosted portal registered anew sends its new ``member_id`` while the token server still gives the former
(seen live). Such a request is about the portal of its token, and the difference goes to the log.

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
  ``ONAPPUNINSTALL`` installs from scratch, and what is older goes (``ConnectionStore.forget_earlier``).
- ``ONAPPUNINSTALL`` carries no key, only a ``member_id`` and the portal's application token, which must
  match the hash of the installation of that ``member_id``, or else of the only installation it matches. Any
  employee can learn that token (it comes with every event they subscribe to), so the portal is asked with a
  key of one of its connections, and only its own word that the application is not there erases the portal's
  data (``portal_has_it``). With no key left to ask with, what the connections left goes, and the
  installation waits ``REMOVAL_WAIT`` for somebody to open the application.
  The event comes minutes after the removal, and the token does not change when the portal installs the same
  version again: a removal sent before the installation that stands now changes nothing.
- Bitrix24 sends an event once. A removal that did not reach us, or that the portal did not confirm, is
  found by the sweep: the keys of that portal stop working, it is asked the same way and erased whole
  (``sweep_portals``).
- The application page (``/b24/app``) is opened by the portal in its frame with the tokens of the user who
  opened it: the refresh token goes to the token server the same way. The address in its answer must match
  ``DOMAIN`` of the request, and the portal must be one where the application is installed. A
  browser's ``Origin``, when it sends one, must be that portal, and nothing is sent to an address a request
  named: only to the one the token server did.

A portal may be self-hosted: then its owner writes every answer of it, and the address the token server gives
is the ``Host`` of the last request to the portal with a token of our application (seen live): any employee
may name another one, and a key sent there is theirs. So the application is closed to such portals
(``bitrix24_app_self_hosted``) until no key goes to an address its own user did not open the application at;
an inbound webhook has an address of its own. With it open, the address only says where to send requests (a
public one, see ``netguard``), its answers decide about its own data alone, and an address it has moved from
has no say (``ConnectionStore.portal_moved``).

The page then gives the frame a session of its own (``security``) that holds this portal's connection with
the user's tokens, so the solutions write with the user's own rights in the portal.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

from alnuzum_crm.bitrix24 import check_portal, is_cloud, portal_host
from alnuzum_crm.errors import CrmAuthError, CrmError, CrmRateLimited, CrmUnavailable
from alnuzum_crm.netguard import BlockedAddress
from alnuzum_crm.oauth import BAD_PORTAL_ADDRESS, Bitrix24Grant
from alnuzum_crm.types import CrmKind
from alnuzum_platform.store import (
    ConnectionDisabled,
    ConnectionInfo,
    ConnectionNotFound,
    ConnectionRef,
    ConnectionStore,
)
from alnuzum_platform.web.connectors import Connectors, DeadKey, portal_trouble
from alnuzum_platform.web.i18n import texts
from alnuzum_platform.web.routes import HOOK_BODY_LIMIT, HookRefused, PageError, portal_solutions, redirect
from alnuzum_platform.web.security import RateLimiter, Sessions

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
    queue, which may hold a removal for many minutes. None: no time, or none a real event could have."""
    ts = p.get("ts", "")
    if not re.fullmatch(r"[0-9]{1,10}", ts) or abs(time.time() - int(ts)) > EVENT_AGE:
        return None
    return datetime.fromtimestamp(int(ts), UTC)


# the portal's own JavaScript library: the installation step calls its installFinish
BX24_LIBRARY = "https://api.bitrix24.com/api/v1/"

# after the installation step's installFinish the portal opens the application page at once, and its
# ONAPPINSTALL may reach us a moment later: the first opening waits that long for the installation
INSTALL_WAIT = 25.0
INSTALL_POLL = 0.5
# the events we act on and what each must carry to be looked at
PORTAL_PROOF = {
    "auth[member_id]": r"[0-9A-Za-z]{8,64}",
    "auth[application_token]": r"[0-9A-Za-z._-]{8,128}",
}
EVENTS = {
    "ONAPPUNINSTALL": PORTAL_PROOF,
    "ONAPPINSTALL": PORTAL_PROOF | {"auth[refresh_token]": r"[!-~]{1,512}"},
    "ONAPPUPDATE": PORTAL_PROOF | {"auth[refresh_token]": r"[!-~]{1,512}"},
}
# seconds: a time further from now is not the time of an event
EVENT_AGE = 7 * 86400
# how long an installation waits after a removal that no key could confirm
REMOVAL_WAIT = timedelta(days=7)
# seconds: how long a portal may take to say whether it has the application, and to be installed
ASK_TIME = 120.0
INSTALL_TIME = 300.0
# an address a page can be framed by, whatever is wrong with it: http, a port, a name inside a network
ANCESTOR = re.compile(r"https?://[a-z0-9.-]{1,253}(:[0-9]{1,5})?")
# with how many keys of its connections a portal is asked whether the application is there, and how many are
# tried at the token server to find them among dead ones
KEYS_ASKED, KEYS_TRIED = 5, 100


def _host_or_none(domain: str) -> str | None:
    try:
        return portal_host(domain)
    except ValueError:
        return None


def portal_lang(value: str | None) -> str:
    return "ru" if (value or "ru").lower() in RU_PORTAL_LANGS else "en"


def note_other(named: str, member_id: str) -> None:
    """A request that names another portal than its token is of. Not which one: that is the sender's text."""
    if named and named != member_id:
        log.info("bitrix24: the request names another portal than %s..., whose its token is", member_id[:6])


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


class Answer(Enum):
    """What a portal says about our application on it."""

    YES = "installed"
    NO = "not installed"
    UNCLEAR = "no answer that says either"
    NO_KEY = "nothing to ask with"


async def portal_has_it(store: ConnectionStore, connectors: Connectors, member_id: str) -> Answer:
    """Ask the portal whether our application is installed there, with the keys of the connections it made. A
    dead key proves nothing, nor does that of a dismissed employee (the token server renews it, the portal
    refuses it), so the next one is tried. A portal that takes longer than ``ASK_TIME`` has not answered:
    others wait behind it.

    The address of a self-hosted portal is believed only when every key it has is dead. One that lives, or
    that nobody could say anything of, may be the key of a portal that is somewhere else by now. Nor is one
    "removed" the last word there: an old copy of the portal has the same ``member_id``, and the application
    may be gone from the copy alone. One key by which it is installed outweighs that, and so
    does one that is unclear: what is erased does not come back, a removal is found in a later round too."""
    keys = await store.portal_keys(member_id, KEYS_TRIED)
    dead: list[tuple[ConnectionInfo, Mapping[str, str]]] = []
    unclear, gone = 0, False
    try:
        async with asyncio.timeout(ASK_TIME):
            for info, secrets in keys:
                there = None  # a key we cannot open is still a key: not a proof of anything
                if secrets is not None:
                    portal = await store.installed(member_id) or info.endpoint
                    try:
                        there = await connectors.bitrix24_installed(info, secrets, store, portal)
                    except (ConnectionDisabled, ConnectionNotFound):
                        continue  # disconnected or erased a moment ago
                    except DeadKey:
                        dead.append((info, secrets))
                        continue
                if there:
                    return Answer.YES
                if there is False:
                    if is_cloud(portal):
                        return Answer.NO
                    gone = True
                    continue
                unclear += 1
                if unclear == KEYS_ASKED:
                    break
            if unclear:
                return Answer.UNCLEAR
            if gone:
                return Answer.NO
            if len(keys) == KEYS_TRIED:
                return Answer.UNCLEAR  # all dead so far, and there are more
            for info, key in dead[:KEYS_ASKED]:
                portal = await store.installed(member_id) or info.endpoint
                there = await connectors.bitrix24_answers(portal, key)
                if there is not None:
                    return Answer.YES if there else Answer.NO
    except (CrmUnavailable, CrmRateLimited, TimeoutError):
        return Answer.UNCLEAR
    return Answer.UNCLEAR if keys else Answer.NO_KEY


async def sweep_portals(
    store: ConnectionStore, connectors: Connectors, refs: Iterable[ConnectionRef] = ()
) -> int:
    """Bitrix24 does not repeat an event that did not reach us, so a removal may be lost: portals whose keys
    stopped working are asked, and one that says the application is not there is erased whole. A failure of
    the network or of a server is not such an answer. Returns how many portals went."""
    refs = tuple(refs)
    erased = 0
    for member in await store.portals_in_doubt():
        try:
            asked = datetime.now(UTC)
            standing = await store.installation(member)
            there = await portal_has_it(store, connectors, member)
            if standing is not None and standing.removed_at is not None and there is Answer.YES:
                await store.not_removed(member)
            # with no key: a connection put while the portal's removal erased the rest, or a removal nobody
            # could confirm, whose portal has not opened the application since
            lapsed = standing is None or (
                standing.removed_at is not None and asked - standing.removed_at > REMOVAL_WAIT
            )
            if there is not Answer.NO and not (there is Answer.NO_KEY and lapsed):
                continue
            gone = await store.forget_portal(member, refs, standing, asked)
        except Exception:  # one portal must not stop the round; no details: they may hold data
            log.warning("bitrix24 sweep: a portal failed")
            continue
        if gone is not None:
            erased += 1
            log.info("bitrix24 sweep: the application is gone from a portal, %d connection(s) erased", gone)
    return erased


def build_bitrix24_router(
    sessions: Sessions,
    connectors: Connectors,
    templates: Jinja2Templates,
    refs: tuple[ConnectionRef, ...] = (),
) -> APIRouter:
    """``refs``: the solutions' columns that name a connection, deleted with the portal's connections."""
    router = APIRouter()
    s = connectors.settings
    counted = RateLimiter(s.rate_events_per_minute, s.rate_events_per_minute)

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
        app_token = p["auth[application_token]"]
        try:
            grant = await connectors.bitrix24_grant(p["auth[refresh_token]"])
        except CrmError:
            return "refused"
        member = grant.member_id
        note_other(p["auth[member_id]"], member)
        if not connectors.bitrix24_takes(grant.portal):
            return "refused: a self-hosted portal"
        try:
            admin = await connectors.bitrix24_admin(grant)
        except (CrmUnavailable, CrmRateLimited):
            return "refused: the portal did not answer"
        except CrmError:
            return "refused"
        if not admin:
            return "refused: not an administrator"
        sent, gone = sent_at(p), 0
        try:
            # an update never deletes, whatever the portal says about its subscriptions
            if not update and not await connectors.bitrix24_subscribed(grant):
                gone = await store.forget_earlier(member, refs, sent)
            await connectors.bitrix24_bind_uninstall(grant)
        except CrmError as exc:
            # without the event only the sweep would learn of the portal's removal, and only while a key of a
            # connection is there to ask with: the installation does not count, and the application page asks
            # to install again
            log.warning(
                "bitrix24 install: ONAPPUNINSTALL not bound (%s)", (exc.code or type(exc).__name__)[:40]
            )
            return "refused: removal event not bound"
        recorded = await store.record_install(member, grant.portal, app_token, refs, sent=sent)
        if recorded is None:
            return "ignored: older than the installation that stands"
        try:
            await connectors.bitrix24_bind_update(grant)
        except CrmError as exc:
            # an update comes as ONAPPINSTALL too: the installation counts without this one
            log.warning("bitrix24 install: ONAPPUPDATE not bound (%s)", (exc.code or type(exc).__name__)[:40])
        gone += recorded
        return f"installed, {gone} connection(s) of a lost removal deleted" if gone else "installed"

    async def removal(store: ConnectionStore, p: Mapping[str, str]) -> str:
        """The application token alone does not prove a removal: any employee can learn it from an event of
        their own subscription. The portal is asked, and a removal it does not confirm waits for the sweep."""
        app_token = p["auth[application_token]"]
        standing = await store.installation(p["auth[member_id]"])
        if standing is None or not standing.signed(app_token):
            standing = await store.installation_signed(app_token)
        if standing is None:
            return "refused"
        member = standing.member_id
        note_other(p["auth[member_id]"], member)
        sent = sent_at(p)
        if sent is not None and sent < standing.at:
            return "a late removal, installation kept"
        asked = datetime.now(UTC)
        there = await portal_has_it(store, connectors, member)
        if there is Answer.YES:
            return "refused: the portal has the application"
        if there is Answer.UNCLEAR:
            return "not confirmed by the portal, left to the sweep"
        # with no key at all the application token is the only proof, and an employee may know it. The
        # connections hold no key and nobody can open them again, so they go; the installation waits
        proven = there is Answer.NO
        gone = await store.forget_portal(member, refs, standing, asked, proven=proven)
        if gone is None:
            return "installed again meanwhile, kept"
        kept = "" if proven else ", no key to ask the portal with: the installation waits"
        return f"uninstalled, {gone} connection(s) erased{kept}"

    async def proven(refresh: str, portal: str, member: str, lang: str) -> Bitrix24Grant:
        """Whose the token of a page's request is, by the token server; it must be of the portal the page is
        shown in, at an address we can send to."""
        if not connectors.bitrix24_takes(portal):
            raise PageError(403, "e_b24_t", "e_b24_box", lang)
        try:
            grant = await connectors.bitrix24_grant(refresh)
        except CrmAuthError as exc:
            why = "e_b24_address" if exc.code == BAD_PORTAL_ADDRESS else "e_b24_open"
            raise PageError(403, "e_b24_t", why, lang) from None
        except CrmError:
            raise PageError(503, "e_b24_t", "e_unreachable", lang) from None
        note_other(member, grant.member_id)
        if grant.portal != portal:  # the token is good, so its owner may know where the portal really is
            raise PageError(403, "e_b24_t", "e_b24_other", lang, portal=grant.portal)
        try:
            await check_portal(portal)
        except BlockedAddress:
            raise PageError(403, "e_b24_t", "e_b24_closed", lang) from None
        return grant

    def refuse_address(request: Request, lang: str) -> None:
        """A portal opened over http, on a port or by a name inside a network: its frame gets the reason. The
        page that says it holds no session and no data."""
        domain = str(request.query_params.get("DOMAIN", "")).strip().lower()
        origin = request.headers.get("origin", "").lower()
        framed = request.headers.get("sec-fetch-dest") in (None, "iframe")
        own = origin in (f"http://{domain}", f"https://{domain}") and ANCESTOR.fullmatch(origin)
        if framed and own and origin != f"https://{_host_or_none(domain)}":
            request.state.refused_in = origin
            why = "e_b24_address" if connectors.bitrix24_takes(domain) else "e_b24_box"
            raise PageError(403, "e_b24_t", why, lang)

    async def install_step(request: Request, form: Mapping[str, str]) -> Response | None:
        """The portal also opens this address in its frame once, as the installation step of the Market
        application. A portal binds ``ONAPPINSTALL`` by itself only for an application without that step, so
        the step binds it here with the installing user's token (proven at the token server like an opening
        of the application page), and the page tells the portal's library that the installation is
        finished: the portal then posts ``ONAPPINSTALL``, which proves everything itself. Nothing is kept."""
        if request.headers.get("sec-fetch-dest") != "iframe":
            return None
        refuse_address(request, portal_lang(request.query_params.get("LANG")))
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
        grant = await proven(refresh, portal, form.get("member_id", ""), lang)
        try:
            await connectors.bitrix24_bind_install(grant)
        except CrmError as exc:
            raise PageError(503, "e_b24_t", portal_trouble(portal, exc), lang) from None
        request.state.scripts = (BX24_LIBRARY, "'self'")
        return page(request, "b24_install.html", lang, lib=BX24_LIBRARY)

    @router.post("/hooks/bitrix24/events")
    async def events(request: Request) -> Response:
        """Events of portals where the application is installed. Bitrix24 sends each of them once, whatever we
        answer; nothing changes unless the request proves its portal."""
        p = await event_fields(request)
        event = p.get("event", "").upper()
        ip = request.client.host if request.client else "?"
        if not event:  # a browser's address: the installation step is under the limit of every page
            if not request.app.state.limiter.allow(ip, request.method):
                raise HookRefused(429)
            if (step := await install_step(request, p)) is not None:
                log.info("bitrix24 install step shown")
                return step
        # junk stops here, before the count and the database: any employee of any portal can subscribe this
        # address to any event, and it comes from the same addresses as the removals
        if event not in EVENTS or not all(re.fullmatch(v, p.get(k, "")) for k, v in EVENTS[event].items()):
            return PlainTextResponse("ok")
        if not counted.allow(ip, request.method):
            raise HookRefused(429)  # lost: a removal is then found by the sweep
        store = store_of(request)
        result = "ignored"
        if event == "ONAPPUNINSTALL":
            result = await removal(store, p)
        elif connectors.bitrix24_app_on():
            try:
                async with asyncio.timeout(INSTALL_TIME):
                    result = await install(store, p, update=event == "ONAPPUPDATE")
            except TimeoutError:
                result = "refused: the portal is too slow"
        sent = sent_at(p)
        age = "" if sent is None else f", sent {time.time() - sent.timestamp():.0f} s ago"
        log.info("bitrix24 event %s: %s%s", event, result, age)
        return PlainTextResponse("ok")

    async def verified(request: Request, form: Mapping[str, Any], lang: str) -> tuple[str, Bitrix24Grant]:
        """The portal and the user of an opening of the application page, proven by the token server."""
        refuse_address(request, lang)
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
        member = form.get("member_id")
        grant = await proven(refresh, portal, member if isinstance(member, str) else "", lang)
        known = await installed_soon(store_of(request), grant.member_id)
        if known is None:
            # a self-hosted portal without the subscription passes the installation step and sends no event
            why = "e_b24_not_installed" if is_cloud(portal) else "e_b24_no_subscription"
            raise PageError(409, "e_b24_t", why, lang)
        if known != portal:
            await store_of(request).portal_moved(grant.member_id, portal)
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
        try:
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
        except BlockedAddress:  # the name was fine a moment ago
            raise PageError(403, "e_b24_t", "e_b24_closed", lang) from None
        request.state.sid, request.state.frame, request.state.issue_frame = sid, portal, sid
        log.info("bitrix24 app opened: connection %s", info.id)
        solutions = portal_solutions(templates)
        return page(request, "b24_app.html", lang, portal=portal, conn=info, solutions=solutions)

    @router.get("/b24/go/{lang}/{slug}")
    async def go(request: Request, lang: str, slug: str) -> Response:
        """From the application page to a solution, inside the frame: when the frame's cookie came back,
        on to the solution; when the browser keeps no cookie in frames, say so instead of a blank solution."""
        # the address is built from our own values only: the language and the solution matched, not taken
        lang = "en" if lang == "en" else "ru"
        solution = next((x for x in portal_solutions(templates) if x.slug == slug), None)
        if solution is None:
            raise PageError(404, "e_404_t", "e_404", lang)
        if request.state.frame is None:
            return page(request, "b24_nocookie.html", lang, slug=solution.slug)
        return redirect(f"/{lang}/{solution.slug}")

    return router
