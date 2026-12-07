"""Company websites for outreach: find a company's own about/contact/careers pages and the role address it
publishes there (ik@, kariyer@, info@, ...), with the page it came from as evidence.
This step is the pure half (HTML parsing, page picking, email filtering, the public-IP check), stdlib only and
with no network code, so every rule is tested offline. The fetching shell (robots.txt, timeouts, size caps,
SSRF checks on every redirect hop) builds on these functions.

KVKK: A role address the company publishes on its own site is an address the company chose to give out for this
kind of contact. A person's address is personal data we have no basis to collect, so we never guess, construct
or keep one."""
import ipaddress
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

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
    Rejects userinfo ("user@host" tricks a reader about where the URL goes), ports other than 80/443, IP literals
    (a company site has a name; a raw IP is how SSRF reaches internal addresses) and hosts whose last label isn't
    a real TLD shape (letters, or xn-- punycode), which also catches numeric hosts like "127.1" or "1.2.3.0x4"."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if (parts.scheme.lower() not in ("http", "https") or "@" in parts.netloc or not host
            or port not in (None, 80, 443)):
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
    """url without its fragment, if it's http(s) on the default port; else None."""
    url = urldefrag(url.strip())[0]
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or port not in (None, 80, 443):
        return None
    return url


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
