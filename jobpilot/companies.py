"""Companies for outreach: the dedupe key (name_norm) and the company's own web domain.
Stdlib only, because the Telegram webhook imports it to validate /domain. The SQL half (select_candidates and
below) takes a psycopg connection as an argument, so importing this module never needs psycopg.

Why a domain never comes from the LLM: the domain decides where we fetch pages and, through them, which address
gets an email. A model asked "what is Acme's website?" answers with something plausible, and a plausible wrong
domain mails a stranger. So a domain comes only from data that points at the company (its own apply link, checked
below) or from the owner, and every stored domain says which (domain_source).

Why job boards don't count: an apply link on lever.co, kariyer.net or linkedin.com is the board's site, not the
company's. Enriching it would read the board's pages and could pick up the board's info@ address, so any domain
on or under ATS_DOMAINS (or a shared suffix like com.tr) is refused and the owner is asked instead."""
import re
from dataclasses import dataclass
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


# --- the SQL half: run on the PC with the owner's connection, never by the bot ---

WINDOW_DAYS = 30  # the same 30-day window job_searcher.py keeps in the database
ACTIVE_DRAFT = ("pending", "approved")  # a draft still waiting on me or on the sender


@dataclass(frozen=True)
class Candidate:
    company_id: int | None  # None: not in companies yet
    name: str
    name_norm: str
    job_id: int             # the best-scoring open job of this company
    title: str
    score: int
    apply_url: str | None


@dataclass(frozen=True)
class UpsertResult:
    company_id: int
    name: str
    domain: str | None
    needs_owner_domain: bool
    hint: str | None        # for the owner prompt: a likely domain or a short reason, None when not needed


def select_candidates(conn, min_score: int, limit: int, exclude: frozenset[str] = frozenset()) -> list[Candidate]:
    """Companies worth an email: an open job scoring >= min_score, last seen within the window, best job each.
    Skips excluded (by name_norm), mailed, opted-out, applied-to and already-drafted (pending/approved) companies.
    At most `limit` NEW companies; companies already in the table are always returned on top, because select
    created them earlier and they still need work (a domain, a profile, a draft). They're bounded anyway:
    only an earlier select can have added them. Ordered by best score, then name_norm, so a re-run is stable."""
    rows = conn.execute(
        "SELECT id, title, company, match_score, apply_url FROM jobs "
        "WHERE match_score >= %s AND open_to_you AND last_seen >= current_date - %s::int "
        "AND btrim(COALESCE(company, '')) <> '' ORDER BY match_score DESC, id",
        (min_score, WINDOW_DAYS)).fetchall()
    # grouping happens here because name_norm is Python; rows come best first, so the first job per key wins
    best: dict[str, tuple] = {}
    for job_id, title, company, score, url in rows:
        key = name_norm(company)
        if key and key not in best:
            best[key] = (job_id, title, company.strip(), score, url)
    skip = set(exclude) | _applied_norms(conn)
    known: dict[str, tuple[int, str]] = {}
    for cid, name, key, opted_out, mailed, drafted in conn.execute(
            "SELECT c.id, c.name, c.name_norm, c.opted_out, "
            "EXISTS (SELECT 1 FROM outreach_sends s WHERE s.company_id = c.id), "
            "EXISTS (SELECT 1 FROM outreach_status o WHERE o.company_id = c.id AND o.status = ANY(%s)) "
            "FROM companies c", (list(ACTIVE_DRAFT),)).fetchall():
        if opted_out or mailed or drafted:
            skip.add(key)
        else:
            known[key] = (cid, name)
    out: list[Candidate] = []
    new = 0
    for key, (job_id, title, company, score, url) in sorted(best.items(), key=lambda kv: (-kv[1][3], kv[0])):
        if key in skip:
            continue
        if key in known:
            cid, name = known[key]
        elif new < limit:
            cid, name, new = None, company, new + 1
        else:
            continue
        out.append(Candidate(cid, name, key, job_id, title, score, url))
    return out


def _applied_norms(conn) -> set[str]:
    # an application's own company text, and the company of the job it's linked to: an application by job_id
    # blocks every job of that company, not only the one I applied to
    norms: set[str] = set()
    for app_company, job_company in conn.execute(
            "SELECT a.company, j.company FROM applications a LEFT JOIN jobs j ON j.id = a.job_id").fetchall():
        norms.update(n for n in (name_norm(app_company), name_norm(job_company)) if n)
    return norms


def upsert_companies(conn, candidates: list[Candidate]) -> list[UpsertResult]:
    """Adds the companies and links their best job, all in one transaction (re-running changes nothing).
    A company without a domain gets one from the job's apply link when domain_from_apply_url accepts it and no
    other company has it already; otherwise the domain stays NULL and the hint goes to the owner prompt."""
    results: list[UpsertResult] = []
    with conn.transaction():
        for c in candidates:
            conn.execute("INSERT INTO companies (name, name_norm) VALUES (%s, %s) ON CONFLICT (name_norm) DO NOTHING",
                         (c.name, c.name_norm))
            cid, name, domain = conn.execute("SELECT id, name, domain FROM companies WHERE name_norm = %s",
                                             (c.name_norm,)).fetchone()
            conn.execute("INSERT INTO company_jobs (company_id, job_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                         (cid, c.job_id))
            hint = None
            if domain is None:
                found, hint = domain_from_apply_url(name, c.apply_url)
                if found is not None:
                    other = _domain_owner(conn, found, cid)
                    if other is None:
                        # WHERE domain IS NULL: never overwrite one set meanwhile; corrections are set_domain_manual
                        conn.execute("UPDATE companies SET domain = %s, domain_source = 'apply_url', updated_at = now() "
                                     "WHERE id = %s AND domain IS NULL", (found, cid))
                        domain = found
                    else:
                        hint = used_by(found, other)
            results.append(UpsertResult(cid, name, domain, domain is None, hint))
    return results


def used_by(domain: str, other: int) -> str:
    return f"{domain} başka şirkette kayıtlı (#{other})"


def _domain_owner(conn, domain: str, company_id: int) -> int | None:
    row = conn.execute("SELECT id FROM companies WHERE domain = %s AND id <> %s", (domain, company_id)).fetchone()
    return row[0] if row else None


def needs_domain(conn) -> list[tuple[int, str, str | None]]:
    """(company_id, name, hint) for companies the owner should give a domain: none yet, not opted out, not mailed.
    The hint is the host of the best-scoring linked job's apply link that isn't a job board, else None."""
    out = []
    for cid, name, urls in conn.execute(
            "SELECT c.id, c.name, array_remove(array_agg(j.apply_url ORDER BY j.match_score DESC NULLS LAST, j.id), NULL) "
            "FROM companies c LEFT JOIN company_jobs cj ON cj.company_id = c.id LEFT JOIN jobs j ON j.id = cj.job_id "
            "WHERE c.domain IS NULL AND NOT c.opted_out "
            "AND NOT EXISTS (SELECT 1 FROM outreach_sends s WHERE s.company_id = c.id) "
            "GROUP BY c.id ORDER BY c.id").fetchall():
        hosts = (site_domain(u) for u in urls)
        out.append((cid, name, next((h for h in hosts if h and not is_job_board(h)), None)))
    return out


def set_domain_manual(conn, company_id: int, domain: str) -> str:
    """The CLI correction path (`outreach domain <id> <domain>`): sets or overwrites a company's domain as
    'manual'. Owner connection only; 008's guard refuses this for the bot. Returns a short result line."""
    parsed, err = parse_owner_domain(domain)
    if parsed is None:
        return err
    with conn.transaction():
        if conn.execute("SELECT 1 FROM companies WHERE id = %s", (company_id,)).fetchone() is None:
            return f"#{company_id} diye bir şirket yok"
        other = _domain_owner(conn, parsed, company_id)
        if other is not None:
            return used_by(parsed, other)
        conn.execute("UPDATE companies SET domain = %s, domain_source = 'manual', updated_at = now() WHERE id = %s",
                     (parsed, company_id))
    return f"#{company_id}: {parsed} kaydedildi"
