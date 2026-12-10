"""Integration tests for migration 008 (telegram_sent_at, frozen drafts, length CHECKs, 'bounced' replies,
the bot's column grant on companies). Needs the local Postgres (pytest -m db). The pg fixture has already
applied every migration to its throwaway schema. Fictional companies on example.com / .test domains only."""
import shutil

import pytest
from psycopg import errors

from jobpilot import migrate
from test_db import one
from test_feedback_schema_db import FEEDBACK_ROLE, as_role
from test_migrate_db import empty, recorded, table_exists  # noqa: F401  (empty is a fixture)
from test_llm_schema_db import add_call
from test_outreach_schema_db import OBJECTS, add_company, add_draft, add_profile, add_reply, add_send, decide, status

pytestmark = pytest.mark.db


def column_exists(conn, table: str, column: str) -> bool:
    return one(conn, "SELECT count(*) FROM information_schema.columns "
                     "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s",
               (table, column))[0] == 1


def test_008_applies_on_top_of_001_to_007(empty, tmp_path):
    # a database that already ran 001-007 (like local and Azure) gets exactly 008 on the next apply
    for m in migrate.discover(migrate.DEFAULT_DIR):
        if m.version <= "007":
            shutil.copy(m.path, tmp_path)
    assert [m.version for m in migrate.apply(empty, str(tmp_path))][-1] == "007"
    assert not column_exists(empty, "outreach_drafts", "telegram_sent_at")
    assert [m.version for m in migrate.apply(empty, migrate.DEFAULT_DIR)] == ["008"]
    assert ("008", "outreach_phase3") in recorded(empty)
    assert column_exists(empty, "outreach_drafts", "telegram_sent_at") and table_exists(empty, "outreach_status")


# --- telegram_sent_at and the frozen draft ---

def test_telegram_sent_at_starts_empty_and_can_be_set(pg):
    draft = add_draft(pg, add_company(pg))
    assert one(pg, "SELECT telegram_sent_at FROM outreach_drafts WHERE id = %s", (draft,))[0] is None
    pg.execute("UPDATE outreach_drafts SET telegram_sent_at = now() WHERE id = %s", (draft,))
    assert one(pg, "SELECT telegram_sent_at IS NOT NULL FROM outreach_drafts WHERE id = %s", (draft,))[0]


@pytest.mark.parametrize("assignment", [
    "subject = 'Başka konu'",
    "body = 'Başka metin'",
    "to_email = 'kariyer@acme.example.com'",
    "company_id = {other}",
    "honesty_ok = NOT honesty_ok",
    "honesty_issues = '[{{\"rule\": \"numbers\", \"text\": \"5\"}}]'",
    "projects = '{{JobPilot}}'",
    "language = 'en'",
    "model = 'other-model'",
    "llm_call_id = {call}",
    "created_at = created_at - interval '1 day'",
])
def test_draft_fields_are_frozen_by_default(pg, assignment):
    company, other = add_company(pg), add_company(pg, "Beta", "beta.example.com")
    draft = add_draft(pg, company)
    sql = assignment.format(other=other, call=add_call(pg))
    with pytest.raises(errors.RaiseException, match="frozen"):
        pg.execute(f"UPDATE outreach_drafts SET {sql} WHERE id = %s", (draft,))
    assert one(pg, "SELECT company_id, to_email, subject, body, honesty_ok, language, model FROM outreach_drafts") == \
        (company, "info@acme.example.com", "Staj başvurusu", "Merhaba", True, "tr", None)


def test_only_telegram_sent_at_and_profile_id_stay_writable(pg):
    company = add_company(pg)
    draft, profile = add_draft(pg, company), add_profile(pg, company)
    pg.execute("UPDATE outreach_drafts SET telegram_sent_at = now(), profile_id = %s WHERE id = %s", (profile, draft))


def test_setting_a_frozen_field_to_its_own_value_is_allowed(pg):
    # the trigger compares values, so a no-op write (an ORM saving every column) isn't refused
    draft = add_draft(pg, add_company(pg))
    pg.execute("UPDATE outreach_drafts SET subject = subject, body = body, telegram_sent_at = now() WHERE id = %s",
               (draft,))


def test_semantically_equal_jsonb_is_not_a_change(pg):
    company = add_company(pg)
    draft = one(pg, "INSERT INTO outreach_drafts (company_id, to_email, subject, body, honesty_issues) "
                    "VALUES (%s, 'info@acme.example.com', 'S', 'B', '[{\"rule\": \"numbers\", \"text\": \"5\"}]') "
                    "RETURNING id", (company,))[0]
    pg.execute("UPDATE outreach_drafts SET honesty_issues = '[{\"text\":\"5\",   \"rule\":\"numbers\"}]' WHERE id = %s",
               (draft,))  # reordered keys and spacing: the same jsonb value


# --- length CHECKs ---

@pytest.mark.parametrize("subject_len,body_len,ok", [(120, 2000, True), (121, 10, False), (10, 2001, False)])
def test_draft_length_limits(pg, subject_len, body_len, ok):
    company = add_company(pg)
    sql = "INSERT INTO outreach_drafts (company_id, to_email, subject, body) VALUES (%s, 'info@acme.example.com', %s, %s)"
    args = (company, "a" * subject_len, "b" * body_len)
    if ok:
        pg.execute(sql, args)
    else:
        with pytest.raises(errors.CheckViolation):
            pg.execute(sql, args)


@pytest.mark.parametrize("subject_len,body_len,ok", [(120, 2000, True), (121, 10, False), (10, 2001, False)])
def test_decision_length_limits(pg, subject_len, body_len, ok):
    draft = add_draft(pg, add_company(pg))
    if ok:
        decide(pg, draft, "approve", "a" * subject_len, "b" * body_len)
    else:
        with pytest.raises(errors.CheckViolation):
            decide(pg, draft, "approve", "a" * subject_len, "b" * body_len)


def test_reject_without_text_still_passes_the_length_check(pg):
    decide(pg, add_draft(pg, add_company(pg)), "reject", None, None)  # COALESCE: NULL texts count as 0 chars


# --- bounced replies ---

def test_bounced_reply_is_accepted_and_shown(pg):
    company = add_company(pg)
    draft = add_draft(pg, company)
    send = add_send(pg, draft, company)
    add_reply(pg, send, "bounced", "<b1@acme.test>", "2026-12-01 10:00+00")
    assert status(pg, draft) == "bounced"


def test_reply_kind_check_still_refuses_unknown_kinds(pg):
    company = add_company(pg)
    send = add_send(pg, add_draft(pg, company), company)
    with pytest.raises(errors.CheckViolation):
        add_reply(pg, send, "offer", "<r1@acme.test>", "2026-12-01 10:00+00")


# --- grants ---

def test_feedback_role_sets_a_missing_domain(pg):
    company = add_company(pg, domain=None)
    with as_role(pg, FEEDBACK_ROLE):
        cur = pg.execute("UPDATE companies SET domain = 'acme.example.com', domain_source = 'owner', updated_at = now() "
                         "WHERE id = %s AND domain IS NULL", (company,))
        assert cur.rowcount == 1
    assert one(pg, "SELECT domain, domain_source FROM companies") == ("acme.example.com", "owner")


@pytest.mark.parametrize("assignment", [
    "domain = 'other.example.com', domain_source = 'owner'",  # overwriting an existing domain
    "domain = NULL, domain_source = NULL",                     # wiping it
    "updated_at = now()",                                      # touching a company without filling a domain
])
def test_bot_cannot_change_an_existing_domain(pg, assignment):
    add_company(pg)  # has acme.example.com
    with as_role(pg, FEEDBACK_ROLE), pytest.raises(errors.RaiseException, match="missing domain"):
        pg.execute(f"UPDATE companies SET {assignment}")
    assert one(pg, "SELECT domain FROM companies")[0] == "acme.example.com"


@pytest.mark.parametrize("source", ["manual", "apply_url"])
def test_bot_fills_a_domain_only_as_owner(pg, source):
    add_company(pg, domain=None)
    with as_role(pg, FEEDBACK_ROLE), pytest.raises(errors.RaiseException, match="missing domain"):
        pg.execute("UPDATE companies SET domain = 'acme.example.com', domain_source = %s", (source,))
    assert one(pg, "SELECT domain FROM companies")[0] is None


def test_admin_connection_can_still_correct_a_domain(pg):
    # the guard is about the bot's role only; the PC's CLI corrections run as the owner
    company = add_company(pg)
    pg.execute("UPDATE companies SET domain = 'acme2.example.com', domain_source = 'manual' WHERE id = %s", (company,))
    pg.execute("UPDATE companies SET domain = NULL, domain_source = NULL WHERE id = %s", (company,))
    assert one(pg, "SELECT domain FROM companies")[0] is None


@pytest.mark.parametrize("assignment", ["name = 'Other'", "name_norm = 'other'", "opted_out = true",
                                        "created_at = now()"])
def test_feedback_role_cannot_change_other_company_columns(pg, assignment):
    add_company(pg)
    with as_role(pg, FEEDBACK_ROLE), pytest.raises(errors.InsufficientPrivilege):
        pg.execute(f"UPDATE companies SET {assignment}")


def test_feedback_role_still_cannot_update_drafts(pg):
    add_draft(pg, add_company(pg))
    with as_role(pg, FEEDBACK_ROLE), pytest.raises(errors.InsufficientPrivilege):
        pg.execute("UPDATE outreach_drafts SET telegram_sent_at = now()")
    assert not one(pg, "SELECT has_any_column_privilege(%s, quote_ident(current_schema()) || '.outreach_drafts', 'UPDATE')",
                   (FEEDBACK_ROLE,))[0]


def test_feedback_role_column_privileges_on_companies(pg):
    held = {c for (c,) in pg.execute(
        "SELECT column_name FROM information_schema.column_privileges WHERE table_schema = current_schema() "
        "AND table_name = 'companies' AND grantee = %s AND privilege_type = 'UPDATE'", (FEEDBACK_ROLE,))}
    assert held == {"domain", "domain_source", "updated_at"}


@pytest.mark.parametrize("name", OBJECTS)
def test_api_role_is_still_select_only(pg, name):
    target = f"quote_ident(current_schema()) || '.' || '{name}'"
    for p in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert not one(pg, f"SELECT has_table_privilege('jobpilot_api', {target}, %s)", (p,))[0], p
    for p in ("INSERT", "UPDATE"):  # column grants too, so a 008-style column grant can't sneak in
        assert not one(pg, f"SELECT has_any_column_privilege('jobpilot_api', {target}, %s)", (p,))[0], p
    with as_role(pg, "jobpilot_api"):
        pg.execute(f"SELECT * FROM {name}").fetchall()
