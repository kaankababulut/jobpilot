"""Tests for jobpilot.site_fetch's network shell (fetch_site). No network: every test injects a fake opener that
serves canned responses, a fake resolver and a fake clock whose time only moves when the code sleeps."""
import socket
import urllib.error
import urllib.request
from email.message import Message

import pytest

from jobpilot import site_fetch as sf
from jobpilot.site_fetch import USER_AGENT, SiteSnapshot, fetch_site

HOME = "https://example.com.tr/"
ROBOTS = "https://example.com.tr/robots.txt"
PUBLIC_IP = "93.184.216.34"
HTML = "text/html; charset=utf-8"


def resp(body: str | bytes = b"", status: int = 200, ctype: str | None = HTML, **headers: str) -> tuple:
    return status, {**({"Content-Type": ctype} if ctype else {}), **headers}, body


def robots(text: str = "User-agent: *\nAllow: /\n") -> tuple:
    return resp(text, ctype="text/plain")


def redirect(to: str, status: int = 301) -> tuple:
    return resp(status=status, ctype=None, Location=to)


class FakeResponse:
    """Serves its body in pieces like a socket would, recording each read(n) and, for a slow server, moving the
    fake clock forward on every read."""

    def __init__(self, url: str, status: int, headers: dict, body: bytes, opener: "FakeOpener", per_read: float):
        self.url, self.status, self.headers, self._body, self._pos = url, status, Message(), body, 0
        for k, v in headers.items():
            self.headers[k] = v
        self._opener, self._per_read = opener, per_read

    def read(self, n: int = -1) -> bytes:
        self._opener.reads.append((self.url, n))
        if self._opener.clock is not None:
            self._opener.clock.t += self._per_read
        end = len(self._body) if n < 0 else self._pos + n
        chunk, self._pos = self._body[self._pos:end], min(end, len(self._body))
        return chunk

    def close(self) -> None:
        pass


class FakeOpener:
    """Serves routes[url]: (status, headers, body[, seconds per read]), or raises it if it's an exception
    (urllib.error.HTTPError included, as the real opener does for 3xx/4xx/5xx). Unknown URLs are 404.
    Records every request so tests can check what was asked, how, and in what order."""

    def __init__(self, routes: dict, clock: "FakeClock | None" = None):
        self.routes, self.clock, self.requests, self.reads = routes, clock, [], []

    def open(self, req, timeout=None):
        self.requests.append({"url": req.full_url, "ua": req.get_header("User-agent"),
                              "accept": req.get_header("Accept"), "timeout": timeout})
        route = self.routes.get(req.full_url, resp("not found", status=404))
        if isinstance(route, BaseException):
            raise route
        status, headers, body, *per_read = route
        body = body.encode() if isinstance(body, str) else body
        return FakeResponse(req.full_url, status, headers, body, self, per_read[0] if per_read else 0.0)

    @property
    def urls(self) -> list[str]:
        return [r["url"] for r in self.requests]


class FakeResolver:
    def __init__(self, hosts: dict | None = None):
        self.hosts, self.calls = hosts or {}, []

    def __call__(self, host, port, *args, **kwargs):
        self.calls.append((host, port))
        ips = self.hosts.get(host, [PUBLIC_IP])
        if isinstance(ips, BaseException):
            raise ips
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ips]


class FakeClock:
    def __init__(self):
        self.t, self.sleeps = 100.0, []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def run(routes: dict, url: str = HOME, hosts: dict | None = None, **kw) -> tuple[SiteSnapshot, FakeOpener, FakeClock]:
    clock = FakeClock()
    opener = FakeOpener(routes, clock)
    snap = fetch_site(url, resolver=FakeResolver(hosts), opener=opener, sleep=clock.sleep, clock=clock, **kw)
    return snap, opener, clock


HOME_HTML = ('<html><body><h1>Örnek A.Ş.</h1><a href="/kariyer">Kariyer</a> <a href="/iletisim">İletişim</a>'
             '<a href="/urunler">Ürünler</a> <a href="https://other.test/kariyer">Partner</a>'
             '<p>Genel: info@example.com.tr</p></body></html>')
SITE = {
    ROBOTS: robots(),
    HOME: resp(HOME_HTML),
    "https://example.com.tr/kariyer": resp('<p>Başvuru: <a href="mailto:ik@example.com.tr">İK</a></p>'),
    "https://example.com.tr/iletisim": resp("<p>info@example.com.tr veya kariyer@example.com.tr</p>"),
}


# --- The happy path ---

def test_happy_path_reads_home_and_picked_pages_with_email_sources():
    snap, opener, _ = run(SITE)
    assert snap.skipped_reason is None and snap.domain == "example.com.tr" and snap.home_url == HOME
    assert opener.urls == [ROBOTS, HOME, "https://example.com.tr/kariyer", "https://example.com.tr/iletisim"]
    assert [u for u, _ in snap.pages] == opener.urls[1:]
    assert "Örnek A.Ş." in snap.pages[0][1]
    # deduped across pages, the first source kept (info@ is on home AND iletisim)
    assert snap.emails == [("info@example.com.tr", HOME),
                           ("ik@example.com.tr", "https://example.com.tr/kariyer"),
                           ("kariyer@example.com.tr", "https://example.com.tr/iletisim")]
    assert snap.truncated == []


def test_every_request_sends_user_agent_accept_and_timeout_including_robots():
    _, opener, _ = run(SITE)
    assert all(r["ua"] == USER_AGENT and r["timeout"] == 10 for r in opener.requests)
    assert opener.requests[0]["accept"] == "text/plain"  # robots.txt
    assert {r["accept"] for r in opener.requests[1:]} == {"text/html"}


def test_bodies_are_read_in_chunks_until_eof():
    _, opener, _ = run(SITE)
    assert all(0 < n <= sf.READ_CHUNK for _, n in opener.reads)
    assert [u for u, _ in opener.reads].count(HOME) == 2  # the body, then b"" (EOF)


def test_a_big_body_is_read_to_exactly_the_cap_plus_one():
    _, opener, _ = run({**SITE, HOME: resp(b"a" * (3 * sf.MAX_BYTES))})
    assert sum(n for u, n in opener.reads if u == HOME) == sf.MAX_BYTES + 1


# --- Slow servers (slowloris) ---

def test_a_body_trickling_past_the_deadline_is_refused():
    # 200 KB in 64 KiB chunks = 4 reads; 10 s each puts the 4th past PAGE_DEADLINE (30 s)
    snap, _, _ = run({**SITE, HOME: (200, {"Content-Type": HTML}, b"a" * 200_000, 10.0)})
    assert snap.skipped_reason == "home: network: too slow" and snap.pages == []


def test_a_slow_picked_page_only_loses_that_page():
    snap, _, _ = run({**SITE, "https://example.com.tr/kariyer": (200, {"Content-Type": HTML}, b"a" * 200_000, 10.0)})
    assert snap.skipped_reason is None
    assert [u for u, _ in snap.pages] == [HOME, "https://example.com.tr/iletisim"]


def test_a_slow_body_inside_the_deadline_is_kept():
    snap, _, _ = run({**SITE, HOME: (200, {"Content-Type": HTML}, b"a" * 200_000, 5.0)})  # 4-5 reads, <= 25 s
    assert snap.skipped_reason is None and snap.pages[0][0] == HOME


def test_the_politeness_wait_does_not_count_toward_the_deadline():
    # Crawl-delay 25 s plus 4 x 6 s of reads: over 30 s together, but the body itself took 24 s
    snap, _, _ = run({**SITE, ROBOTS: robots("User-agent: *\nCrawl-delay: 25\n"),
                      HOME: (200, {"Content-Type": HTML}, b"a" * 200_000, 6.0)}, max_pages=1)
    assert snap.skipped_reason is None


def test_the_gap_runs_from_the_end_of_the_body():
    # A read that took 3 s ends the request 3 s later; the next request still waits a full second after it
    _, opener, clock = run({**SITE, HOME: (200, {"Content-Type": HTML}, HOME_HTML.encode(), 3.0)}, max_pages=2)
    assert clock.sleeps == [1.0, 1.0]


def test_max_pages_counts_the_home_page():
    snap, opener, _ = run(SITE, max_pages=2)
    assert opener.urls == [ROBOTS, HOME, "https://example.com.tr/kariyer"]
    assert len(snap.pages) == 2
    snap, opener, _ = run(SITE, max_pages=1)
    assert opener.urls == [ROBOTS, HOME]


def test_max_pages_below_one_is_a_programming_error():
    with pytest.raises(ValueError):
        run(SITE, max_pages=0)


def test_a_bad_url_is_skipped_without_any_request():
    for url in ("ftp://example.com.tr/", "https://example.com.tr:8080/", "https://10.0.0.1/", "not a url"):
        snap, opener, _ = run(SITE, url=url)
        assert snap.skipped_reason == "bad url" and opener.requests == []


# --- robots.txt ---

def test_robots_disallow_skips_those_pages_only():
    snap, opener, _ = run({**SITE, ROBOTS: robots("User-agent: *\nDisallow: /kariyer\n")})
    assert "https://example.com.tr/kariyer" not in opener.urls
    assert [u for u, _ in snap.pages] == [HOME, "https://example.com.tr/iletisim"]
    assert snap.skipped_reason is None


def test_robots_disallow_for_our_agent_by_name():
    snap, opener, _ = run({**SITE, ROBOTS: robots("User-agent: JobPilot-site-fetcher\nDisallow: /\n")})
    assert opener.urls == [ROBOTS] and snap.pages == []
    assert snap.skipped_reason == "home: robots: disallowed"


@pytest.mark.parametrize("status", [401, 403])
def test_robots_401_403_means_everything_disallowed(status):
    snap, opener, _ = run({**SITE, ROBOTS: resp("no", status=status, ctype="text/plain")})
    assert snap.skipped_reason == "robots: forbidden" and opener.urls == [ROBOTS] and snap.pages == []


@pytest.mark.parametrize("ctype", [None, "application/octet-stream", "text/plain; charset=utf-8"])
def test_robots_without_an_html_type_is_still_parsed(ctype):
    snap, opener, _ = run({**SITE, ROBOTS: resp("User-agent: *\nDisallow: /\n", ctype=ctype)})
    assert snap.skipped_reason == "home: robots: disallowed" and opener.urls == [ROBOTS]


def test_robots_404_means_everything_allowed():
    snap, opener, _ = run({k: v for k, v in SITE.items() if k != ROBOTS})
    assert snap.skipped_reason is None and len(snap.pages) == 3


def test_robots_404_as_http_error_from_a_real_opener_is_allowed_too():
    # urllib raises HTTPError for 4xx/5xx; the shell must treat it as a response, not a network failure
    err = urllib.error.HTTPError(ROBOTS, 404, "Not Found", Message(), None)
    snap, _, _ = run({**SITE, ROBOTS: err})
    assert snap.skipped_reason is None and len(snap.pages) == 3


def test_robots_served_as_html_holds_no_rules():
    snap, _, _ = run({**SITE, ROBOTS: resp("<html>Disallow: /</html>")})
    assert snap.skipped_reason is None and len(snap.pages) == 3


@pytest.mark.parametrize("route", [urllib.error.URLError("timed out"), TimeoutError(), ConnectionResetError(),
                                   resp("oops", status=500, ctype="text/plain"),
                                   resp("busy", status=503, ctype="text/plain"),
                                   resp("slow down", status=429, ctype="text/plain")])
def test_robots_network_error_or_5xx_skips_the_site(route):
    snap, opener, _ = run({**SITE, ROBOTS: route})
    assert snap.skipped_reason == "robots: unreachable" and opener.urls == [ROBOTS] and snap.pages == []


def test_robots_redirect_off_site_skips_the_site():
    snap, opener, _ = run({**SITE, ROBOTS: redirect("https://other.test/robots.txt")})
    assert snap.skipped_reason == "robots: unreachable" and opener.urls == [ROBOTS]


def test_robots_redirect_within_the_site_is_followed():
    snap, opener, _ = run({**SITE, ROBOTS: redirect("https://www.example.com.tr/robots.txt"),
                           "https://www.example.com.tr/robots.txt": robots("User-agent: *\nDisallow: /iletisim\n")})
    assert "https://example.com.tr/iletisim" not in opener.urls and len(snap.pages) == 2


# --- Politeness ---

def test_at_least_one_second_between_requests():
    _, opener, clock = run(SITE)
    assert clock.sleeps == [1.0] * (len(opener.requests) - 1)


def test_no_sleep_when_the_gap_already_passed():
    opener, clock = FakeOpener(SITE), FakeClock()

    def slow_clock() -> float:  # every clock read is 5 s later: requests are slow, the gap has passed
        clock.t += 5
        return clock.t
    fetch_site(HOME, resolver=FakeResolver(), opener=opener, sleep=clock.sleep, clock=slow_clock)
    assert clock.sleeps == []


def test_crawl_delay_is_honoured():
    _, opener, clock = run({**SITE, ROBOTS: robots("User-agent: *\nCrawl-delay: 7\n")})
    assert clock.sleeps == [7.0] * (len(opener.requests) - 1)


def test_crawl_delay_over_the_cap_skips_the_site():
    snap, opener, clock = run({**SITE, ROBOTS: robots("User-agent: *\nCrawl-delay: 31\n")})
    assert snap.skipped_reason == "robots: crawl-delay too large" and opener.urls == [ROBOTS]
    assert clock.sleeps == []


# --- Redirects ---

def test_redirect_within_the_site_is_followed_and_the_final_url_kept():
    routes = {**SITE, HOME: redirect("https://www.example.com.tr/"),
              "https://www.example.com.tr/": resp('<a href="/kariyer">Kariyer</a> ik@example.com.tr')}
    snap, opener, _ = run(routes)
    assert snap.pages[0][0] == "https://www.example.com.tr/"
    assert snap.emails[0] == ("ik@example.com.tr", "https://www.example.com.tr/")
    assert "https://www.example.com.tr/kariyer" in opener.urls


def test_redirect_to_another_domain_is_refused():
    snap, opener, _ = run({**SITE, HOME: redirect("https://evil.test/")})
    assert "https://evil.test/" not in opener.urls
    assert snap.skipped_reason == "home: off-site or not http(s) on port 80/443"


def test_redirect_to_a_private_ip_is_refused():
    snap, opener, _ = run({**SITE, HOME: redirect("https://www.example.com.tr/")},
                          hosts={"www.example.com.tr": ["10.0.0.5"]})
    assert "https://www.example.com.tr/" not in opener.urls
    assert snap.skipped_reason == "home: dns: non-public address"


@pytest.mark.parametrize("target", ["http://example.com.tr:8080/", "file:///etc/passwd", "ftp://example.com.tr/"])
def test_redirect_to_another_scheme_or_port_is_refused(target):
    snap, opener, _ = run({**SITE, HOME: redirect(target)})
    assert opener.urls == [ROBOTS, HOME] and snap.skipped_reason.startswith("home: off-site")


def test_three_redirects_are_followed_four_are_refused():
    hop = [f"https://example.com.tr/r{i}" for i in range(5)]
    chain = {HOME: redirect(hop[0]), hop[0]: redirect(hop[1]), hop[1]: redirect(hop[2], 302)}
    snap, _, _ = run({**SITE, **chain, hop[2]: resp("ok ik@example.com.tr")})
    assert snap.skipped_reason is None and snap.pages[0][0] == hop[2]
    snap, opener, _ = run({**SITE, **chain, hop[2]: redirect(hop[3], 307), hop[3]: resp("never")})
    assert snap.skipped_reason == "home: too many redirects" and hop[3] not in opener.urls


def moved(url: str, to: str | None, status: int = 301) -> urllib.error.HTTPError:
    """What the real opener raises for a 3xx once _NoRedirect declines to follow it."""
    headers = Message()
    if to is not None:
        headers["Location"] = to
    return urllib.error.HTTPError(url, status, "Moved", headers, None)


def test_http_error_redirect_on_site_is_followed():
    snap, opener, _ = run({**SITE, HOME: moved(HOME, "/tr/"), "https://example.com.tr/tr/": resp("ik@example.com.tr")})
    assert opener.urls[-1] == "https://example.com.tr/tr/"
    assert snap.emails == [("ik@example.com.tr", "https://example.com.tr/tr/")]


@pytest.mark.parametrize("target", ["//evil.test/", "https://x@example.com.tr/", "https://[::1]/",
                                    "http://example.com.tr:443/", "https://example.com.tr:80/"])
def test_http_error_redirect_to_a_hostile_target_is_refused_before_any_request(target):
    snap, opener, _ = run({**SITE, HOME: moved(HOME, target)})
    assert opener.urls == [ROBOTS, HOME]
    assert snap.skipped_reason == "home: off-site or not http(s) on port 80/443"


def test_http_error_redirect_without_location_is_just_a_status():
    snap, opener, _ = run({**SITE, HOME: moved(HOME, None, 302)})
    assert opener.urls == [ROBOTS, HOME] and snap.skipped_reason == "home: HTTP 302"


def test_http_error_redirect_to_a_robots_disallowed_page_is_refused():
    snap, opener, _ = run({**SITE, ROBOTS: robots("User-agent: *\nDisallow: /private\n"),
                           HOME: moved(HOME, "/private/home")})
    assert opener.urls == [ROBOTS, HOME] and snap.skipped_reason == "home: robots: disallowed"


def test_a_redirect_on_a_picked_page_only_loses_that_page():
    snap, _, _ = run({**SITE, "https://example.com.tr/kariyer": redirect("https://jobs.other.test/")})
    assert snap.skipped_reason is None
    assert [u for u, _ in snap.pages] == [HOME, "https://example.com.tr/iletisim"]


# --- DNS / SSRF ---

def test_private_ip_is_refused_before_any_request():
    snap, opener, _ = run(SITE, hosts={"example.com.tr": ["127.0.0.1"]})
    assert opener.requests == [] and snap.skipped_reason == "robots: unreachable"


@pytest.mark.parametrize("ips", [[PUBLIC_IP, "10.1.2.3"], [PUBLIC_IP, "::ffff:192.168.1.1"], [PUBLIC_IP, "169.254.169.254"],
                                 []])
def test_any_non_public_address_refuses_the_host(ips):
    snap, opener, _ = run(SITE, hosts={"example.com.tr": ips})
    assert opener.requests == [] and snap.skipped_reason == "robots: unreachable"


def test_a_dns_failure_skips_the_site():
    snap, opener, _ = run(SITE, hosts={"example.com.tr": socket.gaierror("no such host")})
    assert opener.requests == [] and snap.skipped_reason == "robots: unreachable"


def test_every_hop_is_resolved():
    resolver, opener, clock = FakeResolver(), FakeOpener({**SITE, HOME: redirect("https://www.example.com.tr/"),
                                                         "https://www.example.com.tr/": resp("hi")}), FakeClock()
    fetch_site(HOME, resolver=resolver, opener=opener, sleep=clock.sleep, clock=clock)
    assert [h for h, _ in resolver.calls] == ["example.com.tr", "example.com.tr", "www.example.com.tr"]
    assert {p for _, p in resolver.calls} == {443}


# --- Content ---

def test_non_html_page_is_skipped_and_not_read():
    snap, opener, _ = run({**SITE, "https://example.com.tr/kariyer": resp(b"%PDF", ctype="application/pdf")})
    assert [u for u, _ in snap.pages] == [HOME, "https://example.com.tr/iletisim"]
    assert "https://example.com.tr/kariyer" not in {u for u, _ in opener.reads}  # the PDF body was never read


def test_a_page_without_content_type_is_skipped():
    snap, _, _ = run({**SITE, HOME: resp(HOME_HTML, ctype=None)})
    assert snap.skipped_reason == "home: not html (no content type)"


def test_a_non_2xx_home_page_skips_the_site():
    snap, _, _ = run({**SITE, HOME: resp("gone", status=410)})
    assert snap.skipped_reason == "home: HTTP 410"


def test_a_body_over_the_cap_is_truncated_not_refused():
    big = ("<p>ik@example.com.tr</p>" + "x" * sf.MAX_BYTES).encode()
    snap, _, _ = run({**SITE, HOME: resp(big)})
    assert snap.skipped_reason is None and snap.truncated == [HOME]
    assert snap.emails == [("ik@example.com.tr", HOME)]
    snap, _, _ = run({**SITE, HOME: resp(b"a" * sf.MAX_BYTES)})  # exactly the cap is not truncated
    assert snap.truncated == []


def test_charset_from_the_header_windows_1254():
    body = "<p>İletişim: insankaynaklari@example.com.tr — Şişli, İstanbul</p>".encode("windows-1254")
    snap, _, _ = run({**SITE, HOME: resp(body, ctype="text/html; charset=windows-1254")})
    assert "İletişim" in snap.pages[0][1] and "Şişli, İstanbul" in snap.pages[0][1]
    assert snap.emails == [("insankaynaklari@example.com.tr", HOME)]


def test_no_charset_means_utf8_with_replacement():
    snap, _, _ = run({**SITE, HOME: resp("Ürün \xff".encode("utf-8") + b"\xff", ctype="text/html")})
    assert snap.pages[0][1].startswith("Ürün") and "�" in snap.pages[0][1]


def test_an_unknown_charset_falls_back_to_utf8():
    snap, _, _ = run({**SITE, HOME: resp("Ürün".encode(), ctype="text/html; charset=no-such-charset")})
    assert snap.pages[0][1] == "Ürün"


@pytest.mark.parametrize("error", [urllib.error.URLError("refused"), TimeoutError(), ConnectionResetError()])
def test_an_opener_error_on_one_page_keeps_the_snapshot(error):
    snap, opener, _ = run({**SITE, "https://example.com.tr/kariyer": error})
    assert snap.skipped_reason is None and "https://example.com.tr/iletisim" in opener.urls
    assert [u for u, _ in snap.pages] == [HOME, "https://example.com.tr/iletisim"]


def test_an_opener_error_on_the_home_page_is_a_skip_not_an_exception():
    snap, _, _ = run({**SITE, HOME: TimeoutError()})
    assert snap.skipped_reason == "home: network: TimeoutError" and snap.pages == []


def test_a_programming_error_still_raises():
    with pytest.raises(RuntimeError):
        run({**SITE, HOME: RuntimeError("bug")})


def test_non_ascii_links_go_on_the_wire_percent_encoded():
    routes = {**SITE, HOME: resp('<a href="/hakkımızda">Hakkımızda</a>'),
              "https://example.com.tr/hakk%C4%B1m%C4%B1zda": resp("ik@example.com.tr")}
    snap, opener, _ = run(routes)
    assert opener.urls[-1] == "https://example.com.tr/hakk%C4%B1m%C4%B1zda"
    assert snap.emails == [("ik@example.com.tr", "https://example.com.tr/hakk%C4%B1m%C4%B1zda")]


def test_default_opener_has_only_the_http_handlers(monkeypatch):
    # Built, never opened: we only check its handlers, so no network
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    opener = sf._default_opener()
    ur = urllib.request
    assert {type(h) for h in opener.handlers} == {ur.HTTPHandler, ur.HTTPSHandler, ur.HTTPDefaultErrorHandler,
                                                  ur.HTTPErrorProcessor, sf._NoRedirect}
    banned = (ur.FileHandler, ur.FTPHandler, ur.DataHandler, ur.UnknownHandler, ur.ProxyHandler)
    assert not any(isinstance(h, banned) for h in opener.handlers)
    assert sf._NoRedirect().redirect_request(None, None, 301, "", {}, "https://evil.test/") is None
