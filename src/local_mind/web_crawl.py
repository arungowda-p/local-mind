"""
Web search + crawl fallback for LocalMind.

When the local knowledge base cannot answer a query (low confidence or
empty), this module:
  1. Searches the web through several engines (Google → DuckDuckGo HTML →
     DuckDuckGo Lite → Bing → Brave), stopping once it has enough unique hits.
     Engines that block us (consent page, JS challenge, captcha, 429) are put
     on a short cool-down so later queries skip straight to a working one.
  2. Fetches the top result pages *concurrently* through the robust scraper
     (retries, PDF / JS support, caching, SSRF guard), within a time budget.
  3. Ingests them into the knowledge base. When a page cannot be fetched,
     its search snippet is ingested instead so the answer still has context.

Designed to fail soft: network errors return an empty / partial result and
the caller continues with whatever context it already has.
"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import asdict, dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from local_mind.scraper import Page, ScrapeError, default_fetcher, normalize_url, scrape

log = logging.getLogger(__name__)

DEFAULT_MAX_RESULTS = 4
SEARCH_TIMEOUT_S = 12
FETCH_BUDGET_S = 30.0
ENGINE_COOLDOWN_S = 600.0

# Short-circuit Google's consent interstitial (EU / first-time visitors).
_CONSENT_COOKIE = "CONSENT=YES+cb; SOCS=CAESHAgBEhJnd3NfMjAyMzA1MjktMF9SQzIaAmVuIAEaBgiA4OzBBg"

_BLOCKED_HOSTS = {
    "google.com", "google.co", "googleusercontent.com", "gstatic.com",
    "duckduckgo.com", "bing.com", "microsoft.com/bing", "search.brave.com",
    "youtube.com", "youtu.be", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "tiktok.com", "pinterest.com", "linkedin.com",
}


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str
    engine: str = ""


# ── Helpers ──────────────────────────────────────────────────────────────────

def _is_allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    return not any(host == b or host.endswith("." + b) for b in _BLOCKED_HOSTS)


def _shorten(text: str, limit: int = 280) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _unwrap_google(href: str) -> str | None:
    if href.startswith(("/url", "/search")):
        qs = parse_qs(urlparse(href).query)
        for key in ("q", "url"):
            t = qs.get(key, [None])[0]
            if t and t.startswith("http"):
                return unquote(t)
        return None
    if href.startswith("//"):
        return "https:" + href
    return href if href.startswith("http") else None


def _unwrap_ddg(href: str) -> str | None:
    p = urlparse(href)
    if "uddg" in p.query:
        t = parse_qs(p.query).get("uddg", [None])[0]
        return unquote(t) if t else None
    if href.startswith("//"):
        return "https:" + href
    return href if href.startswith("http") else None


def _unwrap_bing(href: str) -> str | None:
    """Bing wraps results as bing.com/ck/a?...&u=a1<base64url(url)>."""
    if "bing.com/ck/" in href:
        u = parse_qs(urlparse(href).query).get("u", [""])[0]
        if u.startswith("a1"):
            raw = u[2:]
            raw += "=" * (-len(raw) % 4)
            try:
                return base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
            except Exception:
                return None
        return None
    return href if href.startswith("http") else None


# ── Engines ──────────────────────────────────────────────────────────────────

class EngineBlocked(Exception):
    pass


def _fetch_serp(method: str, url: str, **kw: Any) -> str:
    f = default_fetcher()
    resp = f.request(method, url, retries=1, polite=False, timeout=SEARCH_TIMEOUT_S, **kw)
    if resp.status_code in (403, 429, 503):
        raise EngineBlocked(f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        raise ScrapeError(f"HTTP {resp.status_code}")
    final = str(resp.url)
    text = resp.text
    low = text[:5000].lower()
    if (
        "consent.google.com" in final
        or "/sorry/" in final
        or "enablejs" in low
        or "captcha" in low
        or "unusual traffic" in low
        or "anomaly-modal" in low  # DDG bot challenge
    ):
        raise EngineBlocked("challenge / consent page")
    return text


def _collect(
    soup: BeautifulSoup,
    container_sel: str,
    link_sel: str,
    snippet_sel: str,
    unwrap: Callable[[str], str | None],
    engine: str,
    limit: int,
    title_sel: str | None = None,
) -> list[SearchHit]:
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for res in soup.select(container_sel):
        a = res.select_one(link_sel)
        if not a:
            continue
        target = unwrap(a.get("href", "") or "")
        target = normalize_url(target) if target else None
        if not target or target in seen or not _is_allowed(target):
            continue
        title_el = res.select_one(title_sel) if title_sel else None
        title = (title_el or a).get_text(" ", strip=True)
        sn = res.select_one(snippet_sel) if snippet_sel else None
        if not title:
            continue
        seen.add(target)
        hits.append(SearchHit(title, target, sn.get_text(" ", strip=True) if sn else "", engine))
        if len(hits) >= limit:
            break
    return hits


def _search_google(query: str, n: int) -> list[SearchHit]:
    html = _fetch_serp(
        "GET",
        "https://www.google.com/search",
        params={"q": query, "num": max(10, n * 3), "hl": "en", "gl": "us", "pws": 0},
        headers={"Cookie": _CONSENT_COOKIE},
    )
    soup = BeautifulSoup(html, "lxml")
    return _collect(
        soup,
        "div.g, div.tF2Cxc, div.MjjYud, div[data-hveid]",
        'a[href^="/url?"], a[href^="http"]',
        "div.VwiC3b, span.VwiC3b, div[data-sncf], .lEBKkf, .lyLwlc",
        _unwrap_google,
        "google",
        n,
        title_sel="h3",
    )


def _search_ddg_html(query: str, n: int) -> list[SearchHit]:
    html = _fetch_serp("POST", "https://html.duckduckgo.com/html/", data={"q": query, "kl": "wt-wt"})
    soup = BeautifulSoup(html, "lxml")
    return _collect(
        soup,
        "div.result:not(.result--ad), div.web-result",
        "a.result__a, h2 a",
        ".result__snippet",
        _unwrap_ddg,
        "duckduckgo",
        n,
    )


def _search_ddg_lite(query: str, n: int) -> list[SearchHit]:
    html = _fetch_serp("POST", "https://lite.duckduckgo.com/lite/", data={"q": query, "kl": "wt-wt"})
    soup = BeautifulSoup(html, "lxml")
    hits: list[SearchHit] = []
    seen: set[str] = set()
    rows = soup.select("tr")
    for i, row in enumerate(rows):
        a = row.select_one("a.result-link")
        if not a:
            continue
        target = _unwrap_ddg(a.get("href", ""))
        target = normalize_url(target) if target else None
        if not target or target in seen or not _is_allowed(target):
            continue
        snippet = ""
        for nxt in rows[i + 1 : i + 3]:
            td = nxt.select_one("td.result-snippet")
            if td:
                snippet = td.get_text(" ", strip=True)
                break
        seen.add(target)
        hits.append(SearchHit(a.get_text(" ", strip=True), target, snippet, "duckduckgo-lite"))
        if len(hits) >= n:
            break
    return hits


def _search_bing(query: str, n: int) -> list[SearchHit]:
    html = _fetch_serp(
        "GET",
        "https://www.bing.com/search",
        params={"q": query, "count": max(10, n * 2), "setlang": "en", "cc": "us"},
    )
    soup = BeautifulSoup(html, "lxml")
    return _collect(
        soup, "li.b_algo", "h2 a", ".b_caption p, .b_lineclamp2, .b_lineclamp3, .b_algoSlug",
        _unwrap_bing, "bing", n,
    )


def _search_brave(query: str, n: int) -> list[SearchHit]:
    html = _fetch_serp("GET", "https://search.brave.com/search", params={"q": query, "source": "web"})
    soup = BeautifulSoup(html, "lxml")
    return _collect(
        soup,
        'div.snippet[data-type="web"], div[data-type="web"]',
        "a[href^='http']",
        ".snippet-description, .generic-snippet, .description",
        lambda h: h if h.startswith("http") else None,
        "brave",
        n,
        title_sel=".title, .snippet-title",
    )


ENGINES: dict[str, Callable[[str, int], list[SearchHit]]] = {
    "google": _search_google,
    "duckduckgo": _search_ddg_html,
    "duckduckgo-lite": _search_ddg_lite,
    "bing": _search_bing,
    "brave": _search_brave,
}

_cooldown: dict[str, float] = {}
_cooldown_lock = threading.Lock()


def _engine_ok(name: str) -> bool:
    with _cooldown_lock:
        return _cooldown.get(name, 0.0) <= time.time()


def _bench(name: str, seconds: float = ENGINE_COOLDOWN_S) -> None:
    with _cooldown_lock:
        _cooldown[name] = time.time() + seconds


def engine_status() -> dict[str, Any]:
    now = time.time()
    with _cooldown_lock:
        return {
            name: {"available": _cooldown.get(name, 0) <= now,
                   "cooldown_s": max(0, round(_cooldown.get(name, 0) - now))}
            for name in ENGINES
        }


def search(
    query: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    engines: list[str] | None = None,
) -> list[SearchHit]:
    """Search the web, falling through engines until enough unique hits exist."""
    query = query.strip()
    if not query:
        return []
    order = engines or list(ENGINES)
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for name in order:
        fn = ENGINES.get(name)
        if fn is None or not _engine_ok(name):
            continue
        try:
            got = fn(query, max_results * 2)
        except EngineBlocked as e:
            log.info("Search engine %s blocked (%s); cooling down.", name, e)
            _bench(name)
            continue
        except Exception as e:
            log.info("Search engine %s failed: %s", name, e)
            _bench(name, 60)
            continue
        if not got:
            # Zero hits for a non-empty query usually means a layout change or soft block.
            log.info("Search engine %s returned no hits.", name)
            _bench(name, 120)
            continue
        log.info("Search %s '%s' → %d hits", name, query, len(got))
        for h in got:
            if h.url not in seen:
                seen.add(h.url)
                hits.append(h)
        if len(hits) >= max_results:
            break
    return hits[:max_results]


# ── Fetch + learn ────────────────────────────────────────────────────────────

def fetch_pages(
    urls: list[str],
    max_ok: int | None = None,
    budget_s: float = FETCH_BUDGET_S,
    concurrency: int = 6,
    allow_private: bool = False,
) -> list[tuple[str, Page | None, str]]:
    """Scrape URLs concurrently. Returns (url, page|None, error) in input order."""
    f = default_fetcher()
    results: dict[str, tuple[Page | None, str]] = {}
    ok = 0
    t0 = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(urls) or 1)))
    try:
        futs = {pool.submit(scrape, u, f, allow_private=allow_private): u for u in urls}
        try:
            for fut in as_completed(futs, timeout=budget_s):
                u = futs[fut]
                try:
                    results[u] = (fut.result(), "")
                    ok += 1
                except Exception as e:
                    results[u] = (None, str(e)[:200])
                if max_ok and ok >= max_ok:
                    break
        except FuturesTimeout:
            log.info("fetch budget of %.0fs exhausted after %.1fs", budget_s, time.monotonic() - t0)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [(u, *results.get(u, (None, "not fetched (budget or limit)"))) for u in urls]


def crawl_and_learn(
    query: str,
    max_results: int | None = None,
    budget_s: float | None = None,
) -> dict[str, Any]:
    """
    Search the web, fetch the top results concurrently, and ingest them into
    the knowledge base. Returns a summary the caller can show to the user.
    """
    from local_mind.config import settings
    from local_mind.knowledge import knowledge

    max_results = max_results or settings.web_search_results
    budget_s = budget_s or settings.web_fetch_budget_s
    # Oversample so failed fetches (403s, paywalls, PDFs without text) can be replaced.
    hits = search(query, max_results=max_results * 2)
    if not hits:
        return {"status": "no_results", "query": query, "sources": [], "engines": engine_status()}

    fetched = fetch_pages([h.url for h in hits], max_ok=max_results, budget_s=budget_s)
    by_url = {h.url: h for h in hits}

    sources: list[dict[str, Any]] = []
    learned_chunks = 0
    learned_pages = 0
    for url, page, err in fetched:
        hit = by_url[url]
        entry: dict[str, Any] = {
            "url": url,
            "title": (page.title if page else "") or hit.title,
            "snippet": _shorten(hit.snippet),
            "engine": hit.engine,
        }
        if page is not None and learned_pages < max_results:
            try:
                res = knowledge.learn_page(page)
                entry.update(status=res.get("status", "unknown"), chunks=res.get("chunks", 0))
                if res.get("status") == "learned":
                    learned_chunks += int(res.get("chunks", 0))
                    learned_pages += 1
            except Exception as e:
                entry.update(status="error", reason=str(e)[:200])
        elif page is None and hit.snippet and err != "not fetched (budget or limit)":
            # Fall back to the search snippet so the model still gets something.
            try:
                res = knowledge.learn_text(
                    f"{hit.title}\n{hit.snippet}", source=url, title=hit.title
                )
                entry.update(status="snippet", chunks=res.get("chunks", 0), reason=err)
                learned_chunks += int(res.get("chunks", 0))
            except Exception as e:
                entry.update(status="error", reason=str(e)[:200])
        else:
            if page is None and err == "not fetched (budget or limit)":
                continue  # oversampled spare that we didn't need
            entry.update(status="error" if page is None else "skipped", reason=err or "limit reached")
        sources.append(entry)

    return {
        "status": "learned" if learned_chunks > 0 else "fetched",
        "query": query,
        "chunks": learned_chunks,
        "pages": learned_pages,
        "sources": sources,
    }


def hits_as_dicts(hits: list[SearchHit]) -> list[dict[str, Any]]:
    return [asdict(h) for h in hits]
