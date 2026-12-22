"""HTTP fetching and HTML cleaning (the 'request, parse, clean' step)."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 SprintoLeadEngine/1.0")
MAX_TEXT_CHARS = 15000
MIN_TEXT_CHARS = 80   # less than this = an empty JavaScript shell

_client: httpx.Client | None = None
_robots: dict[str, RobotFileParser | None] = {}


def transport() -> httpx.BaseTransport | None:
    """In demo mode every request (news, websites, job boards, search, Hunter, LLM) is answered
    by the offline sandbox in demo.py instead of the internet."""
    from . import config
    if config.DEMO:
        from . import demo
        return httpx.MockTransport(demo.handle)
    return None


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=True,
            transport=transport(),
        )
    return _client


def reset() -> None:
    """Drop cached clients (after switching demo mode on or off)."""
    global _client
    _client = None
    _robots.clear()


@dataclass
class Page:
    url: str
    final_url: str = ""
    status: int | None = None
    title: str = ""
    text: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)  # (absolute url, anchor text)
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.error and len(self.text) > MIN_TEXT_CHARS


def allowed_by_robots(url: str) -> bool:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = RobotFileParser()
        r = get(base + "/robots.txt", retries=0, timeout=8)
        if r is not None and r.status_code == 200 and "html" not in r.headers.get("content-type", ""):
            rp.parse(r.text.splitlines())
            _robots[base] = rp
        else:
            _robots[base] = None
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(UA, url)


MAX_BYTES = 3_000_000
DEADLINE_S = 25


@dataclass
class Resp:
    """A fully-read response. Reads are capped in time and size so one slow server can't stall a run."""
    status_code: int
    url: str
    headers: httpx.Headers
    content: bytes
    encoding: str

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    def json(self):
        import json
        return json.loads(self.content)


def _read(url: str, method: str = "GET", deadline: float = DEADLINE_S, **kw) -> Resp:
    start = time.monotonic()
    with client().stream(method, url, **kw) as r:
        chunks, size = [], 0
        for chunk in r.iter_bytes():
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_BYTES or time.monotonic() - start > deadline:
                break
        return Resp(r.status_code, str(r.url), r.headers, b"".join(chunks), r.encoding or "utf-8")


def get(url: str, retries: int = 1, **kw) -> Resp | None:
    for attempt in range(retries + 1):
        try:
            r = _read(url, **kw)
            if r.status_code in (429, 502, 503) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return r
        except (httpx.HTTPError, httpx.StreamError, UnicodeError, OSError):
            if attempt < retries:
                time.sleep(1)
    return None


def post(url: str, json_body: dict, headers: dict | None = None, timeout: float = 60) -> Resp | None:
    try:
        return _read(url, method="POST", deadline=timeout, json=json_body, headers=headers or {}, timeout=timeout)
    except (httpx.HTTPError, httpx.StreamError, OSError):
        return None


def fetch_page(url: str, respect_robots: bool = True) -> Page:
    page = Page(url=url)
    if respect_robots and not allowed_by_robots(url):
        page.error = "blocked by robots.txt"
        return page
    r = get(url)
    if r is None:
        page.error = "network error"
        return page
    page.status = r.status_code
    page.final_url = str(r.url)
    ctype = r.headers.get("content-type", "")
    if r.status_code != 200:
        page.error = f"HTTP {r.status_code}"
        return page
    if "html" not in ctype and "xml" not in ctype and ctype:
        page.error = f"not HTML ({ctype.split(';')[0]})"
        return page
    page.title, page.text, page.links = clean_html(r.text, page.final_url)
    if len(page.text) <= MIN_TEXT_CHARS:
        page.error = "page has almost no text (likely JavaScript-rendered)"
    return page


def clean_html(html: str, base_url: str) -> tuple[str, str, list[tuple[str, str]]]:
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:200]
    desc = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
    links: list[tuple[str, str]] = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absu = urljoin(base_url, href).split("#")[0]
        if absu in seen:
            continue
        seen.add(absu)
        links.append((absu, a.get_text(" ", strip=True)[:80]))
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template", "form"]):
        tag.decompose()
    text = soup.get_text("\n")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    # drop exact-duplicate lines (menus repeated in header and footer)
    out, seen_lines = [], set()
    for ln in lines:
        if ln not in seen_lines:
            seen_lines.add(ln)
            out.append(ln)
    body = "\n".join(out)
    if desc and desc.get("content"):
        body = desc["content"].strip() + "\n" + body
    return title, body[:MAX_TEXT_CHARS], links


def domain_of(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


def same_site(url: str, domain: str) -> bool:
    host = domain_of(url)
    return host == domain or host.endswith("." + domain)
