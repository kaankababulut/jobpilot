"""Tests for jobpilot.companies' pure half: name_norm, job-board matching and the two domain sources. No network."""
import subprocess
import sys

import pytest

from jobpilot.companies import (ATS_DOMAINS, ERR_INVALID, ERR_JOB_BOARD, domain_from_apply_url, is_job_board,
                                name_norm, parse_owner_domain)


# --- name_norm ---

@pytest.mark.parametrize("raw, expected", [
    ("Acme A.Ş.", "acme"),
    ("Acme AŞ", "acme"),
    ("Acme Anonim Şirketi", "acme"),
    ("Acme Ltd. Şti.", "acme"),
    ("Acme Limited Şirketi", "acme"),
    ("Acme Yazılım San. ve Tic. A.Ş.", "acme yazilim"),
    ("Acme Sanayi ve Ticaret A.Ş.", "acme"),
    ("Acme San. Tic. Ltd. Şti.", "acme"),
    ("Acme Tic. Ltd. Şti.", "acme"),
    ("Acme Inc.", "acme"),
    ("Acme, LLC", "acme"),
    ("Acme GmbH", "acme"),
    ("Acme B.V.", "acme"),
    ("Acme Ltd. Co.", "acme"),
    ("ACME TEKNOLOJİ A.Ş.", "acme teknoloji"),
    ("Işık Bilişim", "isik bilisim"),
    ("İLERİ Yazılım", "ileri yazilim"),
    ("Yapı Kredi", "yapi kredi"),
    ("Acme & Co. (Türkiye) — R&D", "acme co turkiye r d"),
    ("  acme   teknoloji  ", "acme teknoloji"),
])
def test_name_norm_table(raw, expected):
    assert name_norm(raw) == expected


@pytest.mark.parametrize("raw", ["A.Ş.", "Ltd. Şti.", "San. ve Tic. A.Ş.", "Anonim Şirketi", "", "   ", "...", None])
def test_name_norm_legal_form_only_or_empty_is_none(raw):
    assert name_norm(raw) is None


def test_name_norm_strips_only_trailing_forms():
    # "as" or "ltd" in the middle is part of the name
    assert name_norm("As Yazılım Ltd") == "as yazilim"
    assert name_norm("Atlas Teknoloji") == "atlas teknoloji"


@pytest.mark.parametrize("raw", ["Acme Yazılım San. ve Tic. A.Ş.", "İŞ Bilişim", "Acme & Co. (Türkiye)",
                                 "ﬁrma Ltd", "Çağ B V A.Ş.", "x_y-z"])
def test_name_norm_is_idempotent(raw):
    once = name_norm(raw)
    assert name_norm(once) == once


def test_import_stays_light():
    # The webhook imports this module: no DB driver, no web framework, no HTTP client beyond the stdlib
    code = "import sys, jobpilot.companies; print(sorted(m for m in ('psycopg', 'fastapi', 'httpx', 'requests', 'pydantic') if m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


# --- is_job_board ---

@pytest.mark.parametrize("domain", ["lever.co", "jobs.lever.co", "apply.workable.com", "tr.linkedin.com",
                                   "x.myworkdayjobs.com", "boards.greenhouse.io", "KARIYER.NET", "kariyer.net.",
                                   "com.tr", "github.io", "forms.gle"])
def test_is_job_board_true(domain):
    assert is_job_board(domain)


@pytest.mark.parametrize("domain", ["notlever.co", "lever.co.example", "notlever.co.example", "acme.com.tr",
                                    "acme.github.io", "linkedin.com.example", "mylinkedin.com"])
def test_is_job_board_false(domain):
    assert not is_job_board(domain)


def test_ats_domains_are_bare_lowercase_hosts():
    assert all(d == d.lower().strip() and "." in d and "/" not in d and not d.startswith("www.") for d in ATS_DOMAINS)


# --- domain_from_apply_url ---

def test_apply_url_on_company_site_is_accepted():
    assert domain_from_apply_url("Acme Teknoloji A.Ş.", "https://www.acme.example/careers/123") == ("acme.example", None)


def test_apply_url_turkish_name_joined():
    assert domain_from_apply_url("Yapı Kredi", "https://www.yapikredi.com.tr/kariyer") == ("yapikredi.com.tr", None)


def test_apply_url_joined_name_only():
    # no single token is in the label, but the whole name is
    assert domain_from_apply_url("Ka Ve Be", "https://kavebe.example/") == ("kavebe.example", None)


def test_apply_url_idna_label_matches_folded_name():
    expected = "şirketçik".encode("idna").decode("ascii") + ".example"
    assert expected.startswith("xn--")
    assert domain_from_apply_url("Şirketçik A.Ş.", "https://şirketçik.example/") == (expected, None)


@pytest.mark.parametrize("url", ["https://jobs.lever.co/acme/123", "https://apply.workable.com/acme/j/1",
                                 "https://tr.linkedin.com/jobs/view/1", "https://acme.myworkdayjobs.com/x",
                                 "https://www.kariyer.net/is-ilani/acme-1"])
def test_apply_url_on_job_board_is_refused(url):
    domain, hint = domain_from_apply_url("Acme", url)
    assert domain is None and hint.startswith("iş ilanı sitesi")


def test_apply_url_without_name_match_gives_domain_as_hint():
    assert domain_from_apply_url("Acme Teknoloji", "https://careers.example.com/x") == (None, "careers.example.com")


def test_apply_url_generic_token_alone_does_not_match():
    assert domain_from_apply_url("Acme Yazılım", "https://yazilimilanlari.example/") == (None, "yazilimilanlari.example")


def test_apply_url_short_token_does_not_match():
    # "ab" is under 3 chars; only the joined "abcorp" could match, and it isn't there
    assert domain_from_apply_url("AB Corp", "https://abx.example/") == (None, "abx.example")


def test_apply_url_matches_first_label_only():
    assert domain_from_apply_url("Acme", "https://kariyer.acme.example/") == (None, "kariyer.acme.example")


@pytest.mark.parametrize("url, hint", [
    (None, "başvuru linki yok"), ("", "başvuru linki yok"), ("not a url", "geçersiz başvuru linki"),
    ("ftp://acme.example/", "geçersiz başvuru linki"), ("https://10.0.0.1/acme", "geçersiz başvuru linki"),
    ("https://user@acme.example/", "geçersiz başvuru linki")])
def test_apply_url_missing_or_bad(url, hint):
    assert domain_from_apply_url("Acme", url) == (None, hint)


def test_apply_url_with_legal_form_only_name_never_matches():
    assert domain_from_apply_url("A.Ş.", "https://as.example/") == (None, "as.example")


# --- parse_owner_domain ---

@pytest.mark.parametrize("text, expected", [
    ("acme.com.tr", "acme.com.tr"),
    ("www.acme.com.tr", "acme.com.tr"),
    ("  ACME.com.tr  ", "acme.com.tr"),
    ("https://www.acme.com.tr/hakkimizda", "acme.com.tr"),
    ("http://acme.example", "acme.example"),
    ("kariyer.acme.example/", "kariyer.acme.example"),
    ("acme.github.io", "acme.github.io"),
    ("şirket.example", "şirket".encode("idna").decode("ascii") + ".example"),
])
def test_parse_owner_domain_accepts(text, expected):
    assert parse_owner_domain(text) == (expected, None)


@pytest.mark.parametrize("text", [
    "", "   ", None, "acme", "acme .com.tr", "acme.com.tr extra", "192.168.1.1", "https://10.0.0.1/",
    "[::1]", "acme.com.tr:8080", "https://acme.com.tr:443/", "user@acme.com.tr", "https://user:pw@acme.com.tr/",
    "ftp://acme.com.tr", "mailto:ik@acme.com.tr", "javascript:alert(1)", "acme.123", "http://[broken",
])
def test_parse_owner_domain_refuses_invalid(text):
    assert parse_owner_domain(text) == (None, ERR_INVALID)


@pytest.mark.parametrize("text", ["lever.co", "https://jobs.lever.co/acme", "www.kariyer.net", "tr.linkedin.com",
                                  "com.tr", "github.io"])
def test_parse_owner_domain_refuses_job_boards_and_shared_suffixes(text):
    assert parse_owner_domain(text) == (None, ERR_JOB_BOARD)
