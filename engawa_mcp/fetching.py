"""Page fetching and article extraction for web_read.

Two-lane design: httpx + readability first (covers most article pages in
milliseconds), and if the extracted text is suspiciously short — the classic
SPA signature — fall back to a real browser render via Playwright.

Playwright is an optional extra (the `[browser]` extra, see README; then
`playwright install chromium`). Without it the static lane still works and
SPA pages report why they came back thin.
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import quote, urljoin, urlparse

import feedparser
import httpx
from bs4 import BeautifulSoup
from readability import Document

from . import feeds, net

# A browser-ish UA for the static lane; plenty of sites serve bots a stub.
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
}

# Static text shorter than this ⇒ probably an SPA shell, try the browser lane.
SPA_CONTENT_THRESHOLD = 500
MAX_LINKS = 20
PAGE_MAX_BYTES = 20 * 1024 * 1024        # per-response cap, streamed in
AGGREGATE_MAX_BYTES = 64 * 1024 * 1024   # per-render cap across all requests
READER_MAX_BYTES = 8 * 1024 * 1024       # reader-proxy response cap

# Production Chromium hardening — module-level so tests pin the real launch
# configuration instead of a copy that could drift.
CHROMIUM_ARGS = [
    # WebRTC can emit STUN over UDP without ever hitting the route layer — a
    # direct network path around the guard. With no proxy configured, this
    # policy silences it (probe-verified: ICE gathering yields zero candidates).
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    # QUIC would let WebTransport talk UDP around the guard.
    "--disable-quic",
    # The renderer needs no DNS at all — every fetch is fulfilled from our
    # side. Mapping every name to NXDOMAIN kills speculative networking
    # (DNS prefetch, preconnect) and anything else that might slip past the
    # route layer by name. Routed+fulfilled requests never resolve, so this
    # costs nothing.
    "--host-resolver-rules=MAP * ~NOTFOUND",
]

# Belt to the flags' braces: remove the WebRTC/WebTransport entry points from
# every document in the context. The IP-handling policy already blocks the
# UDP path; this also closes TURN-over-TCP by leaving no API to reach it.
WEBRTC_KILL_SCRIPT = """
for (const k of ["RTCPeerConnection", "webkitRTCPeerConnection",
                 "RTCIceGatherer", "WebTransport"]) {
  try {
    Object.defineProperty(window, k,
      {value: undefined, configurable: false, writable: false});
  } catch (e) {}
}
"""

# Test seam: injected into guarded_get so the static lane's redirect handling
# is testable with httpx.MockTransport. None in production.
_TRANSPORT_FOR_TESTS = None


async def _fetch_static(url: str) -> tuple[str, str, bool]:
    """Fetch raw HTML through the guarded, DNS-pinned lane (net.guarded_get):
    every redirect hop is vetted before it is followed. Returns
    (html, error_note, renderable); empty html = failure, and renderable=False
    means the browser lane won't help either (a PDF or image is not a page)."""
    try:
        resp, err = await net.guarded_get(url, timeout=20.0,
                                          headers=BROWSER_HEADERS,
                                          max_bytes=PAGE_MAX_BYTES,
                                          transport=_TRANSPORT_FOR_TESTS)
    except httpx.TimeoutException:
        return "", "static fetch timed out", True
    except Exception as e:  # noqa: BLE001
        return "", f"static fetch failed: {type(e).__name__}", True
    if resp is None:
        return "", err or "static fetch failed", True
    if resp.status_code != 200:
        return "", f"HTTP {resp.status_code}", True
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype and not any(t in ctype for t in ("html", "xml", "text")):
        # Content-type says binary (PDF, image, zip…). The browser lane can't
        # help — a PDF triggers a download, not a page — so don't waste a
        # Chromium launch. But some misconfigured servers send real HTML as
        # application/octet-stream; sniff the first bytes before giving up.
        head = (resp.content or b"")[:512].lstrip().lower()
        if not head.startswith((b"<!doctype", b"<html")):
            return "", f"not a readable web page (content-type: {ctype.split(';')[0].strip()})", False
    return resp.text, "", True


async def _fetch_dynamic(url: str) -> tuple[str, str]:
    """Render with a headless Chromium (Playwright). Returns (html, error_note).

    The context is ephemeral — no profile directory, so no cookies, history,
    or cache survive the call and "stateless" stays literally true.

    Guard posture in this lane: the browser never touches the network. Every
    request the page makes (navigation, subresources, popups, workers' HTTP)
    is intercepted and performed by the same DNS-pinned guarded_get the HTTP
    lane uses, then fulfilled back into the renderer — so the pin, per-hop
    redirect vetting, and size caps all apply here too. WebSockets are blocked
    outright (a read-only article renderer has no business opening one), as
    are non-GET requests and service workers; WebRTC's direct-UDP path and
    QUIC (WebTransport's carrier) are disabled at browser launch, since
    neither passes through the route layer. Known trade-off: redirects
    collapse into the original request, so page.url stays the pre-redirect
    URL; relative links are resolved by the extractor against the caller's
    URL, which matches that behavior.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return "", ("dynamic rendering unavailable — install the optional "
                    "browser lane: pip install 'engawa-mcp[browser] @ "
                    "git+https://github.com/tsuru0805/engawa-mcp' && "
                    "playwright install chromium")

    # Aggregate page budget. Admission is a reservation taken *before* any
    # await (handlers share one event loop, so check-and-reserve is atomic):
    # concurrent handlers cannot all pass a stale check and then each buffer
    # a full-size response. Unused reservation is refunded after the fetch.
    budget = {"left": AGGREGATE_MAX_BYTES}

    async def _guard_route(route):
        reserved = 0
        try:
            if route.request.method != "GET" or budget["left"] <= 0:
                await route.abort()
                return
            reserved = min(PAGE_MAX_BYTES, budget["left"])
            budget["left"] -= reserved
            fwd = {k: v for k, v in (route.request.headers or {}).items()
                   if k.lower() not in ("host", "content-length", "cookie")}
            resp, err = await net.guarded_get(route.request.url, timeout=20.0,
                                              headers=fwd,
                                              max_bytes=reserved,
                                              transport=_TRANSPORT_FOR_TESTS)
            if resp is None:
                budget["left"] += reserved  # full refund — nothing was kept
                reserved = 0
                await route.abort()
                return
            budget["left"] += reserved - len(resp.content)  # refund the unused part
            reserved = 0
            # set-cookie dropped: fulfill() takes a flat dict, so repeated
            # Set-Cookie fields would merge into one invalid value — and the
            # ephemeral context has no business keeping cookies anyway.
            await route.fulfill(status=resp.status_code,
                                headers={k: v for k, v in resp.headers.items()
                                         if k.lower() != "set-cookie"},
                                body=resp.content)
        except Exception:  # noqa: BLE001 — guard failure = don't fetch
            budget["left"] += reserved
            try:
                await route.abort()
            except Exception:  # noqa: BLE001
                pass

    async def _ws_block(ws_route):
        # Not calling connect_to_server() leaves the socket mocked — the
        # renderer sees a WebSocket that never reaches any real host.
        return

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            try:
                ctx = await browser.new_context(
                    user_agent=BROWSER_HEADERS["User-Agent"],
                    viewport={"width": 1280, "height": 900},
                    service_workers="block",
                )
                await ctx.add_init_script(WEBRTC_KILL_SCRIPT)
                await ctx.route("**/*", _guard_route)
                await ctx.route_web_socket("**/*", _ws_block)
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                try:
                    # Give SPA scripts a beat to fill the DOM; not mandatory.
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:  # noqa: BLE001
                    pass
                return await page.content(), ""
            finally:
                await browser.close()
    except Exception as e:  # noqa: BLE001
        return "", f"dynamic render failed: {type(e).__name__}: {str(e)[:120]}"


def extract(html: str, base_url: str) -> dict:
    """Pull title, article text, and outbound links from raw HTML."""
    title = ""
    content = ""
    try:
        doc = Document(html)
        title = (doc.title() or "").strip()
        if title == "[no-title]":  # readability's placeholder for titleless HTML
            title = ""
        article_soup = BeautifulSoup(doc.summary(), "html.parser")
        content = article_soup.get_text(separator="\n").strip()
        content = "\n".join(line.strip() for line in content.split("\n") if line.strip())
    except Exception:  # noqa: BLE001 — readability chokes on odd markup; fall through
        pass

    full_soup = BeautifulSoup(html, "html.parser")
    if not title and full_soup.title and full_soup.title.string:
        title = full_soup.title.string.strip()

    seen: set[str] = set()
    links: list[dict] = []
    for a in full_soup.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(strip=True)
        if not text or len(text) < 2:
            continue
        if href.startswith(("javascript:", "mailto:", "#")):
            continue
        try:
            absolute = urljoin(base_url, href)
        except Exception:  # noqa: BLE001
            continue
        if not absolute.startswith(("http://", "https://")) or absolute in seen:
            continue
        seen.add(absolute)
        links.append({"text": text[:80], "url": absolute})
        if len(links) >= MAX_LINKS:
            break

    return {"title": title, "content": content, "links": links}


def _link_key(u: str) -> str:
    """Scheme-insensitive host+path key, for matching a page URL against a
    feed entry's link (feeds often say http:// where the caller has https://)."""
    try:
        x = httpx.URL((u or "").strip())
    except Exception:  # noqa: BLE001
        return (u or "").strip().rstrip("/")
    host = (x.host or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (x.path or "/").rstrip("/")
    return host + path


async def _fetch_from_feed(url: str) -> tuple[dict | None, str]:
    """Reader lane #0: the article's own full text, straight from the site's
    mirror feed. Some publishers behind a Cloudflare managed challenge still
    ship full post bodies in their RSS/Atom (Atlas Obscura, Amusing Planet);
    that feed is reachable even though the site itself answers 403. Look the
    article up by link and run the same readability extractor over its body."""
    host = (urlparse(url).hostname or "").lower()
    feed_url = feeds.SITE_FEEDS.get(host)
    if not feed_url:
        return None, "no mirror feed for this host"
    try:
        resp, err = await net.guarded_get(feed_url, timeout=20.0,
                                          max_bytes=READER_MAX_BYTES)
    except httpx.TimeoutException:
        return None, "mirror feed timed out"
    except Exception as e:  # noqa: BLE001
        return None, f"mirror feed failed: {type(e).__name__}"
    if resp is None:
        return None, err or "mirror feed failed"
    if resp.status_code != 200:
        return None, f"mirror feed HTTP {resp.status_code}"
    parsed_feed = await asyncio.to_thread(feedparser.parse, resp.content)
    target = _link_key(url)
    for entry in parsed_feed.entries:
        if _link_key(entry.get("link", "")) != target:
            continue
        raw = ""
        if entry.get("content"):
            raw = entry["content"][0].get("value", "") or ""
        if not raw:
            raw = entry.get("summary", "") or ""
        if not raw:
            return None, "feed entry carries no body"
        parsed = extract(raw, url)
        if not parsed["content"]:
            return None, "feed entry body is not readable"
        if not parsed["title"]:
            parsed["title"] = net.strip_html(entry.get("title", ""), 200)
        return parsed, ""
    return None, "article not in the current feed window"


async def _fetch_allorigins(url: str) -> tuple[dict | None, str]:
    """Reader lane #1: AllOrigins' JSON endpoint returns the page HTML from
    its own IPs; we then run the same readability extractor as the static
    lane, so the result is clean article text rather than a whole-page dump.

    (/raw is flakier than /get — the JSON wrapper is the one that held up.)
    """
    target = "https://api.allorigins.win/get?url=" + quote(url, safe="")
    last_err = ""
    for attempt in (0, 1):
        if attempt:
            await asyncio.sleep(1.0)
        try:
            resp, err = await net.guarded_get(
                target, timeout=35.0, headers={"Accept": "application/json"},
                max_bytes=READER_MAX_BYTES)
        except httpx.TimeoutException:
            last_err = "allorigins timed out"
            continue
        except Exception as e:  # noqa: BLE001
            return None, f"allorigins failed: {type(e).__name__}"
        if resp is None:
            last_err = err or "allorigins failed"
            continue
        if resp.status_code != 200:
            last_err = f"allorigins HTTP {resp.status_code}"
            if resp.status_code < 500:
                return None, last_err
            continue
        try:
            data = resp.json()
        except ValueError:
            return None, "allorigins returned invalid JSON"
        html = data.get("contents") if isinstance(data, dict) else None
        if not isinstance(html, str) or len(html) < 100:
            last_err = "allorigins returned an empty page"
            continue
        parsed = extract(html, url)
        if not parsed["content"]:
            return None, "allorigins returned no readable text"
        return parsed, ""
    return None, last_err or "allorigins failed"


async def _fetch_jina_reader(url: str) -> tuple[dict | None, str]:
    """Reader lane #2: r.jina.ai fetches the page from its own IPs and
    returns it as Markdown.

    Why the reader lanes exist: some sites put a Cloudflare managed challenge
    in front of every page and answer datacenter IPs (this VPS included) with
    HTTP 403 "Just a moment..." — no User-Agent or Accept header gets past
    that. Note r.jina.ai rate-limits/abuse-blocks a *domain* after repeated
    anonymous hits, so it is the second choice, not the only one.
    """
    try:
        resp, err = await net.guarded_get(
            "https://r.jina.ai/" + url, timeout=45.0,
            headers={"Accept": "text/plain"},
            max_bytes=READER_MAX_BYTES)
    except httpx.TimeoutException:
        return None, "reader timed out"
    except Exception as e:  # noqa: BLE001
        return None, f"reader failed: {type(e).__name__}"
    if resp is None:
        return None, err or "reader failed"
    if resp.status_code != 200:
        return None, f"reader HTTP {resp.status_code}"
    text = resp.text
    # Format: "Title: ...\n\nURL Source: ...\n\nMarkdown Content:\n<body>"
    title = ""
    body = text
    marker = "Markdown Content:"
    idx = text.find(marker)
    if idx != -1:
        head, body = text[:idx], text[idx + len(marker):]
        m = re.search(r"^Title:\s*(.+)$", head, re.M)
        if m:
            title = m.group(1).strip()
    body = body.strip()
    if not body or len(body) < 40:
        return None, "reader returned no readable content"

    seen: set[str] = set()
    links: list[dict] = []
    for m in re.finditer(r"(?<!!)\[([^\]]+)\]\((https?://[^)\s]+)\)", body):
        label, link = m.group(1).strip(), m.group(2).strip()
        if link in seen:
            continue
        seen.add(link)
        links.append({"text": label[:80], "url": link})
        if len(links) >= MAX_LINKS:
            break
    return {"title": title, "content": body, "links": links}, ""


async def _fetch_reader(url: str) -> tuple[dict | None, str]:
    """Reader lanes in order: own mirror feed (full text, no third party) →
    AllOrigins (clean extract) → r.jina.ai."""
    page, err = await _fetch_from_feed(url)
    if page is not None:
        return page, ""
    page, err1 = await _fetch_allorigins(url)
    if page is not None:
        return page, ""
    page2, err2 = await _fetch_jina_reader(url)
    if page2 is not None:
        return page2, ""
    return None, err or err1 or err2 or "reader failed"


async def open_page(url: str, offset: int = 0, length: int = 3000) -> dict:
    """Fetch + extract one page. Static lane first, browser lane as fallback,
    then a reader-proxy lane for pages behind a Cloudflare managed challenge.

    Returns {title, content, total_length, links, note}. The URL is assumed
    to have passed the SSRF guard already (web_read does that).
    """
    html, static_err, renderable = await _fetch_static(url)
    parsed = extract(html, url) if html else None

    # parsed is None when the static lane produced no HTML. That normally
    # carries a static_err (a fetch/HTTP/content-type failure); the lone
    # exception — a 200 with an empty body — falls back to a generic message
    # below. The browser lane can still rescue a page whose static text was
    # merely thin; its failure never overwrites the first-hand static reason.
    needs_dynamic = renderable and (parsed is None
                                    or len(parsed["content"]) < SPA_CONTENT_THRESHOLD)
    if needs_dynamic:
        dyn_html, _dyn_err = await _fetch_dynamic(url)
        if dyn_html:
            parsed = extract(dyn_html, url)

    # Still nothing useful (HTTP 403 challenge, JS-only page, thin shell):
    # try the reader proxy from outside this network. Only replace the static
    # result when the reader genuinely gets more text back.
    if parsed is None or len(parsed["content"]) < SPA_CONTENT_THRESHOLD:
        rpage, rerr = await _fetch_reader(url)
        if rpage is not None and (parsed is None
                                  or len(rpage["content"]) > len(parsed["content"])):
            parsed = rpage
        elif parsed is None and not static_err:
            static_err = rerr or static_err

    if parsed is None:
        return {"title": "", "content": "", "total_length": 0, "links": [],
                "note": static_err or "no readable content at that URL"}

    total = len(parsed["content"])
    sliced = parsed["content"][offset:offset + length] if length else parsed["content"][offset:]

    # Success receipt: stay quiet unless there's a real signal to flag. The
    # in-progress "trying browser render" chatter never belongs on a success.
    note = ""
    if total < 100:
        haystack = (parsed["title"] + parsed["content"]).lower()
        if any(kw in haystack for kw in ("log in", "sign in", "verify")):
            note = "the page may require a login"

    return {"title": parsed["title"], "content": sliced,
            "total_length": total, "links": parsed["links"], "note": note}
