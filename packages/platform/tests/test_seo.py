"""Search engines may keep the home page and five demos of production, in both languages, and nothing else."""

import re
import uuid
from collections.abc import Callable
from html import unescape
from typing import Any
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI

from alnuzum_platform.solutions import discover

from .test_bitrix24_app import (  # noqa: F401  (fixtures)
    CLIENT_ID,
    CLIENT_SECRET,
    B24Net,
    frame,
    hook,
    install,
    net,
    no_installs,
    open_app,
    quick_portals,
    short_install_wait,
)
from .test_rest_journal import pages
from .test_web import ORIGIN, WEBHOOK, Browser, make  # noqa: F401  (fixture)

PUBLIC = {f"/{lang}{tail}" for lang in ("ru", "en") for tail in ("", *(f"/{s}" for s in ("orders", "voice")))}
PUBLIC |= {f"/{lang}/{s}" for lang in ("ru", "en") for s in ("contracts", "mail", "winback")}
NOINDEX = '<meta name="robots" content="noindex">'


async def started(make: Callable[..., FastAPI], env: str, **kw: Any) -> FastAPI:  # noqa: F811
    app = make(app_env=env, bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET, **kw)
    await make.start(app)  # type: ignore[attr-defined]
    return app


def head(html: str) -> dict[str, Any]:
    return {
        "canonical": re.findall(r'<link rel="canonical" href="([^"]+)">', html),
        "alternate": dict(re.findall(r'<link rel="alternate" hreflang="(\w+)" href="([^"]+)">', html)),
        "description": [
            unescape(d) for d in re.findall(r'<meta name="description" content="([^"]+)">', html)
        ],
    }


async def test_production_opens_the_home_page_and_five_demos(make: Callable[..., FastAPI]) -> None:  # noqa: F811
    app = await started(make, "prod")
    said = set()
    for path in sorted(PUBLIC):
        resp = await hook(app).get(path, params={"utm_source": "x"})
        assert resp.status_code == 200 and "noindex" not in resp.text, path
        assert "x-robots-tag" not in resp.headers, path
        found = head(resp.text)
        assert found["canonical"] == [ORIGIN + path]  # without the query
        assert found["alternate"] == {lang: f"{ORIGIN}/{lang}{path[3:]}" for lang in ("ru", "en")}
        (description,) = found["description"]
        assert 100 <= len(description) <= 200, (path, len(description))
        assert bool(re.search("[а-я]{4}", description)) == path.startswith("/ru"), path
        said.add(description)
        asked = await hook(app).head(path)
        assert asked.status_code == 200, path
    assert len(said) == len(PUBLIC)  # each page has its own


@pytest.mark.parametrize("env", ["prod", "stand"])
async def test_every_other_page_stays_out(
    make: Callable[..., FastAPI],  # noqa: F811
    net: B24Net,  # noqa: F811
    no_installs: None,  # noqa: F811
    env: str,
) -> None:
    app = await started(make, env)
    b = Browser(app)
    conn = await b.connect_bitrix24(WEBHOOK)
    fill = {"lang": "ru", "crm": "bitrix24", "conn_id": conn, "doc": "privacy", "slug": "orders"}
    seen: set[str] = set()
    for pattern in pages(app):
        for lang in ("ru", "en"):
            path = pattern
            for name, value in (fill | {"lang": lang}).items():
                path = path.replace(f"{{{name}}}", value)
            path = re.sub(r"\{\w+\}", str(uuid.uuid4()), path)
            for client in (b.http, hook(app)):
                resp = await client.get(path)
                if env == "prod" and path in PUBLIC:
                    continue
                seen.add(path)
                assert resp.headers["x-robots-tag"] == "noindex", path
                if resp.headers.get("content-type", "").startswith("text/html"):
                    assert NOINDEX in resp.text and "canonical" not in resp.text, path
    assert {
        f"/ru/connections/{conn}",
        "/ru/otp",
        "/b24/app",
        "/ru/legal/privacy",
        "/ru/connect/bitrix24",
    } <= seen
    assert (env == "prod") == (not PUBLIC & seen)
    # an address that is no page, and a public page that answers with an error of a form
    assert (await b.http.get("/ru/nope/nope")).headers["x-robots-tag"] == "noindex"
    refused = await b.post("/ru/mail", {"target": "demo:bitrix24"})
    assert refused.status_code >= 400 and refused.headers["x-robots-tag"] == "noindex"
    # the same pages inside a portal's frame
    await install(app, net)
    async with frame(app) as f:
        await open_app(f, net)
        for path in sorted(PUBLIC):
            framed = await f.get(path)
            assert framed.status_code == 200 and NOINDEX in framed.text, path


async def test_robots_forbids_no_page_and_the_sitemap_lists_the_public_ones(
    make: Callable[..., FastAPI],  # noqa: F811
) -> None:
    app = await started(make, "prod")
    robots = await hook(app).get("/robots.txt")
    assert robots.headers["content-type"].startswith("text/plain")
    # a forbidden page would hide its own noindex
    assert re.findall(r"(?m)^Disallow:(.*)$", robots.text) == [""]
    assert f"Sitemap: {ORIGIN}/sitemap.xml" in robots.text
    sitemap = await hook(app).get("/sitemap.xml")
    assert sitemap.status_code == 200 and "xml" in sitemap.headers["content-type"]
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "x": "http://www.w3.org/1999/xhtml"}
    urls = ElementTree.fromstring(sitemap.text).findall("s:url", ns)  # noqa: S314  (our own answer)
    assert {u.findtext("s:loc", "", ns) for u in urls} == {ORIGIN + p for p in PUBLIC}
    for u in urls:
        page = (await hook(app).get(u.findtext("s:loc", "", ns))).text
        links = {x.get("hreflang"): x.get("href") for x in u.findall("x:link", ns)}
        assert head(page)["alternate"] == links
    for path in ("/robots.txt", "/sitemap.xml"):
        assert (await hook(app).head(path)).status_code == 200


async def test_the_stand_has_robots_and_no_sitemap(make: Callable[..., FastAPI]) -> None:  # noqa: F811
    app = await started(make, "stand")
    robots = await hook(app).get("/robots.txt")
    assert robots.status_code == 200 and "Sitemap" not in robots.text
    assert re.findall(r"(?m)^Disallow:(.*)$", robots.text) == [""]
    assert (await hook(app).get("/sitemap.xml")).status_code == 404


async def test_robots_and_the_sitemap_say_the_same_to_everybody(make: Callable[..., FastAPI]) -> None:  # noqa: F811
    app = await started(make, "prod")
    b = Browser(app)
    conn = await b.connect_bitrix24(WEBHOOK)
    for path in ("/robots.txt", "/sitemap.xml"):
        mine, anybody = await b.http.get(path), await hook(app).get(path)
        assert mine.text == anybody.text and "set-cookie" not in anybody.headers
        assert conn not in mine.text and "bitrix24" not in mine.text


def test_a_solution_is_indexed_only_when_it_describes_itself() -> None:
    about = {s.slug: set(s.about) for s in discover()}
    assert about.pop("otp") == set()
    assert about == {slug: {"ru", "en"} for slug in ("contracts", "mail", "orders", "voice", "winback")}
