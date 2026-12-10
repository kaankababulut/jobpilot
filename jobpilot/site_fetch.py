"""Company websites for outreach: find a company's own about/contact/careers pages and the role address it
publishes there (ik@, kariyer@, info@, ...), with the page it came from as evidence.
Stdlib only. The pure half (HTML parsing, page picking, email filtering, the public-IP check) has no network code,
so every rule is tested offline. The network shell, fetch_site(), builds on it: robots.txt, timeouts, size caps,
politeness delays and SSRF checks on every redirect hop, with the resolver, opener and clock injected so the
tests never touch the network.

KVKK: A role address the company publishes on its own site is an address the company chose to give out for this
kind of contact. A person's address is personal data we have no basis to collect, so we never guess, construct
or keep one."""
import ipaddress
import re
import socket
import ssl
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import Message
from html.parser import HTMLParser
from http.client import HTTPException
from typing import Callable
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

USER_AGENT = "JobPilot-site-fetcher/0.1 (+https://github.com/kaankababulut/jobpilot)"
# Must match the role_email domain in db/migrations/007_outreach.sql (a test checks it), so an address this
# module accepts can always be stored, and one the database would refuse is never offered.
ALLOWED_LOCAL_PARTS = ("info", "ik", "kariyer", "careers", "career", "hr", "jobs", "insankaynaklari")
ROLE_EMAIL_PATTERN = r"^(" + "|".join(ALLOWED_LOCAL_PARTS) + r")@[a-z0-9-]+(\.[a-z0-9-]+)+$"
_ROLE_EMAIL_RE = re.compile(ROLE_EMAIL_PATTERN)  # used with fullmatch: `$` alone would let "\n" through

MAX_TEXT_CHARS = 50_000  # plenty for an about page; the LLM step pays per token for anything more
MAX_LINKS = 1_000        # a 1 MB page of links shouldn't become a 1 MB list in memory
SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})

# Lookbehind: a match can't start mid-word, in any script ("ahmet.ik@" and "barışik@" must not yield "ik@").
# Lookahead: nor end mid-host ("ik@example.com.trévil.test" must not yield "ik@example.com.tr"); a sentence-ending
# "." still works. Local part and host are ASCII, like role_email, so "ＩＫ@" (full-width) never matches.
_EMAIL_RE = re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![\w-]|\.\w)")
_HOST_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
_TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]+")  # real TLDs are letters, so "127.1" or "1.2.3.0x4" isn't a name
# Domains anyone can register under. An address there isn't the company's, so it can't be a "parent" of the site:
# ik@com.tr published on a.example.com.tr, or info@github.io on x.github.io, belongs to someone else.
SHARED_SUFFIXES = frozenset({
    "com.tr", "org.tr", "net.tr", "gen.tr", "edu.tr", "gov.tr", "bel.tr", "k12.tr", "av.tr", "biz.tr", "info.tr",
    "web.tr", "tv.tr", "co.uk", "org.uk", "github.io", "gitlab.io", "netlify.app", "vercel.app", "herokuapp.com",
    "azurewebsites.net", "blogspot.com", "wixsite.com", "myshopify.com", "webflow.io"})

PAGE_KEYWORDS = ("about", "hakkimizda", "kurumsal", "contact", "iletisim", "careers", "kariyer",
                 "insan-kaynaklari")
PAGE_SEGMENTS = ("ik",)  # too short for a substring match ("/bike"), so it must be a whole path segment


def fold(s: str) -> str:
    """Lowercase with accents dropped, for keyword matching only: "İLETİŞİM", "ILETISIM" and "iletişim" (composed
    or decomposed) all become "iletisim". ı and İ go first, because ı has no decomposition and "İ".lower() keeps a
    combining dot; NFKD then splits ş into s + cedilla, and dropping the combining marks leaves plain ASCII."""
    s = unicodedata.normalize("NFKD", s.replace("ı", "i").replace("İ", "i"))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


class PageParser(HTMLParser):
    """Collects a page's visible text, its links (absolute URL, link text) and its mailto: targets.
    HTMLParser never raises on bad markup; an unclosed <script> just hides the rest of the page."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []
        self.mailtos: list[str] = []
        self._chunks: list[str] = []
        self._size = 0
        self._skip = 0                         # depth inside SKIP_TAGS, so nested <svg> closes correctly
        self._href: str | None = None          # the open <a>'s resolved href
        self._link_text: list[str] = []

    @property
    def text(self) -> str:
        return " ".join(" ".join(self._chunks).split())[:MAX_TEXT_CHARS]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(" ")  # tags separate words: "<p>a</p><p>b</p>" is "a b", not "ab"
        if tag in SKIP_TAGS:
            self._skip += 1
        elif tag == "a":
            self._close_link()  # an unclosed <a> ends where the next one starts
            href = (dict(attrs).get("href") or "").strip()
            if href:
                self._open_link(href)

    def handle_endtag(self, tag: str) -> None:
        self._add(" ")
        if tag in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)  # a stray </svg> mustn't go negative
        elif tag == "a":
            self._close_link()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self._add(data)
        if self._href is not None:
            self._link_text.append(data)

    def close(self) -> None:
        super().close()
        self._close_link()

    def _add(self, s: str) -> None:
        if self._size < MAX_TEXT_CHARS * 2:  # x2 leaves room for whitespace that collapsing removes
            self._chunks.append(s)
            self._size += len(s)

    def _open_link(self, href: str) -> None:
        if href.lower().startswith("mailto:"):
            target = unquote(href[len("mailto:"):].split("?", 1)[0])  # drop ?subject=...
            targets = [t.strip() for t in target.split(",") if t.strip()]
            self.mailtos.extend(targets[:MAX_LINKS - len(self.mailtos)])
            return
        try:
            self._href = urljoin(self.base_url, href)
        except ValueError:  # e.g. "http://[broken" — skip the link, keep parsing
            self._href = None

    def _close_link(self) -> None:
        if self._href is not None and len(self.links) < MAX_LINKS:
            self.links.append((self._href, " ".join(" ".join(self._link_text).split())))
        self._href, self._link_text = None, []


def site_domain(url: str) -> str | None:
    """The bare lowercase host of an http(s) URL ("www." stripped), or None if we must not fetch it.
    Rejects userinfo ("user@host" tricks a reader about where the URL goes), any port but the scheme's own
    (80 for http, 443 for https: "http://x:443" talks plain HTTP to a TLS port, a common filter bypass), IP literals
    (a company site has a name; a raw IP is how SSRF reaches internal addresses) and hosts whose last label isn't
    a real TLD shape (letters, or xn-- punycode), which also catches numeric hosts like "127.1" or "1.2.3.0x4"."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not _scheme_port_ok(parts.scheme, port) or "@" in parts.netloc or not host:
        return None
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii")  # şirket.com.tr -> xn--irket-..., the form DNS and 007 use
    except UnicodeError:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not _HOST_RE.fullmatch(host) or not _TLD_RE.fullmatch(host.rsplit(".", 1)[-1]):
        return None
    return host


def _page_url(url: str) -> str | None:
    """url without its fragment, if it's http(s) on its scheme's default port; else None."""
    url = urldefrag(url.strip())[0]
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not _scheme_port_ok(parts.scheme, port):
        return None
    return url


def _scheme_port_ok(scheme: str, port: int | None) -> bool:
    default = {"http": 80, "https": 443}.get(scheme.lower())
    return default is not None and port in (None, default)


def _wanted(url: str, link_text: str) -> bool:
    path = fold(unquote(urlsplit(url).path))  # "/hakk%C4%B1m%C4%B1zda" is "/hakkımızda"
    text = fold(link_text)
    if any(k in path or k in text for k in PAGE_KEYWORDS):
        return True
    return any(seg in PAGE_SEGMENTS for seg in path.split("/"))


def pick_pages(home_url: str, links: list[tuple[str, str]], limit: int = 5) -> list[str]:
    """The pages worth reading: the home page first, then same-host about/contact/careers links in page order.
    Same host only (www-insensitive): a link to another domain is never followed, even a subdomain."""
    home, domain = _page_url(home_url), site_domain(home_url)
    if not home or not domain or limit < 1:
        return []
    pages, seen = [home], {_page_key(home)}
    for href, link_text in links:
        if len(pages) >= limit:
            break
        url = _page_url(href)
        if not url or site_domain(url) != domain or _page_key(url) in seen or not _wanted(url, link_text):
            continue
        pages.append(url)
        seen.add(_page_key(url))
    return pages


def _page_key(url: str) -> tuple[str, str]:
    # Scheme and "www." don't make a different page: www.x/ and x/ are fetched once
    parts = urlsplit(url)
    return parts.path or "/", parts.query


def _domain_ok(email_domain: str, site: str) -> bool:
    # Equal, or the site is a subdomain of the email's domain (site kariyer.acme.com.tr may publish
    # ik@acme.com.tr). Never the reverse: a parent site can't vouch for a subdomain's or a stranger's mailbox.
    # A shared suffix (com.tr, github.io, ...) or a bare TLD is never a company's domain, so it's refused even
    # as a "parent". SHARED_SUFFIXES is a short list, not the full public-suffix list: it covers the suffixes
    # Turkish company sites and free hosting actually use, and a send still needs the owner's approval.
    if "." not in email_domain or email_domain in SHARED_SUFFIXES:
        return False
    return email_domain == site or site.endswith("." + email_domain)


def extract_emails(text: str, mailtos: list[str], site_domain: str, source_url: str) -> list[tuple[str, str]]:
    """Role addresses on the site's own domain, as (email, source_url), deduped in first-seen order
    (mailto: targets first, then the visible text).
    No de-obfuscation: "ik [at] acme.com.tr" is ignored on purpose. A company that hides an address from
    scrapers has told us not to collect it, and we respect that.
    HTML entities ("ik&#64;acme.com.tr") and %40 in a mailto: are decoded (by PageParser) all the same: that's
    not de-obfuscation but the address the browser shows or opens, so the company did publish it."""
    site = site_domain.lower().rstrip(".")
    site = site[4:] if site.startswith("www.") else site
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for chunk in [*mailtos, text]:
        for match in _EMAIL_RE.findall(chunk):
            email = match.lower()
            domain = email.rsplit("@", 1)[1]
            if email in seen or not _ROLE_EMAIL_RE.fullmatch(email) or not _domain_ok(domain, site):
                continue
            seen.add(email)
            found.append((email, source_url))
    return found


def is_public_address(ip_str: str) -> bool:
    """True only for a globally routable unicast address: what a resolved company host must be before we connect.
    An IPv4-mapped IPv6 address (::ffff:127.0.0.1) is judged as the IPv4 address it really is."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


# --- The network shell ---
# DNS rebinding, the residual risk: _Fetcher resolves the host and checks every address, then urllib resolves it
# again to connect. A hostile DNS server could answer "public" to us and "127.0.0.1" a moment later to urllib.
# Closing that gap means connecting to the checked IP ourselves (custom HTTPS connection with SNI), which is a lot
# of code for this use: a tool run on the owner's PC, against domains the owner confirmed, never deployed in Azure
# (where a metadata endpoint would make SSRF worth far more). Never run it in the cloud without closing this gap.
# HTTPS narrows the gap a little: a rebound internal host must also show a valid certificate for the company's name,
# which most can't. Plain http:// gets no such check, so there the gap is fully open.
# Timeouts: FETCH_TIMEOUT bounds each socket read, PAGE_DEADLINE the whole body (a server dripping one byte every
# 9 s would otherwise keep us for hours). Slow headers are still bounded only by the per-read timeout, and
# getaddrinfo has no timeout of its own: a hanging DNS server holds us as long as the OS resolver lets it.

FETCH_TIMEOUT = 10          # seconds, per socket operation (connect, each read)
PAGE_DEADLINE = 30          # seconds for one response's body, however it trickles in
READ_CHUNK = 64 * 1024
MAX_BYTES = 1_000_000       # per response; a company page is far smaller, and a bigger one is cut, not refused
MAX_REDIRECTS = 3
MIN_GAP = 1.0               # seconds between two requests to a site, at least
MAX_CRAWL_DELAY = 30.0      # a site asking for more is skipped: 5 pages would take minutes
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_URL_SAFE = "/%:@!$&'()*+,;=?"  # kept as-is when percent-encoding a path or query; the rest becomes %XX


@dataclass(frozen=True)
class SiteSnapshot:
    """What one company site gave us. skipped_reason is set when the site (or its home page) couldn't be read;
    pages and emails then hold whatever was read before that, usually nothing."""
    domain: str
    home_url: str
    pages: list[tuple[str, str]] = field(default_factory=list)   # (final URL, visible text)
    emails: list[tuple[str, str]] = field(default_factory=list)  # (role address, URL of the page it was on)
    skipped_reason: str | None = None
    truncated: list[str] = field(default_factory=list)           # page URLs whose body was cut at MAX_BYTES


class _Refused(Exception):
    """A request we refused to make, or whose answer we can't use; the message says why."""


@dataclass(frozen=True)
class _Response:
    url: str          # the final URL, after redirects
    status: int
    ctype: str        # "" when the header is missing
    text: str         # empty unless 2xx with the accepted content type
    truncated: bool


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would follow a redirect without asking us. Returning None turns the 3xx into an HTTPError that
    # _Fetcher sees, so the next hop passes the same guards (domain, robots, public IP) before any connection.
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _default_opener() -> urllib.request.OpenerDirector:
    """Only what fetching a web page needs. build_opener() would also add file:, ftp: and data: handlers and a
    ProxyHandler that reads HTTP(S)_PROXY (through a proxy, the address we checked isn't the one we'd reach)."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(), _NoRedirect()):
        opener.add_handler(handler)
    return opener


def _wire_url(url: str) -> str:
    """url as it goes on the wire: IDNA host, non-ASCII path/query percent-encoded, no fragment.
    Only called after site_domain() accepted the URL, so the host exists and encodes."""
    parts = urlsplit(url.strip())
    host = parts.hostname.rstrip(".").encode("idna").decode("ascii")
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme.lower(), netloc, quote(parts.path or "/", safe=_URL_SAFE),
                       quote(parts.query, safe=_URL_SAFE), ""))


def _content_type(raw: str | None) -> tuple[str, str | None]:
    if not raw:
        return "", None
    m = Message()
    m["Content-Type"] = raw
    return m.get_content_type(), m.get_content_charset()


def _decode(body: bytes, charset: str | None) -> str:
    # The header's charset, else UTF-8. A <meta charset> in the page is ignored: rare on sites that send none.
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:  # a charset name Python doesn't know
        return body.decode("utf-8", errors="replace")


class _Fetcher:
    """Makes every request for one site through the same guards, and paces them."""

    def __init__(self, domain: str, resolver: Callable, opener, sleep: Callable[[float], None],
                 clock: Callable[[], float]):
        self.domain, self.resolver, self.opener = domain, resolver, opener
        self.sleep, self.clock = sleep, clock
        self.robots: RobotFileParser | None = None  # None only while fetching robots.txt itself
        self.gap = MIN_GAP
        self._last: float | None = None

    def get(self, url: str, accept: str, wanted: Callable[[str], bool]) -> _Response:
        """GET url, following up to MAX_REDIRECTS redirects, each hop re-checked. The body is read only for a 2xx
        whose content type passes `wanted`. Raises _Refused for a guard, a network error, a body slower than
        PAGE_DEADLINE or too many hops."""
        for _ in range(MAX_REDIRECTS + 1):
            url = self._check(url)
            self._pace()
            start = self.clock()  # after the politeness wait, which isn't the server's slowness
            resp = self._open(url, accept)
            try:
                status = resp.status
                location = resp.headers.get("Location") if status in _REDIRECT_CODES else None
                if location:
                    url = urldefrag(urljoin(url, location.strip()))[0]
                    continue
                ctype, charset = _content_type(resp.headers.get("Content-Type"))
                if not 200 <= status < 300 or not wanted(ctype):
                    return _Response(url, status, ctype, "", False)
                body = self._read(resp, start)
            except (OSError, HTTPException) as e:  # e.g. a timeout mid-read
                raise _Refused(f"network: {type(e).__name__}") from e
            finally:
                resp.close()
                self._last = self.clock()  # the gap runs from the end of one request to the start of the next
            return _Response(url, status, ctype, _decode(body[:MAX_BYTES], charset), len(body) > MAX_BYTES)
        raise _Refused("too many redirects")

    def _read(self, resp, start: float) -> bytes:
        # Up to MAX_BYTES + 1 (one byte over tells us the body was cut), in chunks so the deadline is checked
        # as it goes: a single read(cap) would wait on a slow server for as long as it keeps sending.
        chunks: list[bytes] = []
        size = 0
        while size <= MAX_BYTES:
            chunk = resp.read(min(READ_CHUNK, MAX_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if self.clock() - start > PAGE_DEADLINE:
                raise _Refused("network: too slow")
        return b"".join(chunks)

    def _check(self, url: str) -> str:
        if site_domain(url) != self.domain:  # also refuses other schemes, other ports, userinfo and IP literals
            raise _Refused("off-site or not http(s) on port 80/443")
        url = _wire_url(url)
        if self.robots is not None and not self.robots.can_fetch(USER_AGENT, url):
            raise _Refused("robots: disallowed")
        parts = urlsplit(url)
        try:
            infos = self.resolver(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80),
                                  type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            raise _Refused("dns: lookup failed") from e
        addresses = {info[4][0] for info in infos}
        # ANY non-public address refuses the host: we can't choose which one urllib will connect to
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise _Refused("dns: non-public address")
        return url

    def _pace(self) -> None:
        if self._last is not None:
            wait = self._last + self.gap - self.clock()
            if wait > 0:
                self.sleep(wait)

    def _open(self, url: str, accept: str):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        try:
            return self.opener.open(req, timeout=FETCH_TIMEOUT)
        except urllib.error.HTTPError as e:  # 3xx/4xx/5xx: still a response with a status and headers
            return e
        except (OSError, HTTPException) as e:  # URLError, timeouts, resets, bad status lines
            self._last = self.clock()  # no response for get() to stamp after, so stamp the failure here
            raise _Refused(f"network: {type(e).__name__}") from e


def _robots(f: _Fetcher, home: str) -> RobotFileParser | str:
    """The site's robots rules, or the reason to skip the site. RobotFileParser.read() is never called: it would
    fetch with its own urllib call, outside every guard here."""
    parts = urlsplit(home)
    url = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
    try:
        r = f.get(url, accept="text/plain", wanted=lambda ctype: ctype != "text/html")
    except _Refused:
        return "robots: unreachable"
    if r.status in (401, 403):
        return "robots: forbidden"  # urllib.robotparser's own rule: a locked robots.txt means keep out
    if r.status == 429 or not 200 <= r.status < 500:
        return "robots: unreachable"  # 5xx or 429 (we can't know the rules now), or a 3xx with no Location
    rp = RobotFileParser(url)
    # A 4xx means "no robots.txt": everything allowed (r.text is empty). So does a 200 served as text/html: many
    # sites answer /robots.txt with their HTML "not found" page, which holds no rules. Any other type, or none,
    # is parsed: servers often send robots.txt as application/octet-stream or with no Content-Type at all.
    rp.parse(r.text.splitlines())
    return rp


def fetch_site(url: str, *, resolver: Callable = socket.getaddrinfo, opener=None,
               sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
               max_pages: int = 5) -> SiteSnapshot:
    """Read a company site politely: robots.txt, the home page, then up to max_pages - 1 about/contact/careers
    pages it links to, collecting role addresses with the page each came from.
    A normal site failure (unreachable, refused, robots says no) comes back as skipped_reason, never an exception."""
    if max_pages < 1:
        raise ValueError("max_pages must be at least 1")
    domain, page = site_domain(url), _page_url(url)
    if domain is None or page is None:
        return SiteSnapshot("", url, skipped_reason="bad url")
    home = _wire_url(page)
    pages: list[tuple[str, str]] = []
    emails: list[tuple[str, str]] = []
    truncated: list[str] = []

    def snapshot(reason: str | None = None) -> SiteSnapshot:
        return SiteSnapshot(domain, home, pages, emails, reason, truncated)

    f = _Fetcher(domain, resolver, opener or _default_opener(), sleep, clock)
    rp = _robots(f, home)
    if isinstance(rp, str):
        return snapshot(rp)
    delay = float(rp.crawl_delay(USER_AGENT) or 0)
    if delay > MAX_CRAWL_DELAY:
        return snapshot("robots: crawl-delay too large")
    f.robots, f.gap = rp, max(MIN_GAP, delay)

    def read(page_url: str) -> PageParser | str:
        try:
            r = f.get(page_url, accept="text/html", wanted=lambda ctype: ctype == "text/html")
        except _Refused as e:
            return str(e)
        if not 200 <= r.status < 300:
            return f"HTTP {r.status}"
        if r.ctype != "text/html":
            return f"not html ({r.ctype or 'no content type'})"
        if any(u == r.url for u, _ in pages):  # a picked link that redirected to a page we already have
            return "duplicate"
        parser = PageParser(r.url)
        parser.feed(r.text)
        parser.close()
        pages.append((r.url, parser.text))
        if r.truncated:
            truncated.append(r.url)
        known = {e for e, _ in emails}
        emails.extend(x for x in extract_emails(parser.text, parser.mailtos, domain, r.url) if x[0] not in known)
        return parser

    home_page = read(home)
    if isinstance(home_page, str):
        return snapshot(f"home: {home_page}")
    for page_url in pick_pages(pages[0][0], home_page.links, limit=max_pages)[1:]:
        read(page_url)  # one page failing (timeout, 404, refused redirect) just leaves it out
    return snapshot()
