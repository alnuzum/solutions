"""Which pages a search engine may keep: the home page and the start pages of the solutions that describe
themselves (``Solution.about``), in production. Everything else is ``noindex``, by default and in two places:
the ``robots`` meta tag of ``base.html`` and the ``X-Robots-Tag`` header of the middleware (files, plain
answers).

``/robots.txt`` forbids no page: a robot that may not open a page does not see its ``noindex`` and may keep
the bare address."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

from alnuzum_platform.config import Settings
from alnuzum_platform.web.i18n import LANGS, texts

if TYPE_CHECKING:
    from alnuzum_platform.solutions import Solution

PROD = "prod"


@dataclass(frozen=True)
class Seo:
    """What the head of an indexed page says."""

    description: str
    canonical: str
    alternates: tuple[tuple[str, str], ...]  # (language, address), the page itself too


def _public(templates: Jinja2Templates) -> dict[str, dict[str, str]]:
    """The indexed pages: what follows ``/{lang}`` in the address -> language -> description."""
    solutions: Iterable[Solution] = templates.env.globals.get("solutions") or ()  # type: ignore[assignment]
    pages = {"": {lang: str(texts(lang)["about"]) for lang in LANGS}}
    return pages | {f"/{s.slug}": s.about for s in solutions if s.about}


def seo_of(
    request: Request, settings: Settings, templates: Jinja2Templates, lang: str, status: int
) -> Seo | None:
    """The head of an indexed page, or None: the page stays out of search engines. Only an answer 200 of
    production at the exact address of a public page counts, and never one shown in a portal's frame."""
    if settings.app_env != PROD or status != 200 or request.state.frame is not None:
        return None
    if request.method not in ("GET", "HEAD"):
        return None
    for tail, about in _public(templates).items():
        if request.url.path == f"/{lang}{tail}":
            request.state.indexed = True
            return Seo(
                about[lang],
                f"{settings.origin}/{lang}{tail}",
                tuple((code, f"{settings.origin}/{code}{tail}") for code in LANGS),
            )
    return None


def _sitemap(origin: str, tails: Iterable[str]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">',
    ]
    for tail in tails:
        links = "".join(
            f'<xhtml:link rel="alternate" hreflang="{code}" href="{escape(f"{origin}/{code}{tail}")}"/>'
            for code in LANGS
        )
        lines += [f"<url><loc>{escape(f'{origin}/{lang}{tail}')}</loc>{links}</url>" for lang in LANGS]
    return "\n".join([*lines, "</urlset>", ""])


def build_seo_router(settings: Settings, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    prod = settings.app_env == PROD

    @router.api_route("/robots.txt", methods=["GET", "HEAD"])
    async def robots() -> PlainTextResponse:
        lines = ["User-agent: *", "Disallow:"]
        if prod:
            lines += ["", f"Sitemap: {settings.origin}/sitemap.xml"]
        return PlainTextResponse("\n".join([*lines, ""]))

    @router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
    async def sitemap() -> Response:
        if not prod:
            return PlainTextResponse("not found", status_code=404)
        return Response(_sitemap(settings.origin, _public(templates)), media_type="application/xml")

    return router
