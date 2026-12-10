"""Companies for outreach: the dedupe key (name_norm) and the company's own web domain.
Stdlib only and no DB code in this half, because the Telegram webhook imports it to validate /domain.

Why a domain never comes from the LLM: the domain decides where we fetch pages and, through them, which address
gets an email. A model asked "what is Acme's website?" answers with something plausible, and a plausible wrong
domain mails a stranger. So a domain comes only from data that points at the company (its own apply link, checked
below) or from the owner, and every stored domain says which (domain_source).

Why job boards don't count: an apply link on lever.co, kariyer.net or linkedin.com is the board's site, not the
company's. Enriching it would read the board's pages and could pick up the board's info@ address, so any domain
on or under ATS_DOMAINS (or a shared suffix like com.tr) is refused and the owner is asked instead."""
import re
from urllib.parse import urlsplit

from jobpilot.site_fetch import SHARED_SUFFIXES, fold, site_domain

# Trailing legal forms, as folded tokens. Forms overlap ("tic ltd sti" vs "san ve tic" + "ltd sti"), so no single
# order is right for every name; name_norm tries them all and keeps the shortest result (see _strip_forms).
# "teknoloji", "yazilim", "bilisim" stay: "Acme Yazılım" and "Acme Danışmanlık" can be different companies.
LEGAL_FORMS: tuple[tuple[str, ...], ...] = tuple(tuple(f.split()) for f in (
    "a s", "as", "anonim sirketi", "ltd", "ltd sti", "limited sirketi", "sti", "san ve tic", "sanayi ve ticaret",
    "san tic", "tic ltd sti", "inc", "llc", "gmbh", "bv", "b v", "ltd co"))

ATS_DOMAINS = frozenset({
    "linkedin.com", "kariyer.net", "lever.co", "greenhouse.io", "workable.com", "myworkdayjobs.com", "workday.com",
    "smartrecruiters.com", "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "personio.com",
    "breezy.hr", "jobvite.com", "icims.com", "successfactors.com", "successfactors.eu", "taleo.net", "ashbyhq.com",
    "jooble.org", "himalayas.app", "indeed.com", "glassdoor.com", "secretcv.com", "yenibiris.com", "eleman.net",
    "youthall.com", "isinolsun.com", "google.com", "forms.gle", "bit.ly", "notion.site"})

# Too generic to prove a domain is this company's: "Acme Yazılım" must not match yazilimilanlari.example.
# Only the single-token rule skips them; the whole joined name ("acmeyazilim") still counts.
GENERIC_TOKENS = frozenset({
    "teknoloji", "teknolojileri", "yazilim", "bilisim", "bilgi", "sistem", "sistemleri", "cozumleri", "hizmetleri",
    "danismanlik", "holding", "grup", "group", "dijital", "digital", "global", "turkiye", "turkey", "tech",
    "technology", "technologies", "software", "solutions", "systems", "services", "consulting", "labs", "the"})

_NON_WORD = re.compile(r"[\W_]+")

ERR_INVALID = "geçersiz alan adı"
ERR_JOB_BOARD = "iş ilanı sitesi, şirketin kendi sitesi değil"


def name_norm(name: str | None) -> str | None:
    """The dedupe key for a company name: folded, punctuation as spaces, trailing legal forms stripped
    ("Acme Yazılım San. ve Tic. A.Ş." -> "acme yazilim"). None when nothing is left. Idempotent."""
    return " ".join(_strip_forms(tuple(_NON_WORD.sub(" ", fold(name or "")).split()))) or None


def _strip_forms(tokens: tuple[str, ...]) -> tuple[str, ...]:
    # Every way of peeling trailing forms, keeping the shortest: "san ve tic ltd sti" must lose all five tokens,
    # which "ltd sti" then "san ve tic" does but "tic ltd sti" (leaving "san ve") doesn't. A name has a handful of
    # tokens and a form at most four, so the search is tiny. The result ends in no form, hence idempotent.
    best = tokens
    for form in LEGAL_FORMS:
        if len(tokens) >= len(form) and tokens[-len(form):] == form:
            rest = _strip_forms(tokens[:-len(form)])
            if len(rest) < len(best):
                best = rest
    return best


def is_job_board(domain: str) -> bool:
    """True if domain is, or is under, an ATS/job board, or is itself a shared suffix (com.tr, github.io, ...).
    Matching is on label boundaries: jobs.lever.co is a board, lever.co.example and notlever.co are not."""
    d = domain.strip().lower().rstrip(".")
    return d in SHARED_SUFFIXES or any(d == b or d.endswith("." + b) for b in ATS_DOMAINS)


def _first_label(domain: str) -> str:
    # site_domain already dropped "www."; an IDNA label (xn--...) is decoded so "şirket" can match "sirket"
    label = domain.split(".", 1)[0]
    try:
        label = label.encode("ascii").decode("idna")
    except UnicodeError:
        pass
    return fold(label)


def _name_matches(company_name: str, domain: str) -> bool:
    norm = name_norm(company_name)
    if not norm:
        return False
    label = _first_label(domain)
    if norm.replace(" ", "") in label:
        return True
    return any(len(t) >= 3 and t not in GENERIC_TOKENS and t in label for t in norm.split())


def domain_from_apply_url(company_name: str, apply_url: str | None) -> tuple[str | None, str | None]:
    """(domain, None) when the job's apply link is on the company's own site, else (None, hint) for the owner prompt.
    The hint is the parsed domain when it only failed the name match (the owner may well confirm it),
    otherwise a short reason."""
    if not apply_url or not apply_url.strip():
        return None, "başvuru linki yok"
    domain = site_domain(apply_url)
    if domain is None:
        return None, "geçersiz başvuru linki"
    if is_job_board(domain):
        return None, f"iş ilanı sitesi ({domain})"
    if not _name_matches(company_name, domain):
        return None, domain
    return domain, None


def parse_owner_domain(text: str | None) -> tuple[str | None, str | None]:
    """(domain, None) for the owner's /domain argument, or (None, a short Turkish error). Takes a bare host
    ("acme.com.tr", "www.acme.com.tr") or an http(s) URL. No name match: the owner knows the company's site,
    but a job board, a shared suffix, an IP, a port or userinfo is still refused."""
    s = (text or "").strip()
    if not s or any(c.isspace() for c in s):
        return None, ERR_INVALID
    url = s if "://" in s else "https://" + s
    try:
        port = urlsplit(url).port
    except ValueError:
        return None, ERR_INVALID
    if port is not None:  # site_domain allows the scheme's own port; a typed port is still not a domain
        return None, ERR_INVALID
    domain = site_domain(url)  # refuses other schemes, userinfo, IP literals and non-TLD hosts
    if domain is None:
        return None, ERR_INVALID
    if is_job_board(domain):
        return None, ERR_JOB_BOARD
    return domain, None
