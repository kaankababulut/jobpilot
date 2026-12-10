"""Integration tests for feedback.decide_draft and feedback.set_domain (pytest -m db).
Every call runs as jobpilot_feedback (as_role), so passing tests also prove 007/008's grants are enough for
the webhook. Seeding and checks run as the fixture's owner. Fictional companies on example.com only."""
import pytest

from jobpilot import feedback as fb
from test_db import one
from test_feedback_schema_db import FEEDBACK_ROLE, as_role
from test_outreach_schema_db import add_company, add_draft, add_reply, add_send, count, decide, status

pytestmark = pytest.mark.db


def decide_as_bot(conn, draft: int, decision: str) -> str:
    with as_role(conn, FEEDBACK_ROLE):
        return fb.decide_draft(conn, draft, decision)


def set_as_bot(conn, company: int, text: str) -> str:
    with as_role(conn, FEEDBACK_ROLE):
        return fb.set_domain(conn, company, text)


def decision(conn, draft: int) -> tuple:
    return one(conn, "SELECT decision, final_subject, final_body, edited, via FROM outreach_decisions "
                     "WHERE draft_id = %s", (draft,))


def domain(conn, company: int) -> tuple:
    return one(conn, "SELECT domain, domain_source FROM companies WHERE id = %s", (company,))


# --- decide_draft ---

def test_approve_copies_the_draft_text(pg):
    draft = add_draft(pg, add_company(pg))
    assert decide_as_bot(pg, draft, "approve") == "approved"
    assert decision(pg, draft) == ("approve", "Staj başvurusu", "Merhaba", False, "telegram")
    assert status(pg, draft) == "approved"


def test_reject_stores_no_text(pg):
    draft = add_draft(pg, add_company(pg))
    assert decide_as_bot(pg, draft, "reject") == "rejected"
    assert decision(pg, draft) == ("reject", None, None, False, "telegram")
    assert status(pg, draft) == "rejected"


@pytest.mark.parametrize("first, second", [("approve", "approve"), ("approve", "reject"), ("reject", "approve")])
def test_a_second_tap_changes_nothing(pg, first, second):
    draft = add_draft(pg, add_company(pg))
    decide_as_bot(pg, draft, first)
    assert decide_as_bot(pg, draft, second) == "already_decided"
    assert decision(pg, draft)[0] == first  # a reject can't be flipped into an approve, nor the other way
    assert count(pg, "outreach_decisions") == 1


def test_blocked_draft_is_not_pending(pg):
    draft = add_draft(pg, add_company(pg), honesty_ok=False)
    assert decide_as_bot(pg, draft, "approve") == "not_pending"
    assert count(pg, "outreach_decisions") == 0


def test_opted_out_company_is_not_pending(pg):
    draft = add_draft(pg, add_company(pg, opted_out=True))
    assert decide_as_bot(pg, draft, "approve") == "not_pending"
    assert count(pg, "outreach_decisions") == 0


def test_sent_draft_is_not_pending(pg):
    company = add_company(pg)
    draft = add_draft(pg, company)
    add_send(pg, draft, company)  # approved via the CLI, then sent
    assert decide_as_bot(pg, draft, "reject") == "not_pending"
    assert decision(pg, draft)[0] == "approve"


def test_replied_draft_is_not_pending(pg):
    company = add_company(pg)
    draft = add_draft(pg, company)
    add_reply(pg, add_send(pg, draft, company), "bounced", "<b1@acme.example.com>", "2026-12-01 10:00+00")
    assert decide_as_bot(pg, draft, "approve") == "not_pending"


def test_already_contacted_company_is_not_pending(pg):
    company = add_company(pg)
    first, second = add_draft(pg, company), add_draft(pg, company)
    add_send(pg, first, company)  # the company was mailed through the other draft
    assert status(pg, second) == "already_contacted"
    assert decide_as_bot(pg, second, "approve") == "not_pending"
    assert one(pg, "SELECT count(*) FROM outreach_decisions WHERE draft_id = %s", (second,))[0] == 0


def test_unknown_draft(pg):
    assert decide_as_bot(pg, 999999, "approve") == "unknown"
    assert count(pg, "outreach_decisions") == 0


def test_unknown_decision_is_refused_before_sql(pg):
    draft = add_draft(pg, add_company(pg))
    with pytest.raises(ValueError):
        fb.decide_draft(pg, draft, "maybe")
    assert count(pg, "outreach_decisions") == 0


def test_a_cli_decision_is_already_decided_for_the_bot(pg):
    draft = add_draft(pg, add_company(pg))
    decide(pg, draft, "approve", "Edited subject", "Edited body")
    assert decide_as_bot(pg, draft, "reject") == "already_decided"


# --- set_domain ---

def test_set_domain_fills_a_missing_domain(pg):
    company = add_company(pg, domain=None)
    assert set_as_bot(pg, company, "https://www.Acme.example.com/kariyer") == "set"
    assert domain(pg, company) == ("acme.example.com", "owner")


def test_set_domain_never_overwrites(pg):
    company = add_company(pg)  # has acme.example.com
    assert set_as_bot(pg, company, "other.example.com") == "already_set"
    assert domain(pg, company) == ("acme.example.com", "owner")


def test_set_domain_unknown_company(pg):
    assert set_as_bot(pg, 999999, "acme.example.com") == "unknown_company"


@pytest.mark.parametrize("text, result", [("not a domain", "invalid"), ("acme.example.com:8080", "invalid"),
                                          ("", "invalid"), ("jobs.lever.co", "job_board"),
                                          ("https://www.linkedin.com/company/acme", "job_board")])
def test_set_domain_refuses_bad_input(pg, text, result):
    company = add_company(pg, domain=None)
    assert set_as_bot(pg, company, text) == result
    assert domain(pg, company) == (None, None)


def test_set_domain_used_by_another_company(pg):
    other = add_company(pg, "Beta", "beta.example.com")
    company = add_company(pg, domain=None)
    assert set_as_bot(pg, company, "beta.example.com") == f"used_by:{other}"
    assert domain(pg, company) == (None, None)


def test_set_domain_keeps_the_callers_transaction_usable(pg):
    # the webhook runs in one transaction; a refused UPDATE must not leave it aborted
    other = add_company(pg, "Beta", "beta.example.com")
    company = add_company(pg, domain=None)
    with as_role(pg, FEEDBACK_ROLE), pg.transaction():
        assert fb.set_domain(pg, company, "beta.example.com") == f"used_by:{other}"
        assert fb.set_domain(pg, company, "acme.example.com") == "set"
    assert domain(pg, company) == ("acme.example.com", "owner")


class DropsTheNullCheck:
    """Passes everything to the real connection, but strips "AND domain IS NULL" from set_domain's UPDATE,
    so the UPDATE reaches a company that has a domain and 008's guard trigger is what refuses it."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, *args):
        return self.conn.execute(sql.replace(" AND domain IS NULL", ""), *args)

    def transaction(self):
        return self.conn.transaction()


def test_a_guard_refusal_reads_as_already_set(pg):
    company = add_company(pg)
    assert set_as_bot(DropsTheNullCheck(pg), company, "other.example.com") == "already_set"
    assert domain(pg, company) == ("acme.example.com", "owner")
