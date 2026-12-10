"""Integration tests for jobpilot.companies' SQL half (select, upsert, needs_domain, set_domain_manual) against the
local Postgres (pytest -m db). The pg fixture runs every migration in a throwaway schema.
Fictional companies on .example domains only."""
import pytest
from psycopg import errors

from jobpilot import companies as co
from test_db import one
from test_feedback_schema_db import FEEDBACK_ROLE, as_role
from test_outreach_schema_db import add_draft, add_send, decide

pytestmark = pytest.mark.db


def job(conn, company: str | None, score: int = 80, open_: bool = True, age: int = 0,
        url: str | None = None, title: str = "Junior Python Developer") -> int:
    # source_id from a counter in the table itself, so every call is a new job
    n = one(conn, "SELECT count(*) FROM jobs")[0] + 1
    return one(conn, "INSERT INTO jobs (source, source_id, title, company, open_to_you, match_score, apply_url, "
                     "first_seen, last_seen) VALUES ('linkedin', %s, %s, %s, %s, %s, %s, "
                     "current_date - %s::int, current_date - %s::int) RETURNING id",
               (str(n), title, company, open_, score, url, age, age))[0]


def company(conn, name: str, domain: str | None = None, opted_out: bool = False) -> int:
    return one(conn, "INSERT INTO companies (name, name_norm, domain, domain_source, opted_out) "
                     "VALUES (%s, %s, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE 'owner' END, %s) RETURNING id",
               (name, co.name_norm(name), domain, domain, opted_out))[0]


def names(cands) -> list[str]:
    return [c.name_norm for c in cands]


def select(conn, min_score: int = 70, limit: int = 5, exclude: frozenset[str] = frozenset()):
    return co.select_candidates(conn, min_score, limit, exclude)


def row(conn, cid: int) -> tuple:
    return one(conn, "SELECT domain, domain_source FROM companies WHERE id = %s", (cid,))


# --- select_candidates: which jobs ---

def test_select_filters_score_open_window_and_company(pg):
    job(pg, "Acme", score=80)
    job(pg, "Edge", score=70, age=30)  # both boundaries are inclusive
    job(pg, "Low", score=69)
    job(pg, "Closed", open_=False)
    job(pg, "Stale", age=31)
    for empty in (None, "", "   ", "A.Ş."):  # A.Ş. normalises to nothing
        job(pg, empty)
    got = select(pg)
    assert names(got) == ["acme", "edge"]
    assert got[0] == co.Candidate(None, "Acme", "acme", got[0].job_id, "Junior Python Developer", 80, None)


def test_several_jobs_of_one_company_keep_the_best(pg):
    job(pg, "Acme Yazılım A.Ş.", score=75)
    best = job(pg, "ACME YAZILIM", score=90, title="Data Intern", url="https://acme.example/jobs/1")
    job(pg, "Acme Yazılım Ltd. Şti.", score=80)
    assert select(pg) == [co.Candidate(None, "ACME YAZILIM", "acme yazilim", best, "Data Intern", 90,
                                       "https://acme.example/jobs/1")]


# --- select_candidates: which companies are skipped ---

def test_excluded_company_is_skipped(pg):
    job(pg, "Acme A.Ş.")
    job(pg, "Beta")
    assert names(select(pg, exclude=frozenset({"acme"}))) == ["beta"]


def test_mailed_company_is_skipped(pg):
    job(pg, "Acme")
    cid = company(pg, "Acme", "acme.example")
    add_send(pg, add_draft(pg, cid), cid)
    assert select(pg) == []


def test_opted_out_company_is_skipped(pg):
    job(pg, "Acme")
    company(pg, "Acme", opted_out=True)
    assert select(pg) == []


def test_company_applied_to_by_job_is_skipped(pg):
    # the application names the company differently; the job link alone must block every job of the company
    applied = job(pg, "Acme A.Ş.", score=50)
    job(pg, "Acme", score=90)
    pg.execute("INSERT INTO applications (job_id, company, title, source) VALUES (%s, 'ACME Group Ltd', 'X', 'telegram')",
               (applied,))
    assert select(pg) == []


def test_company_applied_to_by_name_is_skipped(pg):
    job(pg, "Acme Teknoloji A.Ş.")
    job(pg, "Beta")
    pg.execute("INSERT INTO applications (company, title, source) VALUES ('ACME Teknoloji', 'Intern', 'manual')")
    assert names(select(pg)) == ["beta"]


@pytest.mark.parametrize("decision", [None, "approve"])
def test_company_with_a_pending_or_approved_draft_is_skipped(pg, decision):
    job(pg, "Acme")
    draft = add_draft(pg, company(pg, "Acme", "acme.example"))
    if decision:
        decide(pg, draft, decision)
    assert select(pg) == []


def test_a_rejected_draft_does_not_skip_the_company(pg):
    # I rejected that text, not the company; the 2-drafts-per-company cap lives in the drafting step
    job(pg, "Acme")
    cid = company(pg, "Acme", "acme.example")
    decide(pg, add_draft(pg, cid), "reject", None, None)
    assert [c.company_id for c in select(pg)] == [cid]


# --- select_candidates: limit and order ---

def test_limit_counts_new_companies_and_order_is_deterministic(pg):
    for name, score in (("Delta", 70), ("Charlie", 80), ("Bravo", 80), ("Alpha", 90)):
        job(pg, name, score=score)
    assert names(select(pg, limit=3)) == ["alpha", "bravo", "charlie"]  # ties by name
    assert select(pg, limit=3) == select(pg, limit=3)
    assert names(select(pg, limit=0)) == []


def test_existing_companies_come_on_top_of_the_limit(pg):
    for name, score in (("Alpha", 90), ("Bravo", 85), ("Charlie", 75)):
        job(pg, name, score=score)
    cid = company(pg, "Charlie")
    got = select(pg, limit=1)
    assert [(c.name_norm, c.company_id) for c in got] == [("alpha", None), ("charlie", cid)]


# --- upsert_companies ---

def snapshot(conn) -> tuple:
    return (conn.execute("SELECT id, name, name_norm, domain, domain_source, updated_at FROM companies ORDER BY id").fetchall(),
            conn.execute("SELECT company_id, job_id FROM company_jobs ORDER BY 1, 2").fetchall())


def test_upsert_is_idempotent(pg):
    job(pg, "Acme A.Ş.", url="https://www.acme.example/careers/1")
    job(pg, "Beta", url="https://www.linkedin.com/jobs/view/1/")
    first = co.upsert_companies(pg, select(pg))
    before = snapshot(pg)
    assert co.upsert_companies(pg, select(pg)) == first
    assert snapshot(pg) == before
    assert len(before[0]) == 2 and len(before[1]) == 2


def test_upsert_sets_a_domain_from_a_matching_apply_url(pg):
    job(pg, "Acme A.Ş.", url="https://www.acme.example/careers/1")
    [res] = co.upsert_companies(pg, select(pg))
    assert res == co.UpsertResult(res.company_id, "Acme A.Ş.", "acme.example", False, None)
    assert row(pg, res.company_id) == ("acme.example", "apply_url")


def test_upsert_does_not_take_a_domain_from_an_ats(pg):
    job(pg, "Acme", url="https://jobs.lever.co/acme/123")
    [res] = co.upsert_companies(pg, select(pg))
    assert (res.domain, res.needs_owner_domain, res.hint) == (None, True, "iş ilanı sitesi (jobs.lever.co)")
    assert row(pg, res.company_id) == (None, None)


def test_upsert_keeps_an_existing_domain(pg):
    job(pg, "Acme", url="https://acme-careers.example/1")
    cid = company(pg, "Acme", "acme.example")
    [res] = co.upsert_companies(pg, select(pg))
    assert (res.company_id, res.domain, res.needs_owner_domain, res.hint) == (cid, "acme.example", False, None)
    assert row(pg, cid) == ("acme.example", "owner")


def test_upsert_reports_a_domain_used_by_another_company(pg):
    other = company(pg, "Acme Holding", "acme.example")
    pg.execute("UPDATE companies SET opted_out = TRUE WHERE id = %s", (other,))  # keeps it out of the selection
    job(pg, "Acme", url="https://acme.example/jobs/1")
    [res] = co.upsert_companies(pg, select(pg))
    assert (res.domain, res.needs_owner_domain) == (None, True)
    assert res.hint == f"acme.example başka şirkette kayıtlı (#{other})"
    assert row(pg, res.company_id) == (None, None)


def test_upsert_is_all_or_nothing(pg):
    job(pg, "Acme")
    good = select(pg)[0]
    bad = co.Candidate(None, "Ghost", "ghost", 999999, "X", 90, None)  # no such job: the FK fails
    with pytest.raises(errors.ForeignKeyViolation):
        co.upsert_companies(pg, [good, bad])
    assert one(pg, "SELECT count(*) FROM companies")[0] == 0


# --- needs_domain ---

def test_needs_domain_lists_companies_without_one(pg):
    hinted = company(pg, "Acme")
    pg.execute("INSERT INTO company_jobs VALUES (%s, %s), (%s, %s)",
               (hinted, job(pg, "Acme", score=90, url="https://www.linkedin.com/jobs/view/1/"),
                hinted, job(pg, "Acme", score=80, url="https://careers.example.com/x")))
    board_only = company(pg, "Beta")
    pg.execute("INSERT INTO company_jobs VALUES (%s, %s)", (board_only, job(pg, "Beta", url="https://kariyer.net/x")))
    no_jobs = company(pg, "Gamma")
    company(pg, "Delta", "delta.example")
    company(pg, "Echo", opted_out=True)
    mailed = company(pg, "Foxtrot")
    add_send(pg, add_draft(pg, mailed), mailed)
    assert co.needs_domain(pg) == [(hinted, "Acme", "careers.example.com"), (board_only, "Beta", None),
                                   (no_jobs, "Gamma", None)]


# --- set_domain_manual ---

def test_set_domain_manual_overwrites(pg):
    cid = company(pg, "Acme", "acme-old.example")
    assert co.set_domain_manual(pg, cid, "https://www.acme.example/about") == f"#{cid}: acme.example kaydedildi"
    assert row(pg, cid) == ("acme.example", "manual")


def test_set_domain_manual_validates(pg):
    cid = company(pg, "Acme", "acme.example")
    assert co.set_domain_manual(pg, cid, "acme") == co.ERR_INVALID
    assert co.set_domain_manual(pg, cid, "https://jobs.lever.co/acme") == co.ERR_JOB_BOARD
    assert co.set_domain_manual(pg, 999999, "acme2.example") == "#999999 diye bir şirket yok"
    other = company(pg, "Beta", "beta.example")
    assert co.set_domain_manual(pg, cid, "beta.example") == f"beta.example başka şirkette kayıtlı (#{other})"
    assert row(pg, cid) == ("acme.example", "owner")


@pytest.mark.parametrize("domain", ["acme.example", None])
def test_the_bot_role_cannot_make_manual_changes(pg, domain):
    # 008's guard: as jobpilot_feedback only a missing domain may be filled in, and only as 'owner'
    cid = company(pg, "Acme", domain)
    with as_role(pg, FEEDBACK_ROLE), pytest.raises(errors.RaiseException, match="only fill in a missing domain"):
        co.set_domain_manual(pg, cid, "acme-new.example")
    assert row(pg, cid) == ((domain, "owner") if domain else (None, None))
