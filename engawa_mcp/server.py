"""engawa (縁側) — the porch of the house, the side that faces the world.

Your agent has tools for work. This is a porch for it to sit on: read a page
or a feed, check tonight's moon, look at one painting a day. Every upstream
is free and loginless; the only state on disk is a tiny cache. See README.

Tools (15):
    web_read, rss_read,
    shelf, shelf_add, shelf_suggest, shelf_remove,
    sky_tonight, apod, daily_art, arxiv_new, daily_poem, on_this_day,
    hobby_corner, hobby_add, hobby_remove
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import date as date_cls
from datetime import datetime
from urllib.parse import urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup
from mcp.server import MCPServer
from mcp.server.mcpserver import Image

from . import config, feeds, fetching, hobby, net, shelf, sky
from .feeds import err as _err

from . import __version__

log = logging.getLogger("engawa")

mcp = MCPServer(
    name="engawa",
    version=__version__,
    instructions=("engawa: a porch for looking at the world — web pages, RSS, "
                  "a curated feed shelf, a hobby corner (news on topics the "
                  "user picked), tonight's sky, and a few daily delights. "
                  "Public information only, no logins."),
)

# ─── inline images (opt-in) ─────────────────────────────────────
# apod / daily_art can hand the *picture itself* to the model instead of a
# URL. Off by default, deliberately: a URL costs a handful of tokens while an
# image costs roughly 1.5k, and most calls only want the metadata. Anything
# that only reads the URL sees no change at all.

_MAX_INLINE_IMAGE = 6 * 1024 * 1024  # the payload gets base64'd into context
_IMAGE_FORMATS = {"image/jpeg": "jpeg", "image/png": "png",
                  "image/gif": "gif", "image/webp": "webp"}


async def _inline_image(url: str) -> tuple[Image | None, str]:
    """Fetch `url` and wrap it as an MCP `Image`. Returns (image, err)."""
    if not url:
        return None, "this entry has no image URL"
    data, ctype, ierr = await net.get_bytes(url, max_bytes=_MAX_INLINE_IMAGE)
    if data is None:
        return None, ierr
    fmt = _IMAGE_FORMATS.get(ctype)
    if fmt is None:  # some CDNs send octet-stream — sniff the magic bytes
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            fmt = "png"
        elif data[:2] == b"\xff\xd8":
            fmt = "jpeg"
        elif data[:4] == b"GIF8":
            fmt = "gif"
        else:
            return None, f"unsupported image type ({ctype or 'unknown'})"
    return Image(data=data, format=fmt), ""

# The dynamic-render fallback drives one Chromium at a time; serialize so
# concurrent web_read calls don't launch overlapping browsers. Low-concurrency
# use in mind.
_web_read_lock = asyncio.Lock()
_poem_token_lock = asyncio.Lock()


# ─── 1. web_read ─────────────────────────────────────────────────

@mcp.tool()
async def web_read(url: str, offset: int = 0, length: int = 3000) -> dict:
    """Read any web page: give a URL, get title + clean article text + links.

    Two lanes inside: httpx + readability for static pages (fast), and an
    automatic fallback to a real browser render for SPAs (needs the optional
    `engawa-mcp[browser]` extra). Long articles: page through with `offset`,
    watching `total_length`.

    Boundaries:
    - No login state, no history. To "click" a link, call web_read again
      with that link's URL.
    - Login-walled platforms (x.com etc.) won't yield anything useful.

    Args:
        url: full URL (http:// or https://)
        offset: character offset into the article text (for paging)
        length: max characters returned this call (default 3000)

    Returns:
        {ok, title, content, total_length, links (≤10), note}
    """
    def _fail(note: str) -> dict:
        return {"ok": False, "title": "", "content": "", "total_length": 0,
                "links": [], "note": note}

    if re.match(r"https?://(www\.|mobile\.)?(twitter\.com|x\.com)/", url or "", re.I):
        return _fail("x.com sits behind a login wall; engawa reads the open web only")
    guard = await net.url_public_ok(url)
    if guard:
        return _fail(guard)
    offset = max(0, int(offset))
    length = max(200, min(int(length), 20000))
    async with _web_read_lock:
        page = await fetching.open_page(url, offset=offset, length=length)
    if page["total_length"] == 0 and not page["content"]:
        return _fail(page["note"] or "nothing readable at that URL")
    return {
        "ok": True,
        "title": page["title"],
        "content": page["content"],
        "total_length": page["total_length"],
        "links": page["links"][:10],
        "note": page["note"],
    }


# ─── 2. the shelf ────────────────────────────────────────────────

@mcp.tool(name="shelf")
async def shelf_list(tag: str = "") -> dict:
    """The engawa shelf: curated feed sources (name / one-liner / tags).
    Feed a name straight into rss_read.

    Two layers: built-in picks that ship with the package, plus whatever you
    add with shelf_add.

    Args:
        tag: filter to one shelf tag — science / ocean / longform /
             architecture / wonder / hobby. Empty = everything.

    Returns:
        {ok, tags, entries: [{name, title, url, tags, note, picked_by, source}], note}
    """
    tag = (tag or "").strip().lower()
    if tag and tag not in shelf.TAGS:
        return _err(f"unknown tag; choose from: {', '.join(shelf.TAGS)}",
                    tags=list(shelf.TAGS), entries=[])
    merged, merr = shelf.merged()
    entries = [shelf.entry_view(n, e) for n, e in merged.items()
               if not tag or tag in e.get("tags", [])]
    note = "call rss_read(feed_url=name) to read one" if entries else "this tag is still empty"
    if merr:
        note = f"⚠ {merr}. " + note
    return {"ok": True, "tags": list(shelf.TAGS), "entries": entries, "note": note}


@mcp.tool()
async def shelf_add(url: str, name: str = "", note: str = "", tags: str = "",
                    picked_by: str = "") -> dict:
    """Add a source to the shelf. Give any site address — if it is already a
    feed it is used as-is; otherwise its RSS/Atom feed is discovered
    (page-declared <link> first, common paths as fallback) and verified with
    a real fetch before anything is saved.

    Args:
        url: full http(s) address of a site or feed (e.g. https://nautil.us)
        name: shelf name (optional; lowercase letters/digits/hyphens, 2-40
              chars; empty = derived from the domain, collisions get -2)
        note: one-line description (optional)
        tags: comma-separated, from science/ocean/longform/architecture/wonder/hobby
              (hobby = also shown in hobby_corner)
        picked_by: free-form provenance — who asked for this source (optional)

    Returns:
        {ok, name, feed_title, feed_url, note}
    """
    name = (name or "").strip().lower()
    if name and not shelf.NAME_RE.match(name):
        return _err("name must be lowercase letters/digits/hyphens, 2-40 chars",
                    name=name, feed_title="", feed_url="")
    if name and name in shelf.BUILTIN:
        return _err(f"'{name}' is a built-in shelf name; pick another",
                    name=name, feed_title="", feed_url="")
    tag_list = [t.strip().lower() for t in (tags or "").split(",") if t.strip()]
    bad = [t for t in tag_list if t not in shelf.TAGS]
    if bad:
        return _err(f"unknown tags {bad}; choose from: {', '.join(shelf.TAGS)}",
                    name=name, feed_title="", feed_url="")
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url          # accept bare "nautil.us" too
    host = (httpx.URL(url).host or "") if re.match(r"^https?://", url, re.I) else ""
    if not host or ("." not in host and host != "localhost"):
        # A dotless "host" is almost always a shelf name passed by mistake.
        return _err("url must be a full site address (like https://nautil.us), "
                    "not a shelf name", name=name, feed_title="", feed_url="")
    feed_url, probe, derr = await shelf.discover_feed(url)
    if not feed_url or probe is None:
        return _err(f"not added: {derr}", name=name, feed_title="", feed_url="")
    try:
        async with shelf.transaction("shelf", shelf.lock):
            user, lerr = shelf.user_load()
            if lerr:  # refuse writes while the file is unhealthy — saving would drop records
                return _err(f"not added: {lerr}", name=name, feed_title="", feed_url=feed_url)
            # Same-feed dedup regardless of layer or whether a name was given.
            nf = shelf.norm_feed_url(feed_url)
            hit_builtin = next((k for k, v in shelf.BUILTIN.items()
                                if shelf.norm_feed_url(v["url"]) == nf), None)
            if hit_builtin:
                return _err(f"already on the built-in shelf as '{hit_builtin}'",
                            name=hit_builtin, feed_title=probe.get("feed_title", ""),
                            feed_url=feed_url)
            same_user = next((k for k, v in user.items()
                              if shelf.norm_feed_url(v.get("url", "")) == nf), None)
            if same_user and name and name != same_user:
                return _err(f"already on the shelf as '{same_user}'; use that name to update",
                            name=same_user, feed_title=probe.get("feed_title", ""),
                            feed_url=feed_url)
            if not name:
                # Derive from the address the caller gave, not the feed host — a
                # site served through FeedBurner should not be named "feedburner".
                name = same_user or shelf.auto_name(url, set(user) | set(shelf.BUILTIN))
            existed = name in user
            user[name] = {"title": probe.get("feed_title") or name, "url": feed_url,
                          "tags": tag_list, "note": (note or "")[:200],
                          "picked_by": re.sub(r"\s+", " ", str(picked_by or "")).strip()[:shelf.PICKED_BY_MAX]}
            try:
                shelf.user_save(user)
            except OSError as e:
                return _err(f"couldn't write the shelf ({type(e).__name__}) — "
                            "check ENGAWA_CACHE_DIR is writable",
                            name=name, feed_title="", feed_url=feed_url)
    except shelf.WriteBlocked as e:
        return _err(f"not added: {e}", name=name, feed_title="", feed_url=feed_url)
    return {"ok": True, "name": name, "feed_title": probe.get("feed_title", ""),
            "feed_url": feed_url, "note": "updated" if existed else "added"}


@mcp.tool()
async def shelf_suggest(tag: str = "") -> dict:
    """A second ring of verified sources that are not on the default shelf.
    Like any of them? shelf_add(url=its url, name=its name).

    Args:
        tag: filter to one shelf tag, empty = everything

    Returns:
        {ok, tags, entries: [{name, title, url, tags, note, on_shelf}], note}
        on_shelf=True means it is already on your shelf (same name or url).
    """
    tag = (tag or "").strip().lower()
    if tag and tag not in shelf.TAGS:
        return _err(f"unknown tag; choose from: {', '.join(shelf.TAGS)}",
                    tags=list(shelf.TAGS), entries=[])
    merged, _merr = shelf.merged()
    on_names = set(merged)
    on_urls = {e.get("url") for e in merged.values()}
    entries = []
    for n, e in shelf.SUGGEST.items():
        if tag and tag not in e["tags"]:
            continue
        entries.append({"name": n, "title": e["title"], "url": e["url"],
                        "tags": list(e["tags"]), "note": e["note"],
                        "on_shelf": (n in on_names or e["url"] in on_urls)})
    return {"ok": True, "tags": list(shelf.TAGS), "entries": entries,
            "note": ("like one? shelf_add(url=its url, name=its name)"
                     if entries else "no suggestions under this tag")}


@mcp.tool()
async def shelf_remove(name: str) -> dict:
    """Remove a user-added source from the shelf (built-ins cannot be removed).

    Args:
        name: shelf name

    Returns:
        {ok, name, note}
    """
    name = (name or "").strip().lower()
    try:
        async with shelf.transaction("shelf", shelf.lock):
            user, lerr = shelf.user_load()
            if lerr:  # same rule as shelf_add: no writes while the file is unhealthy
                return _err(f"not removed: {lerr}", name=name)
            if name in user:  # user layer first: shadowed hand-edited records stay removable
                del user[name]
                try:
                    shelf.user_save(user)
                except OSError as e:
                    return _err(f"couldn't write the shelf ({type(e).__name__}) — "
                                "check ENGAWA_CACHE_DIR is writable", name=name)
                return {"ok": True, "name": name, "note": "removed"}
    except shelf.WriteBlocked as e:
        return _err(f"not removed: {e}", name=name)
    if name in shelf.BUILTIN:
        return _err(f"'{name}' is built-in and cannot be removed", name=name)
    return _err(f"nothing on the shelf named '{name}'", name=name)


# ─── 3. rss_read ─────────────────────────────────────────────────

@mcp.tool()
async def rss_read(feed_url: str, limit: int = 10) -> dict:
    """Read any RSS/Atom feed: latest entries as a list.

    The discovery half of a browse loop: spot an interesting entry, then
    web_read its link for the full text. Also accepts shelf names (see the
    shelf tool), e.g. rss_read("aeon").

    Args:
        feed_url: full feed URL, or a shelf name
        limit: max entries returned (default 10)

    Returns:
        {ok, feed_title, entries: [{title, link, published, summary}], note}
    """
    feed_url, rerr = shelf.resolve(feed_url)
    if rerr:
        return _err(rerr, feed_title="", entries=[])
    return await feeds.read_feed(feed_url, limit=limit)


# ─── 4. sky_tonight ──────────────────────────────────────────────

@mcp.tool()
async def sky_tonight(date: str = "") -> dict:
    """Tonight's sky: moon phase, illumination, moonrise/set, sunset, next
    full/new moon, and which naked-eye planets are up at 21:00.

    Computed locally (set ENGAWA_LAT / ENGAWA_LON for your location) — the
    one tool here that never touches the network.

    Args:
        date: "YYYY-MM-DD"; empty = today (local timezone)

    Returns:
        {ok, date, moon_phase, moon_illumination, moonrise, moonset, sunset,
         next_full_moon, next_new_moon, planets_2100}
    """
    try:
        day = (date_cls.fromisoformat(date) if date
               else datetime.now(config.local_tz()).date())
    except ValueError:
        return _err(f"date must be YYYY-MM-DD, got: {date!r}")
    return {"ok": True, **sky.compute(day)}


# ─── 5. apod ─────────────────────────────────────────────────────
# Source = Beijing Planetarium's 每日一图, the official simplified-Chinese
# translation of NASA APOD (listed as such on NASA's own mirror page). NASA's
# api.nasa.gov is unreachable from mainland networks; the planetarium mirrors
# the text and hosts the image domestically, no key needed.

_BJP_BASE = "https://www.bjp.org.cn"
_BJP_APOD_LIST = f"{_BJP_BASE}/APOD/list.shtml"

_APOD_LIST_RE = re.compile(
    r'(\d{4}-\d{2}-\d{2})：</span><a href="(/APOD/[^"]+)" title="([^"]*)"')
_APOD_IMG_RE = re.compile(r'<img[^>]*src="(/uploads/[^"]+)"')
_APOD_EXPL_RE = re.compile(r"说明[：:](.*?)</p>", re.S)


def _apod_list_entries(html: str) -> list[dict]:
    """Date-descending [{date, href, title}] from the list page."""
    return [{"date": d, "href": h, "title": t}
            for d, h, t in _APOD_LIST_RE.findall(html)]


def _apod_image(html: str) -> str:
    """First /uploads/… image URL, as the full-size original (drop the
    `.thumb.<ext>` suffix the page uses for its inline thumbnail)."""
    for src in _APOD_IMG_RE.findall(html):
        return re.sub(r"\.thumb\.\w+$", "", _BJP_BASE + src)
    return ""


def _apod_explanation(html: str) -> str:
    """The Chinese explanation, from `说明：…` up to its closing tag."""
    m = _APOD_EXPL_RE.search(html)
    if not m:
        return ""
    txt = re.sub(r"<[^>]+>", "", m.group(1))
    return re.sub(r"\s+", " ", txt).strip()[:1200]


@mcp.tool()
async def apod(date: str = "", with_image: bool = False):
    """每日一天文图 (Astronomy Picture of the Day), via the Beijing
    Planetarium's official simplified-Chinese mirror of NASA APOD.

    Args:
        date: "YYYY-MM-DD"; empty = today. The mirror is not strictly daily —
              if that date has no picture, the note names the latest available.
        with_image: **Default false — you get the title, the Chinese
              explanation and the image URL. That is the cheapest option and
              is enough most of the time.**
              Set it to **true when you actually want to look at the picture
              yourself** — to describe what is in the frame, to notice a
              detail, to look at it together with the person you are talking
              to. The picture itself then comes back with the result.
              It costs noticeably more context than a URL, so don't leave it on.

    Returns:
        with_image=false → {ok, title, date, explanation, url, hdurl, media_type, note}
        with_image=true  → [that same JSON as text, plus the image itself]
    """
    if date:
        try:
            date_cls.fromisoformat(date)
        except ValueError:
            return _err(f"date must be YYYY-MM-DD, got: {date!r}")

    html, gerr = await net.get_html(_BJP_APOD_LIST, timeout=20.0)
    if html is None:
        return _err(f"Beijing Planetarium APOD unreachable: {gerr}")

    entries = _apod_list_entries(html)
    if not entries:
        return _err("could not parse the Beijing Planetarium APOD list page")

    if date:
        target = next((e for e in entries if e["date"] == date), None)
        if target is None:
            return _err(f"no picture for {date}; the mirror skips some days "
                        f"(latest is {entries[0]['date']})")
    else:
        target = entries[0]

    detail, gerr2 = await net.get_html(_BJP_BASE + target["href"], timeout=20.0)
    if detail is None:
        return _err(f"Beijing Planetarium APOD page unreachable: {gerr2}")

    image = _apod_image(detail)
    result = {
        "ok": True,
        "title": target["title"],
        "date": target["date"],
        "explanation": _apod_explanation(detail),
        "url": image,
        "hdurl": image,
        "media_type": "image",
        "note": "北京天文馆 · NASA 每日一天文图简体中文版",
    }
    if not with_image:
        return result
    img, ierr = await _inline_image(image)
    if img is None:
        result["note"] += f" ｜ 图片内联失败（{ierr}），请改用上面的网址"
        return result
    return [json.dumps(result, ensure_ascii=False), img]


# ─── 6. daily_art ────────────────────────────────────────────────
# Source = Cleveland Museum of Art Open Access (CC0, no key). Don't switch
# back to the Art Institute of Chicago: its metadata API is open, but the
# whole www.artic.edu domain (IIIF images and artwork pages included) sits
# behind a Cloudflare browser challenge, so every URL it yields is a dead
# link for anything that isn't a real browser (verified 2026-08-24).

_CMA_BASE = "https://openaccess-api.clevelandart.org/api/artworks/"
_CMA_FILTERS = [("cc0", "1"), ("has_image", "1")]


def _art_pick_index(day: date_cls, page_size: int, page_count: int) -> tuple[int, int]:
    """Deterministic (page, index) from the date — everyone who asks on the
    same day sees the same painting. That is what makes it 'daily'."""
    seed = day.toordinal()
    return (seed * 31 % page_count) + 1, seed * 7 % page_size


def _cma_image_url(art: dict) -> str:
    return ((art.get("images") or {}).get("web") or {}).get("url", "")


@mcp.tool()
async def daily_art(keyword: str = "", with_image: bool = False):
    """One artwork a day from the Cleveland Museum of Art's CC0 open-access
    collection (no API key needed).

    Without a keyword: the piece of the day (date-seeded, so repeat calls on
    the same day return the same artwork). With a keyword: search instead
    (English terms hit best — "monet", "cat", "moon").

    Args:
        keyword: English search term; empty = the piece of the day.
        with_image: **Default false — you get the metadata and the image URL,
              which is cheapest and enough most of the time.**
              Set it to **true when you actually want to look at the painting
              yourself** — to see the colours and composition, to describe
              what is actually depicted, to look at it together with the
              person you are talking to. The picture itself then comes back
              with the result.
              It costs noticeably more context than a URL, so don't leave it on.

    Returns:
        with_image=false → {ok, title, artist, date, medium, image_url, page_url, note}
        with_image=true  → [that same JSON as text, plus the image itself]
    """
    page_size = 10
    params = list(_CMA_FILTERS) + [("limit", str(page_size))]
    if keyword:
        params.append(("q", keyword))
    else:
        page, _ = _art_pick_index(datetime.now(config.local_tz()).date(), page_size, 90)
        params.append(("skip", str((page - 1) * page_size)))
    data, gerr = await net.get_json(_CMA_BASE, params=params, timeout=20.0)
    if data is None:
        return _err(f"Cleveland Museum of Art API unreachable: {gerr}")
    arts = [a for a in data.get("data", []) if _cma_image_url(a)]
    if not arts:
        return _err("no open-access artworks with images found"
                    + (f" (keyword={keyword!r})" if keyword else ""))
    if keyword:
        art = arts[0]
    else:
        _, idx = _art_pick_index(datetime.now(config.local_tz()).date(), len(arts), 90)
        art = arts[idx % len(arts)]
    result = {
        "ok": True,
        "title": art.get("title", ""),
        "artist": "; ".join(c.get("description", "") for c in art.get("creators", [])
                            if c.get("description")),
        "date": art.get("creation_date", ""),
        "medium": art.get("technique", ""),
        "image_url": _cma_image_url(art),
        "page_url": art.get("url", ""),
        "note": "",
    }
    if not with_image:
        return result
    img, ierr = await _inline_image(result["image_url"])
    if img is None:
        result["note"] = f"图片内联失败（{ierr}），请改用上面的 image_url"
        return result
    return [json.dumps(result, ensure_ascii=False), img]


# ─── 7. arxiv_new ────────────────────────────────────────────────

@mcp.tool()
async def arxiv_new(category: str = "cs.AI", limit: int = 8) -> dict:
    """Newest arXiv papers in a category: title + authors + abstract.

    Args:
        category: arXiv category, e.g. cs.AI / cs.CL / astro-ph.EP / math.HO
        limit: max papers returned (default 8)

    Returns:
        {ok, category, papers: [{title, authors, summary, link, published}], note}
    """
    if not re.fullmatch(r"[a-z-]+(\.[A-Za-z-]+)?", category):
        return _err(f"malformed category: {category!r} (examples: cs.AI / astro-ph.EP)",
                    papers=[])
    params = {
        "search_query": f"cat:{category}",
        "sortBy": "submittedDate", "sortOrder": "descending",
        "max_results": str(max(1, min(limit, 20))),
    }
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get("https://export.arxiv.org/api/query",
                                    params=params, headers=net.UA)
        if resp.status_code != 200:
            return _err(f"arXiv HTTP {resp.status_code}", papers=[])
        parsed = feedparser.parse(resp.content)
    except httpx.TimeoutException:
        return _err("arXiv timed out", papers=[])
    except Exception as e:  # noqa: BLE001
        return _err(f"arXiv failed: {type(e).__name__}", papers=[])
    papers = []
    for e in parsed.entries:
        authors = [a.get("name", "") for a in e.get("authors", [])]
        papers.append({
            "title": net.strip_html(e.get("title", ""), 250),
            "authors": ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""),
            "summary": net.strip_html(e.get("summary", ""), 400),
            "link": e.get("link", ""),
            "published": e.get("published", "")[:10],
        })
    if not papers:
        return _err(f"zero results for category {category} (typo in the category?)",
                    papers=[])
    return {"ok": True, "category": category, "papers": papers, "note": ""}


# ─── 8. daily_poem ───────────────────────────────────────────────

def _poem_token_path():
    return config.CACHE_DIR / "jinrishici_token.json"


async def _poem_token(client: httpx.AsyncClient) -> tuple[str, str]:
    """Jinrishici token: an anonymous, registration-free rate-limit ticket
    (not an account). Fetched on first use, cached on disk. A failed cache
    write only logs — next call re-fetches, harmless. Returns (token, err)."""
    async with _poem_token_lock:
        p = _poem_token_path()
        try:
            cached = json.loads(p.read_text())
            if cached.get("token"):
                return cached["token"], ""
        except (OSError, ValueError):
            pass
        last = "token fetch failed"
        for attempt in (0, 1):
            if attempt:
                await asyncio.sleep(0.4)
            try:
                resp = await client.get("https://v2.jinrishici.com/token",
                                        headers=net.UA)
                if resp.status_code != 200:
                    last = f"token fetch HTTP {resp.status_code}"
                    continue
                token = resp.json().get("data", "")
            except Exception as e:  # noqa: BLE001
                last = f"token fetch failed: {type(e).__name__}"
                continue
            if isinstance(token, str) and token:
                break
            last = "token fetch failed: empty response"
        else:
            return "", last
        if not isinstance(token, str) or not token:
            return "", last
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"token": token}))
            os.replace(tmp, p)  # atomic; no half-written files
        except OSError as e:
            log.warning("poem token cache write failed (will re-fetch next time): %s", e)
        return token, ""


# Browser headers for the two poem-page scrapers below: zgshige.cn drops the
# package UA outright (connection closed), poets.org serves either way —
# both are ordinary HTML pages, not feeds.
_POEM_PAGE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


async def _poem_classical() -> dict:
    """今日诗词 (jinrishici): one line of classical Chinese poetry matched to
    the season and hour, with its source poem in full.

    The API sits behind Cloudflare with several origin IPs, and some of them
    intermittently answer HTTP 522 with an empty body (seen from the Singapore
    VPS — a single attempt can fail at random with JSONDecodeError). So:
    retry /sentence once, then fall back to the token-free /one.json, which
    returns the same {data: {content, origin: {...}}} shape.
    """
    last = "no attempt made"
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        token, terr = await _poem_token(client)
        if token:
            for attempt in (0, 1):
                if attempt:
                    await asyncio.sleep(0.4)
                try:
                    resp = await client.get(
                        "https://v2.jinrishici.com/sentence",
                        headers={**net.UA, "X-User-Token": token})
                    if resp.status_code != 200:
                        last = f"HTTP {resp.status_code}"
                        continue
                    body = resp.json()
                except httpx.TimeoutException:
                    last = "timed out"
                    continue
                except Exception as e:  # noqa: BLE001
                    last = type(e).__name__
                    continue
                if body.get("status") != "success":
                    last = f"returned an error: {str(body)[:120]}"
                    continue
                out = _poem_classical_shape(body.get("data", {}))
                if out is not None:
                    return out
                last = "empty poem data"
        else:
            last = terr or "no token"
        # Fallback: token-free endpoint, same payload shape
        for attempt in (0, 1):
            if attempt:
                await asyncio.sleep(0.4)
            try:
                resp = await client.get("https://v2.jinrishici.com/one.json",
                                        headers=net.UA)
            except Exception as e:  # noqa: BLE001
                last = last + f"; one.json {type(e).__name__}"
                continue
            if resp.status_code != 200:
                last = last + f"; one.json HTTP {resp.status_code}"
                continue
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                last = last + "; one.json non-JSON"
                continue
            if body.get("status") != "success":
                last = last + "; one.json error"
                continue
            out = _poem_classical_shape(body.get("data", {}))
            if out is not None:
                return out
            last = last + "; one.json empty data"
    return _err(f"jinrishici failed: {last}")


def _poem_classical_shape(data: dict) -> dict | None:
    origin = data.get("origin") or {}
    lines = origin.get("content") or []
    if not data.get("content") or not lines:
        return None
    return {
        "ok": True,
        "kind": "classical",
        "sentence": data.get("content", ""),
        "title": origin.get("title", ""),
        "dynasty": origin.get("dynasty", ""),
        "author": origin.get("author", ""),
        "full": "\n".join(lines),
        "note": "",
    }


async def _poem_modern() -> dict:
    """读首诗再睡觉 (bedtimepoem.com): a daily modern poem in Chinese —
    contemporary Chinese poets and Chinese translations of Western poets
    (the post usually credits 作者 / 翻译 and carries a short closing note).
    Full post text is in the feed's content:encoded, so no page fetch needed.
    """
    feed_url = "https://bedtimepoem.com/feed/"
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(feed_url, headers=_POEM_PAGE_HEADERS)
        if resp.status_code != 200:
            return _err(f"bedtimepoem feed returned HTTP {resp.status_code}")
        parsed = feedparser.parse(resp.content)
    except httpx.TimeoutException:
        return _err("bedtimepoem timed out")
    except Exception as e:  # noqa: BLE001
        return _err(f"bedtimepoem failed: {type(e).__name__}")
    if not parsed.entries:
        return _err("bedtimepoem feed has no entries")
    first = parsed.entries[0]
    title = net.strip_html(first.get("title", ""), 200)
    link = first.get("link", "")
    published = (first.get("published", "") or "")[:10]

    raw = ""
    if first.get("content"):
        raw = first["content"][0].get("value", "") or ""
    if not raw:
        raw = first.get("summary", "") or ""
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    text = soup.get_text("\n")
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return _err("bedtimepoem: entry text is empty")
    full = "\n".join(lines)
    if len(full) > 6000:
        full = full[:6000].rstrip() + "\n…（完整内容见链接）"

    author = ""
    translator = ""
    m = re.search(r"作者\s*[/／]\s*([^\n]+)", full)
    if m:
        author = m.group(1).strip()[:80]
    m = re.search(r"翻译\s*[/／]\s*([^\n]+)", full)
    if m:
        translator = m.group(1).strip()[:80]
    return {
        "ok": True,
        "kind": "modern",
        "sentence": lines[0],
        "title": title,
        "author": author,
        "translator": translator,
        "full": full,
        "link": link,
        "date": published,
        "source": "读首诗再睡觉 · bedtimepoem.com",
        "note": "",
    }


async def _poem_world() -> dict:
    """Poets.org Poem-a-Day (Academy of American Poets): an English poem,
    new every day. Original-language text only — no translation is attached,
    on purpose: reading it with the agent is the point."""
    page_url = "https://poets.org/poem-a-day"
    html, err = await net.get_html(page_url, timeout=20.0,
                                   headers=_POEM_PAGE_HEADERS)
    if html is None:
        return _err(f"poets.org unreachable: {err}")
    soup = BeautifulSoup(html, "html.parser")
    title_el = soup.select_one(".daily-poem__poem-title a[href^='/poem/']")
    if title_el is None:
        return _err("poets.org: daily poem not found")
    link = urljoin("https://poets.org", title_el["href"])
    date_m = re.search(r"Originally published in Poem-a-Day on "
                       r"([A-Z][a-z]+ \d{1,2}, \d{4})", html)
    date = date_m.group(1) if date_m else ""

    page, perr = await net.get_html(link, timeout=20.0,
                                    headers=_POEM_PAGE_HEADERS)
    if page is None:
        return _err(f"poets.org poem unreachable: {perr}")
    art = BeautifulSoup(page, "html.parser")
    heading = art.find("h1")
    title = (heading.get_text(" ", strip=True) if heading
             else title_el.get_text(strip=True))
    byline = art.select_one("[data-byline-author-name]")
    author = byline.get_text(strip=True) if byline else ""
    body = art.select_one(".field--body") or art.select_one(".poem__body")
    if body is None:
        return _err("poets.org: poem body not found")
    for br in body.find_all("br"):
        br.replace_with("\n")
    text = body.get_text()
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return _err("poets.org: poem text is empty")
    return {
        "ok": True,
        "kind": "world",
        "sentence": lines[0],
        "title": title,
        "author": author,
        "full": "\n".join(lines),
        "link": link,
        "date": date,
        "source": "Academy of American Poets · Poem-a-Day",
        "note": "",
    }


@mcp.tool()
async def daily_poem(kind: str = "classical") -> dict:
    """One poem a day, from three shelves.

    - "classical" (default): a line of classical Chinese poetry matched to
      the season and hour, with its source poem in full — Jinrishici (今日诗词).
    - "modern": today's post from 读首诗再睡觉 (bedtimepoem.com) — a modern
      poem in Chinese: contemporary Chinese poets and Chinese translations of
      Western poets (with 作者 / 翻译 credits and a short note).
    - "world": today's Poem-a-Day from the Academy of American Poets
      (poets.org) — a contemporary poem in English. Read it together and
      talk about it; translate lines when the user wants Chinese.

    Args:
        kind: "classical" | "modern" | "world" (default "classical")

    Returns:
        classical: {ok, kind, sentence, title, dynasty, author, full, note}
        modern:    {ok, kind, sentence, title, author, translator, full, link, date, source, note}
        world:     {ok, kind, sentence, title, author, full, link, date, source, note}
    """
    k = (kind or "classical").strip().lower()
    if k == "classical":
        return await _poem_classical()
    if k == "modern":
        return await _poem_modern()
    if k == "world":
        return await _poem_world()
    return _err(f"unknown poem kind {kind!r} — use classical, modern or world")


# ─── 9. on_this_day ──────────────────────────────────────────────

@mcp.tool()
async def on_this_day(lang: str = "en", limit: int = 8) -> dict:
    """Wikipedia's curated "on this day" events.

    Note: this Wikipedia API serves a subset of languages (en/de/fr/es/pt/ru
    and a few more); unsupported languages 404.

    Args:
        lang: Wikipedia language code (default en)
        limit: max events returned (default 8)

    Returns:
        {ok, date, events: [{year, text}], note}
    """
    if not re.fullmatch(r"[a-z]{2,8}", lang):
        return _err(f"malformed language code: {lang!r}", events=[])
    now = datetime.now(config.local_tz())
    url = (f"https://{lang}.wikipedia.org/api/rest_v1/feed/onthisday/selected"
           f"/{now.month:02d}/{now.day:02d}")
    data, gerr = await net.get_json(url, timeout=15.0)
    if data is None:
        note = f"Wikipedia ({lang}) unreachable: {gerr}"
        if gerr == "HTTP 404":
            note += " — this language may not support the API; try lang='en'"
        return _err(note, events=[])
    events = [{"year": e.get("year"), "text": e.get("text", "")}
              for e in data.get("selected", [])[: max(1, min(limit, 20))]]
    return {"ok": True, "date": now.strftime("%m-%d"), "events": events, "note": ""}


# ─── 10. the hobby corner ────────────────────────────────────────

@mcp.tool()
async def hobby_corner(topic: str = "", per_topic: int = 3) -> dict:
    """News on the user's own hobbies: the latest few items for each topic
    they picked (hobby_add), plus shelf sources tagged "hobby".

    Keyword topics are matched by Bing News, newest first. Near-identical
    headlines about the same story are merged (also_reported counts the
    extras); headlines containing a topic's exclude words are dropped. Every
    url is the publisher's own page — pass it to web_read for the full text.
    A source that fails says why on its own row; the others still return.

    Args:
        topic: only this topic or hobby-tagged shelf name (empty = all)
        per_topic: items per topic/source, 1-10 (default 3)

    Returns:
        {ok, hobbies: [{topic, kind: "keyword"|"site", ok, note,
          items: [{title, url, site, published, summary, also_reported}]}], note}
    """
    per = max(1, min(int(per_topic or 3), hobby.PER_SOURCE_MAX))
    return await hobby.corner(per, (topic or "").strip())


@mcp.tool()
async def hobby_add(topic: str, exclude: str = "", picked_by: str = "") -> dict:
    """Add a hobby topic to the hobby corner (or update its exclude words).
    The topic is checked with one real Bing News fetch before it is saved;
    the receipt shows what that fetch found, so you can judge whether the
    keyword matches what the user means.

    Args:
        topic: a keyword in any language, e.g. "sourdough", "大熊猫", "編み物"
               (max 40 characters)
        exclude: comma-separated words; headlines containing any of them are
                 dropped (e.g. "债券, 基金" for 熊猫). Matched locally on the
                 headline text. Replaces the topic's previous exclude list.
        picked_by: free-form provenance — who asked for this topic (optional)

    Returns:
        {ok, topic, exclude, sample: [{title, site}], topics, note}
    """
    t, terr = hobby.clean_topic(topic)
    if terr:
        return _err(terr, topic=topic or "", exclude=[], sample=[], topics=[])
    words, eerr = hobby.parse_exclude(exclude)
    if eerr:
        return _err(eerr, topic=t, exclude=[], sample=[], topics=[])
    probe = await hobby.probe_topic(t)
    if not probe["ok"]:
        return _err(f"not added: {probe['note']}", topic=t, exclude=words,
                    sample=[], topics=[])
    try:
        async with shelf.transaction("hobbies", hobby.lock):
            topics, lerr = hobby.load()
            if lerr:
                return _err(f"not added: {lerr}", topic=t, exclude=words, sample=[], topics=[])
            i = hobby.find(topics, t)
            rec = {"topic": t, "exclude": words,
                   "picked_by": re.sub(r"\s+", " ", str(picked_by or "")).strip()[:hobby.PICKED_BY_MAX],
                   "added": hobby.today()}
            if i >= 0:
                rec["added"] = topics[i].get("added", rec["added"])
                topics[i] = rec
            elif len(topics) >= hobby.TOPICS_MAX:
                return _err(f"not added: the corner holds at most {hobby.TOPICS_MAX} topics; "
                            "hobby_remove one first", topic=t, exclude=words, sample=[],
                            topics=[x["topic"] for x in topics])
            else:
                topics.append(rec)
            try:
                hobby.save(topics)
            except OSError as e:
                return _err(f"couldn't write hobbies.json ({type(e).__name__}) — "
                            "check ENGAWA_CACHE_DIR is writable", topic=t, exclude=words,
                            sample=[], topics=[])
    except shelf.WriteBlocked as e:
        return _err(f"not added: {e}", topic=t, exclude=words, sample=[], topics=[])
    items = [it for it in probe["items"] if not hobby.excluded(it["title"], words)]
    sample = [{"title": it["title"], "site": it["site"]} for it in items[:5]]
    note = "updated" if i >= 0 else "added"
    if not sample:
        note += "; no recent news for it right now — it stays in the corner and will show up when there is"
    if probe.get("note"):
        note += f"; {probe['note']}"
    return {"ok": True, "topic": t, "exclude": words, "sample": sample,
            "topics": [x["topic"] for x in topics], "note": note}


@mcp.tool()
async def hobby_remove(topic: str) -> dict:
    """Remove a hobby topic from the hobby corner. (Hobby-tagged shelf sites
    are removed with shelf_remove.)

    Args:
        topic: the topic as listed by hobby_corner

    Returns:
        {ok, topic, topics, note}
    """
    try:
        async with shelf.transaction("hobbies", hobby.lock):
            topics, lerr = hobby.load()
            if lerr:
                return _err(f"not removed: {lerr}", topic=topic or "", topics=[])
            i = hobby.find(topics, topic or "")
            if i < 0:
                return _err(f"no hobby topic named '{topic}'", topic=topic or "",
                            topics=[x["topic"] for x in topics])
            gone = topics.pop(i)
            try:
                hobby.save(topics)
            except OSError as e:
                return _err(f"couldn't write hobbies.json ({type(e).__name__})",
                            topic=gone["topic"], topics=[])
    except shelf.WriteBlocked as e:
        return _err(f"not removed: {e}", topic=topic or "", topics=[])
    return {"ok": True, "topic": gone["topic"], "topics": [x["topic"] for x in topics],
            "note": "removed"}
