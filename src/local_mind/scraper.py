"""
Robust web scraping + site crawling engine for LocalMind.

Features
  * Shared, thread-safe HTTP client with browser-like headers, rotating
    User-Agents, retries with exponential backoff (honours Retry-After),
    per-host politeness delay and a hard response-size cap.
  * SSRF guard: private / loopback / link-local addresses are refused unless
    explicitly allowed (auto-crawled search results never reach your LAN).
  * robots.txt support (cached per host) and sitemap discovery.
  * Content-type routing: HTML, PDF (via pypdf, optional), plain text /
    markdown, JSON. Binary media is skipped.
  * Layered extraction: trafilatura → readability → BeautifulSoup, picking the
    richest result; title / author / date / description / canonical metadata.
  * Optional JavaScript rendering through Playwright when a page looks like a
    client-side app and static extraction comes back thin.
  * On-disk cache of extracted pages with TTL.
  * `iter_crawl` — concurrent BFS site crawler with depth / page limits,
    include / exclude regexes, path scoping, URL canonicalisation and
    content-hash de-duplication. Yields progress events (SSE friendly).

Everything fails soft: errors become `ScrapeError` (for single fetches) or
"error" events (for crawls) rather than crashing the caller.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import random
import re
import socket
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib import robotparser
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

# ── Configuration ────────────────────────────────────────────────────────────

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
]
ROBOTS_AGENT = "LocalMindBot"

DEFAULT_TIMEOUT_S = 20.0
MAX_BYTES = 20 * 1024 * 1024
MAX_RETRIES = 3
HOST_DELAY_S = 0.4
CACHE_TTL_S = 6 * 3600
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524}

_TRACKING_PARAMS = re.compile(
    r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|yclid|igshid|ref_src|_hsenc|_hsmi|spm)$",
    re.I,
)
_SKIP_EXT = re.compile(
    r"\.(png|jpe?g|gif|webp|svg|ico|bmp|tiff?|mp[34]|m4[av]|webm|avi|mov|mkv|wav|ogg|flac|"
    r"zip|rar|7z|tar|gz|bz2|xz|exe|msi|dmg|apk|iso|bin|woff2?|ttf|eot|css|js|mjs|map)$",
    re.I,
)
_SPA_MARKERS = (
    'id="root"></div>',
    'id="app"></div>',
    "id=\"__next\"",
    "__NUXT__",
    "ng-version",
    "enable javascript",
    "requires javascript",
    "you need to enable javascript",
)


class ScrapeError(Exception):
    """Raised when a URL cannot be fetched or yields no usable content."""


@dataclass
class Page:
    url: str  # requested (canonicalised) URL
    final_url: str  # URL after redirects
    status: int
    content_type: str
    title: str = ""
    text: str = ""
    description: str = ""
    author: str = ""
    date: str = ""
    canonical: str = ""
    language: str = ""
    links: list[str] = field(default_factory=list)
    rendered: bool = False  # True if Playwright was used
    from_cache: bool = False
    fetched_at: float = field(default_factory=time.time)

    @property
    def content_hash(self) -> str:
        norm = re.sub(r"\s+", " ", self.text).strip().lower()
        return hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()

    @property
    def word_count(self) -> int:
        return len(self.text.split())

    def summary(self, with_text: bool = False, text_limit: int | None = None) -> dict[str, Any]:
        d = asdict(self)
        d["word_count"] = self.word_count
        d["links"] = len(self.links)
        if not with_text:
            d.pop("text", None)
        elif text_limit:
            d["text"] = self.text[:text_limit]
        return d


# ── URL helpers ──────────────────────────────────────────────────────────────

def normalize_url(url: str, base: str | None = None) -> str | None:
    """Resolve, canonicalise and clean a URL. Returns None if not http(s)."""
    if not url:
        return None
    url = url.strip()
    if url.startswith(("mailto:", "javascript:", "tel:", "data:", "#")):
        return None
    if base:
        url = urljoin(base, url)
    if "://" not in url:
        url = "https://" + url
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if not host:
        return None
    netloc = host
    if p.port and not (
        (p.scheme == "http" and p.port == 80) or (p.scheme == "https" and p.port == 443)
    ):
        netloc = f"{host}:{p.port}"
    query = urlencode(
        [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k)]
    )
    path = re.sub(r"/{2,}", "/", p.path or "/")
    return urlunparse((p.scheme.lower(), netloc, path, "", query, ""))


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _registered_domain(host: str) -> str:
    """Cheap eTLD+1 approximation (handles co.uk-style second-level TLDs)."""
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "ac", "gov", "edu"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _is_private_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False  # let the fetch fail naturally
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


# ── Fetcher ──────────────────────────────────────────────────────────────────

class Fetcher:
    """Thread-safe HTTP fetcher with retries, politeness, robots and caching."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        cache_ttl: float = CACHE_TTL_S,
        timeout: float = DEFAULT_TIMEOUT_S,
        host_delay: float = HOST_DELAY_S,
    ) -> None:
        self.client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=10.0),
            follow_redirects=True,
            max_redirects=8,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "application/pdf;q=0.8,text/plain;q=0.8,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
                "Upgrade-Insecure-Requests": "1",
                "DNT": "1",
            },
        )
        self.cache_dir = cache_dir
        self.cache_ttl = cache_ttl
        self.host_delay = host_delay
        self._host_next: dict[str, float] = {}
        self._host_lock = threading.Lock()
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._robots_lock = threading.Lock()
        self._private_cache: dict[str, bool] = {}

    # -- politeness ---------------------------------------------------------
    def _wait_for_host(self, host: str) -> None:
        if self.host_delay <= 0:
            return
        with self._host_lock:
            now = time.monotonic()
            slot = max(now, self._host_next.get(host, 0.0))
            self._host_next[host] = slot + self.host_delay
        delay = slot - now
        if delay > 0:
            time.sleep(delay)

    # -- low-level request --------------------------------------------------
    def request(
        self,
        method: str,
        url: str,
        *,
        retries: int = MAX_RETRIES,
        allow_private: bool = False,
        max_bytes: int = MAX_BYTES,
        headers: dict[str, str] | None = None,
        polite: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        host = host_of(url)
        if not allow_private:
            priv = self._private_cache.get(host)
            if priv is None:
                priv = self._private_cache[host] = _is_private_host(host)
            if priv:
                raise ScrapeError(f"refusing private/internal address: {host}")

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            if polite:
                self._wait_for_host(host)
            hdrs = {"User-Agent": random.choice(USER_AGENTS)}
            if headers:
                hdrs.update(headers)
            try:
                with self.client.stream(method, url, headers=hdrs, **kwargs) as resp:
                    declared = int(resp.headers.get("content-length") or 0)
                    if declared > max_bytes:
                        raise ScrapeError(f"response too large ({declared} bytes)")
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise ScrapeError(f"response exceeded {max_bytes} bytes")
                    resp._content = bytes(buf)  # make .content / .text usable after close
                if resp.status_code in RETRY_STATUSES and attempt < retries:
                    wait = self._retry_after(resp) or (2**attempt + random.random())
                    log.info("HTTP %s from %s, retry %d in %.1fs", resp.status_code, url, attempt + 1, wait)
                    time.sleep(min(wait, 15))
                    continue
                return resp
            except ScrapeError:
                raise
            except (httpx.TransportError, httpx.DecodingError) as e:
                last_exc = e
                if attempt < retries:
                    wait = 2**attempt * 0.75 + random.random()
                    log.info("%s fetching %s, retry %d in %.1fs", type(e).__name__, url, attempt + 1, wait)
                    time.sleep(wait)
                    continue
        raise ScrapeError(f"network error: {last_exc}")

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        ra = resp.headers.get("retry-after")
        if not ra:
            return None
        try:
            return float(ra)
        except ValueError:
            return None

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    # -- robots.txt ---------------------------------------------------------
    def robots_for(self, url: str) -> robotparser.RobotFileParser | None:
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        with self._robots_lock:
            if origin in self._robots:
                return self._robots[origin]
        rp: robotparser.RobotFileParser | None = None
        try:
            resp = self.get(origin + "/robots.txt", retries=1, polite=False, allow_private=True, max_bytes=512_000)
            if resp.status_code == 200:
                rp = robotparser.RobotFileParser()
                rp.parse(resp.text.splitlines())
            elif resp.status_code in (401, 403):
                rp = robotparser.RobotFileParser()
                rp.disallow_all = True
        except Exception:
            rp = None
        with self._robots_lock:
            self._robots[origin] = rp
        return rp

    def allowed_by_robots(self, url: str) -> bool:
        rp = self.robots_for(url)
        if rp is None:
            return True
        try:
            return rp.can_fetch(ROBOTS_AGENT, url)
        except Exception:
            return True

    def crawl_delay(self, url: str) -> float | None:
        rp = self.robots_for(url)
        if rp is None:
            return None
        try:
            d = rp.crawl_delay(ROBOTS_AGENT) or rp.crawl_delay("*")
            return float(d) if d else None
        except Exception:
            return None

    # -- cache --------------------------------------------------------------
    def _cache_path(self, url: str) -> Path | None:
        if not self.cache_dir:
            return None
        return self.cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:32] + ".json")

    def cache_get(self, url: str) -> Page | None:
        path = self._cache_path(url)
        if not path or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text("utf-8"))
            if time.time() - float(data.get("fetched_at", 0)) > self.cache_ttl:
                return None
            page = Page(**data)
            page.from_cache = True
            return page
        except Exception:
            return None

    def cache_put(self, page: Page) -> None:
        path = self._cache_path(page.url)
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = asdict(page)
            data["from_cache"] = False
            path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        except Exception as e:
            log.debug("cache write failed for %s: %s", page.url, e)

    def cache_clear(self) -> int:
        if not self.cache_dir or not self.cache_dir.is_dir():
            return 0
        n = 0
        for f in self.cache_dir.glob("*.json"):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
        return n


# ── Extraction ───────────────────────────────────────────────────────────────

def _clean_text(text: str) -> str:
    text = text.replace("\r", "")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def _meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        el = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if el and el.get("content"):
            return str(el["content"]).strip()
    return ""


def _extract_links(soup: BeautifulSoup, base: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        rel = a.get("rel") or []
        if "nofollow" in rel:
            continue
        u = normalize_url(a["href"], base)
        if u and u not in seen and not _SKIP_EXT.search(urlparse(u).path):
            seen.add(u)
            out.append(u)
    return out


def _bs4_text(soup: BeautifulSoup) -> str:
    soup = BeautifulSoup(str(soup), "lxml")  # copy: we mutate below
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "iframe"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"}) or soup.body or soup
    return main.get_text("\n", strip=True)


def extract_html(html: str | bytes, url: str) -> dict[str, Any]:
    """Extract main text + metadata + links from an HTML document."""
    if isinstance(html, bytes):
        soup = BeautifulSoup(html, "lxml")
        html_str = str(soup)
    else:
        html_str = html
        soup = BeautifulSoup(html, "lxml")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    title = _meta(soup, "og:title", "twitter:title") or title
    canonical = ""
    link_canon = soup.find("link", rel=lambda v: v and "canonical" in v)
    if link_canon and link_canon.get("href"):
        canonical = normalize_url(link_canon["href"], url) or ""
    html_tag = soup.find("html")
    language = (html_tag.get("lang") if html_tag else "") or ""

    meta = {
        "title": title,
        "description": _meta(soup, "description", "og:description", "twitter:description"),
        "author": _meta(soup, "author", "article:author"),
        "date": _meta(soup, "article:published_time", "date", "pubdate", "og:updated_time"),
        "canonical": canonical,
        "language": language,
        "links": _extract_links(soup, url),
    }

    candidates: list[str] = []
    try:
        import trafilatura

        t = trafilatura.extract(
            html_str,
            url=url,
            include_comments=False,
            include_tables=True,
            favor_recall=True,
            deduplicate=True,
        )
        if t:
            candidates.append(t)
        if not meta["author"] or not meta["date"]:
            try:
                md = trafilatura.extract_metadata(html_str, default_url=url)
                if md is not None:
                    meta["author"] = meta["author"] or (md.author or "")
                    meta["date"] = meta["date"] or (md.date or "")
                    meta["title"] = meta["title"] or (md.title or "")
            except Exception:
                pass
    except Exception as e:
        log.debug("trafilatura failed on %s: %s", url, e)

    if not candidates or len(candidates[0]) < 500:
        try:
            from readability import Document

            summary_html = Document(html_str).summary(html_partial=True)
            r = BeautifulSoup(summary_html, "lxml").get_text("\n", strip=True)
            if r:
                candidates.append(r)
        except Exception as e:
            log.debug("readability failed on %s: %s", url, e)
        try:
            candidates.append(_bs4_text(soup))
        except Exception:
            pass

    # Prefer the first (highest quality) extractor unless a later one is much richer.
    best = ""
    for c in candidates:
        c = _clean_text(c)
        if not best or len(c) > max(len(best) * 2, len(best) + 1500):
            best = c
    meta["text"] = best
    return meta


def _looks_like_spa(html: str, text: str) -> bool:
    if len(text) >= 400:
        return False
    low = html[:200_000].lower()
    return any(m in low for m in _SPA_MARKERS) or len(text) < 150


def _extract_pdf(data: bytes) -> tuple[str, str]:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise ScrapeError("PDF support needs `pip install pypdf`") from e
    import io

    reader = PdfReader(io.BytesIO(data))
    title = ""
    try:
        if reader.metadata and reader.metadata.title:
            title = str(reader.metadata.title)
    except Exception:
        pass
    pages = []
    for p in reader.pages[:500]:
        try:
            pages.append(p.extract_text() or "")
        except Exception:
            continue
    return title, _clean_text("\n\n".join(pages))


# ── JS rendering (optional) ──────────────────────────────────────────────────

_render_lock = threading.Lock()


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401

        return True
    except Exception:
        return False


def render_js(url: str, timeout_ms: int = 25_000) -> tuple[str, str]:
    """Render a page in headless Chromium. Returns (final_url, html)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise ScrapeError(
            "JS rendering needs `pip install playwright` and `playwright install chromium`"
        ) from e
    # Playwright's sync API is not thread-safe; serialise renders.
    with _render_lock, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(user_agent=USER_AGENTS[0], locale="en-US")
            ctx.route(
                re.compile(r".*\.(png|jpe?g|gif|webp|svg|woff2?|ttf|mp4|webm)(\?.*)?$"),
                lambda route: route.abort(),
            )
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10_000))
            except Exception:
                pass
            # Trigger lazy-loaded content.
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(600)
            return page.url, page.content()
        finally:
            browser.close()


# ── High-level scrape ────────────────────────────────────────────────────────

def scrape(
    url: str,
    fetcher: Fetcher,
    *,
    js: str = "auto",  # "auto" | "never" | "always"
    use_cache: bool = True,
    allow_private: bool = False,
    respect_robots: bool = False,
    min_chars: int = 50,
) -> Page:
    """Fetch one URL and return an extracted Page. Raises ScrapeError."""
    norm = normalize_url(url)
    if not norm:
        raise ScrapeError(f"invalid URL: {url!r}")
    if use_cache:
        cached = fetcher.cache_get(norm)
        if cached:
            return cached
    if respect_robots and not fetcher.allowed_by_robots(norm):
        raise ScrapeError("disallowed by robots.txt")

    rendered = False
    if js == "always":
        final_url, html = render_js(norm)
        page = _page_from_html(norm, final_url, 200, "text/html", html)
        page.rendered = True
    else:
        resp = fetcher.get(norm, allow_private=allow_private)
        if resp.status_code >= 400:
            raise ScrapeError(f"HTTP {resp.status_code}")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        final_url = str(resp.url)
        data = resp.content

        looks_html = b"<html" in data[:2048].lower() or b"<!doctype html" in data[:2048].lower()
        if ctype == "application/pdf" or data[:5] == b"%PDF-":
            title, text = _extract_pdf(data)
            page = Page(norm, final_url, resp.status_code, "application/pdf", title=title or final_url.rsplit("/", 1)[-1], text=text)
        elif "html" in ctype or not ctype or looks_html:
            page = _page_from_html(norm, final_url, resp.status_code, ctype or "text/html", data)
            if js == "auto" and _looks_like_spa(resp.text, page.text) and playwright_available():
                try:
                    r_url, html = render_js(final_url)
                    rp = _page_from_html(norm, r_url, 200, "text/html", html)
                    if len(rp.text) > len(page.text):
                        page, rendered = rp, True
                except Exception as e:
                    log.info("JS render failed for %s: %s", norm, e)
            page.rendered = rendered
        elif ctype in ("application/json", "application/ld+json") or ctype.endswith("+json"):
            try:
                text = json.dumps(resp.json(), indent=1, ensure_ascii=False)
            except Exception:
                text = resp.text
            page = Page(norm, final_url, resp.status_code, ctype, title=final_url, text=text[:500_000])
        elif ctype.startswith("text/"):
            page = Page(norm, final_url, resp.status_code, ctype, title=final_url.rsplit("/", 1)[-1], text=_clean_text(resp.text))
        else:
            raise ScrapeError(f"unsupported content type: {ctype}")

    if len(page.text.strip()) < min_chars:
        raise ScrapeError("too little text extracted")
    if use_cache:
        fetcher.cache_put(page)
    return page


def _page_from_html(url: str, final_url: str, status: int, ctype: str, html: str | bytes) -> Page:
    ex = extract_html(html, final_url)
    return Page(
        url=url,
        final_url=final_url,
        status=status,
        content_type=ctype,
        title=ex["title"] or final_url,
        text=ex["text"],
        description=ex["description"],
        author=ex["author"],
        date=ex["date"],
        canonical=ex["canonical"],
        language=ex["language"],
        links=ex["links"],
    )


# ── Sitemaps ─────────────────────────────────────────────────────────────────

def discover_sitemap_urls(start_url: str, fetcher: Fetcher, limit: int = 2000) -> list[str]:
    """Collect page URLs from robots.txt Sitemap: entries or /sitemap.xml."""
    p = urlparse(start_url)
    origin = f"{p.scheme}://{p.netloc}"
    sitemaps: list[str] = []
    rp = fetcher.robots_for(start_url)
    if rp is not None:
        try:
            sitemaps.extend(rp.site_maps() or [])
        except Exception:
            pass
    if not sitemaps:
        sitemaps = [origin + "/sitemap.xml", origin + "/sitemap_index.xml"]

    found: list[str] = []
    seen_maps: set[str] = set()
    queue = deque(sitemaps)
    while queue and len(found) < limit and len(seen_maps) < 25:
        sm = queue.popleft()
        if sm in seen_maps:
            continue
        seen_maps.add(sm)
        try:
            resp = fetcher.get(sm, retries=1, allow_private=True, max_bytes=30_000_000)
            if resp.status_code != 200:
                continue
            data = resp.content
            if sm.endswith(".gz") or data[:2] == b"\x1f\x8b":
                import gzip

                data = gzip.decompress(data)
            soup = BeautifulSoup(data, "xml")
        except Exception:
            continue
        for loc in soup.select("sitemap > loc"):
            queue.append(loc.get_text(strip=True))
        for loc in soup.select("url > loc"):
            u = normalize_url(loc.get_text(strip=True))
            if u:
                found.append(u)
                if len(found) >= limit:
                    break
    return found


# ── Site crawler ─────────────────────────────────────────────────────────────

@dataclass
class CrawlOptions:
    max_pages: int = 50
    max_depth: int = 3
    concurrency: int = 6
    same_domain: bool = True  # allow subdomains of the start domain
    stay_under_path: bool = False  # only follow URLs under the start path
    include: str | None = None  # regex URLs must match
    exclude: str | None = None  # regex URLs must not match
    use_sitemap: bool = True
    respect_robots: bool = True
    js: str = "auto"
    use_cache: bool = True
    allow_private: bool = False
    time_budget_s: float | None = None


def iter_crawl(
    start_url: str,
    fetcher: Fetcher,
    opts: CrawlOptions | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Iterator[dict[str, Any]]:
    """
    Concurrent BFS crawl. Yields events:
      {"type": "start", ...}
      {"type": "page", "page": Page, "depth": int}
      {"type": "skip"|"error", "url": str, "reason": str}
      {"type": "done", "pages": int, "errors": int, "elapsed": float}
    """
    opts = opts or CrawlOptions()
    start = normalize_url(start_url)
    if not start:
        yield {"type": "error", "url": start_url, "reason": "invalid URL"}
        yield {"type": "done", "pages": 0, "errors": 1, "elapsed": 0.0}
        return

    t0 = time.monotonic()
    start_host = host_of(start)
    start_domain = _registered_domain(start_host)
    start_path = urlparse(start).path.rsplit("/", 1)[0] + "/"
    inc = re.compile(opts.include) if opts.include else None
    exc = re.compile(opts.exclude) if opts.exclude else None

    if opts.respect_robots:
        cd = fetcher.crawl_delay(start)
        if cd and cd > fetcher.host_delay:
            fetcher.host_delay = min(cd, 10.0)

    def in_scope(u: str) -> bool:
        h = host_of(u)
        if opts.same_domain:
            if not (h == start_host or _registered_domain(h) == start_domain):
                return False
        elif h != start_host:
            return False
        if opts.stay_under_path and not urlparse(u).path.startswith(start_path):
            return False
        if _SKIP_EXT.search(urlparse(u).path):
            return False
        if inc and not inc.search(u):
            return False
        if exc and exc.search(u):
            return False
        return True

    seen: set[str] = {start}
    hashes: set[str] = set()
    frontier: list[tuple[str, int]] = [(start, 0)]
    if opts.use_sitemap:
        try:
            for u in discover_sitemap_urls(start, fetcher, limit=opts.max_pages * 4):
                if u not in seen and in_scope(u):
                    seen.add(u)
                    frontier.append((u, 1))
        except Exception as e:
            log.debug("sitemap discovery failed: %s", e)

    yield {"type": "start", "url": start, "queued": len(frontier), "options": asdict(opts)}

    pages = errors = 0

    def work(u: str) -> Page:
        return scrape(
            u,
            fetcher,
            js=opts.js,
            use_cache=opts.use_cache,
            allow_private=opts.allow_private,
            respect_robots=opts.respect_robots,
        )

    with ThreadPoolExecutor(max_workers=max(1, opts.concurrency)) as pool:
        queue = deque(frontier)
        inflight: dict[Any, tuple[str, int]] = {}
        while (queue or inflight) and pages < opts.max_pages:
            if should_stop and should_stop():
                break
            if opts.time_budget_s and time.monotonic() - t0 > opts.time_budget_s:
                yield {"type": "skip", "url": "", "reason": "time budget exhausted"}
                break
            while queue and len(inflight) < opts.concurrency and pages + len(inflight) < opts.max_pages:
                u, d = queue.popleft()
                inflight[pool.submit(work, u)] = (u, d)
            if not inflight:
                break
            done = next(as_completed(list(inflight)))
            u, d = inflight.pop(done)
            try:
                page = done.result()
            except ScrapeError as e:
                errors += 1
                yield {"type": "error", "url": u, "reason": str(e)}
                continue
            except Exception as e:  # pragma: no cover - defensive
                errors += 1
                yield {"type": "error", "url": u, "reason": f"{type(e).__name__}: {e}"}
                continue

            h = page.content_hash
            if h in hashes:
                yield {"type": "skip", "url": u, "reason": "duplicate content"}
                continue
            hashes.add(h)
            if page.canonical and page.canonical != u:
                seen.add(page.canonical)
            pages += 1
            yield {"type": "page", "page": page, "depth": d}

            if d < opts.max_depth:
                for link in page.links:
                    if link not in seen and in_scope(link):
                        seen.add(link)
                        queue.append((link, d + 1))
        for f in inflight:
            f.cancel()

    yield {
        "type": "done",
        "pages": pages,
        "errors": errors,
        "elapsed": round(time.monotonic() - t0, 2),
    }


# ── Module-level default fetcher ─────────────────────────────────────────────

_default: Fetcher | None = None
_default_lock = threading.Lock()


def default_fetcher() -> Fetcher:
    global _default
    with _default_lock:
        if _default is None:
            try:
                from local_mind.config import settings

                cache_dir = settings.data_dir / "web_cache"
                ttl = settings.web_cache_ttl_s
            except Exception:
                cache_dir, ttl = None, CACHE_TTL_S
            _default = Fetcher(cache_dir=cache_dir, cache_ttl=ttl)
        return _default
