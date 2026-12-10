"""Tests for jobpilot.site_fetch's pure half: HTML parsing, page picking, email filtering, public IPs. No network."""
import re
import unicodedata
from pathlib import Path

import pytest

from jobpilot import site_fetch as sf
from jobpilot.site_fetch import ALLOWED_LOCAL_PARTS, PageParser, extract_emails, is_public_address, pick_pages, site_domain

HOME = "https://www.example.com.tr/"
MIGRATION_007 = Path(__file__).resolve().parent.parent / "db" / "migrations" / "007_outreach.sql"


def parse(html: str, url: str = HOME) -> PageParser:
    p = PageParser(url)
    p.feed(html)
    p.close()
    return p


# --- PageParser ---

def test_parser_drops_hidden_text_and_keeps_visible_text():
    p = parse("<html><head><style>.x{color:red}</style><script>var secret = 1;</script></head><body>"
              "<noscript>enable js</noscript><svg><text>logo</text><svg>inner</svg></svg>"
              "<template><p>tmpl</p></template><p>Merhaba</p>  <p>dünya\n\n tekrar</p></body></html>")
    assert p.text == "Merhaba dünya tekrar"


def test_parser_collects_resolved_links_with_their_text():
    p = parse('<a href="/hakkimizda">Hakkımızda <b>biz</b></a><a href="iletisim.html">İletişim</a>'
              '<a href="https://example.org/x">Dış</a>', url="https://example.com.tr/tr/")
    assert p.links == [("https://example.com.tr/hakkimizda", "Hakkımızda biz"),
                       ("https://example.com.tr/tr/iletisim.html", "İletişim"),
                       ("https://example.org/x", "Dış")]
    assert "Hakkımızda biz" in p.text  # link text is visible text too


def test_parser_collects_mailtos_without_query_and_url_decoded():
    p = parse('<a href="mailto:IK@Example.com.tr?subject=Ba%C5%9Fvuru">yaz</a>'
              '<a href="MAILTO:info%40example.com.tr">info</a><a href="mailto:hr@example.com.tr,jobs@example.com.tr">x</a>')
    assert p.mailtos == ["IK@Example.com.tr", "info@example.com.tr", "hr@example.com.tr", "jobs@example.com.tr"]
    assert p.links == []  # mailto: is not a page


def test_parser_survives_broken_html():
    p = parse('<div><p>Bir <a href="/kariyer">Kariyer<a href="/about">About</div></span>'
              '</svg><p>son &amp; <b>bitti <a href="http://[broken">x</a> <<<>>> </html')
    assert ("https://www.example.com.tr/kariyer", "Kariyer") in p.links
    assert "https://www.example.com.tr/about" in [href for href, _ in p.links]  # unclosed <a> runs on
    assert "son & bitti" in p.text


def test_parser_unclosed_script_hides_the_rest_without_crashing():
    p = parse("<p>önce</p><script>never closed <p>sonra</p>")
    assert p.text == "önce"


def test_parser_caps_the_text():
    p = parse("<p>" + "kelime " * 20_000 + "</p>")
    assert len(p.text) == sf.MAX_TEXT_CHARS
    assert p.text.startswith("kelime kelime")


# --- site_domain ---

@pytest.mark.parametrize("url, expected", [
    ("https://www.Example.com.tr/hakkimizda", "example.com.tr"),
    ("http://example.org", "example.org"),
    ("https://kariyer.example.com.tr:443/", "kariyer.example.com.tr"),
    ("HTTPS://WWW.EXAMPLE.ORG./", "example.org"),
    ("https://şirket.example/", "xn--irket-idb.example"),  # IDNA (punycode), the form DNS and role_email use
    ("ftp://example.org/", None),
    ("javascript:alert(1)", None),
    ("mailto:ik@example.org", None),
    ("https://user:pw@example.org/", None),
    ("https://example.org@evil.example/", None),
    ("http://127.0.0.1/", None),
    ("http://[::1]/", None),
    ("http://93.184.216.34/", None),
    ("http://127.1/", None),
    ("http://1.2.3.0x4/", None),
    ("https://example.org:8443/", None),
    ("http://example.org:80/", "example.org"),
    ("http://example.org:443/", None),   # each scheme on its own port only
    ("https://example.org:80/", None),
    ("http://example.org:99999/", None),
    ("https://example.xn--p1ai/", "example.xn--p1ai"),
    ("http://localhost/", None),
    ("https://www.com/", None),
    ("http://[broken/", None),
    ("", None),
])
def test_site_domain(url, expected):
    assert site_domain(url) == expected


# --- pick_pages ---

def test_pick_pages_home_first_then_matching_same_host_links():
    links = [("https://example.com.tr/urunler", "Ürünler"),
             ("https://example.com.tr/hakk%C4%B1m%C4%B1zda", "Biz"),
             ("https://www.example.com.tr/x", "İLETİŞİM"),
             ("https://example.com.tr/kurumsal/ik", "İnsan Kaynakları"),
             ("https://example.com.tr/bike", "Bisiklet")]
    assert pick_pages(HOME, links) == [HOME, "https://example.com.tr/hakk%C4%B1m%C4%B1zda",
                                       "https://www.example.com.tr/x", "https://example.com.tr/kurumsal/ik"]


def test_pick_pages_drops_off_domain_and_non_pages():
    links = [("https://example.org/kariyer", "Kariyer"),
             ("https://kariyer.example.com.tr/", "Kariyer"),     # another host, even a subdomain
             ("https://example.com.tr.evil.example/kariyer", "Kariyer"),
             ("javascript:void(0)", "İletişim"),
             ("mailto:ik@example.com.tr", "İletişim"),
             ("ftp://example.com.tr/kariyer", "Kariyer"),
             ("https://example.com.tr:8443/kariyer", "Kariyer"),
             ("https://example.com.tr/#iletisim", "İletişim"),   # the home page again, by fragment
             ("https://example.com.tr/kariyer#acik", "Kariyer"),
             ("https://example.com.tr/kariyer", "Kariyer")]      # same page as the previous one
    assert pick_pages(HOME, links) == [HOME, "https://example.com.tr/kariyer"]


def test_pick_pages_caps_at_limit_in_page_order():
    links = [(f"https://example.com.tr/about/{i}", "x") for i in range(10)]
    pages = pick_pages(HOME, links)
    assert len(pages) == 5
    assert pages == [HOME] + [f"https://example.com.tr/about/{i}" for i in range(4)]
    assert pick_pages(HOME, links, limit=2) == [HOME, "https://example.com.tr/about/0"]


def test_pick_pages_matches_turkish_text_case_insensitively():
    for label in ("iletişim", "İletişim", "İLETİŞİM", "ILETISIM", "Kariyer Fırsatları", "HAKKIMIZDA"):
        assert len(pick_pages(HOME, [("https://example.com.tr/p", label)])) == 2, label


def test_fold_handles_turkish_and_decomposed_text():
    nfd = unicodedata.normalize("NFD", "iletişim")
    assert nfd != "iletişim"
    assert {sf.fold(w) for w in ("İLETİŞİM", "ILETISIM", "iletişim", nfd, "Iletisim")} == {"iletisim"}
    assert pick_pages(HOME, [("https://example.com.tr/p", nfd)]) == [HOME, "https://example.com.tr/p"]


def test_parser_caps_mailtos():
    p = parse("".join(f'<a href="mailto:a{i}@example.com.tr,b{i}@example.com.tr">x</a>' for i in range(600)))
    assert len(p.mailtos) == sf.MAX_LINKS


def test_pick_pages_rejects_an_unusable_home_url():
    assert pick_pages("http://10.0.0.1/", [("http://10.0.0.1/about", "About")]) == []
    assert pick_pages("javascript:x", []) == []


# --- extract_emails ---

SRC = "https://example.com.tr/iletisim"


def test_extract_emails_keeps_a_mailto_role_address_lowercased_with_source():
    assert extract_emails("", ["IK@Example.com.tr"], "example.com.tr", SRC) == [("ik@example.com.tr", SRC)]


def test_extract_emails_rejects_people_free_mail_and_other_domains():
    text = "ahmet@example.com.tr info@gmail.com info@other.example ahmet.ik@example.com.tr hr@example.com.tr.evil.test"
    assert extract_emails(text, [], "example.com.tr", SRC) == []


def test_extract_emails_accepts_a_parent_domain_but_not_the_reverse():
    assert extract_emails("ik@example.com.tr", [], "kariyer.example.com.tr", SRC) == [("ik@example.com.tr", SRC)]
    assert extract_emails("ik@kariyer.example.com.tr", [], "example.com.tr", SRC) == []
    assert extract_emails("ik@xexample.com.tr", [], "kariyer.example.com.tr", SRC) == []  # suffix, not parent


def test_extract_emails_does_not_decode_obfuscation():
    text = "ik [at] example.com.tr, kariyer(at)example.com.tr, info at example dot com dot tr"
    assert extract_emails(text, [], "example.com.tr", SRC) == []


def test_extract_emails_dedupes_in_first_seen_order_from_text_and_mailtos():
    text = "Bize yazın: Kariyer@example.com.tr. Genel: info@example.com.tr; tekrar ik@example.com.tr"
    assert extract_emails(text, ["ik@example.com.tr"], "www.example.com.tr", SRC) == [
        ("ik@example.com.tr", SRC), ("kariyer@example.com.tr", SRC), ("info@example.com.tr", SRC)]


def test_extract_emails_never_returns_what_role_email_would_refuse():
    text = "ik@example.com.tr\nhr@exa_mple.com.tr jobs@example.com.tr"
    assert extract_emails(text, [], "example.com.tr", SRC) == [("ik@example.com.tr", SRC), ("jobs@example.com.tr", SRC)]


@pytest.mark.parametrize("site, text", [
    ("a.example.com.tr", "ik@com.tr"),          # a shared suffix is nobody's company domain
    ("x.github.io", "info@github.io"),
    ("example.com.tr", "ik@tr"),                # no dot: a bare TLD
])
def test_extract_emails_refuses_shared_suffixes_as_parents(site, text):
    assert extract_emails(text, [], site, SRC) == []


@pytest.mark.parametrize("text, mailtos", [
    ("barışik@example.com.tr", []),                 # "ik" is the tail of a non-ASCII word
    ("ik@example.com.trévil.test", []),             # the host runs on past the ASCII part
    ("ik+ahmet@example.com.tr", []),                # a person behind a role prefix
    ('"john.ik"@example.com.tr', []),
    ("ＩＫ@example.com.tr", []),                    # full-width letters aren't folded into "ik"
    ("", ["ahmet@example.com.tr"]),
])
def test_extract_emails_refuses_lookalikes(text, mailtos):
    assert extract_emails(text, mailtos, "example.com.tr", SRC) == []


def test_extract_emails_keeps_only_the_role_address_from_a_mixed_mailto():
    p = parse('<a href="mailto:ahmet@example.com.tr,ik@example.com.tr">yaz</a>')
    assert extract_emails(p.text, p.mailtos, "example.com.tr", SRC) == [("ik@example.com.tr", SRC)]


def test_extract_emails_accepts_a_sentence_ending_dot():
    assert extract_emails("Yazın: ik@example.com.tr.", [], "example.com.tr", SRC) == [("ik@example.com.tr", SRC)]


def test_extract_emails_reads_entities_and_percent_encoding_as_published():
    p = parse('<p>ik&#64;example.com.tr</p><a href="mailto:kariyer%40example.com.tr">yaz</a>'
              '<a href="mailto:info&#64;example.com.tr">x</a>')
    assert extract_emails(p.text, p.mailtos, "example.com.tr", SRC) == [
        ("kariyer@example.com.tr", SRC), ("info@example.com.tr", SRC), ("ik@example.com.tr", SRC)]


# --- is_public_address ---

@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                                "100.64.0.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "240.0.0.1",
                                "::1", "::", "fc00::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1",
                                "::ffff:10.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::1",
                                "2001:0:4136:e378:8000:63bf:3fff:fdd2", "::7f00:1", "fe80::1%1", "2001:db8::1",
                                "not-an-ip", ""])
def test_is_public_address_rejects(ip):
    assert not is_public_address(ip)


@pytest.mark.parametrize("ip", ["93.184.216.34", "2606:4700::1111", "::ffff:93.184.216.34"])
def test_is_public_address_accepts(ip):
    assert is_public_address(ip)


# --- sync with migration 007 ---

def test_allowlist_matches_migration_007_role_email():
    sql = MIGRATION_007.read_text(encoding="utf-8")
    match = re.search(r"CREATE DOMAIN role_email AS TEXT CHECK \(\s*VALUE ~ '([^']+)'", sql)
    assert match, "role_email domain not found in 007_outreach.sql"
    assert match.group(1) == sf.ROLE_EMAIL_PATTERN
    local_parts = re.match(r"\^\(([^)]+)\)@", match.group(1)).group(1).split("|")
    assert set(local_parts) == set(ALLOWED_LOCAL_PARTS)
    assert len(local_parts) == len(ALLOWED_LOCAL_PARTS)
