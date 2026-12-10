"""Tests for jobpilot.telegram: parsing Updates into actions and building replies. Pure: no network, no DB."""
import datetime as dt

import pytest

from jobpilot import telegram as tg
from jobpilot.feedback import STATUSES
from jobpilot.telegram import (AddApp, Applied, DraftCard, Help, Incoming, Label, ListApps, OutreachDecide,
                               SetDomain, SetStatus)

OWNER = 123456789


def tap(data, sender=OWNER, callback_id="cb1") -> dict:
    return {"update_id": 1, "callback_query": {"id": callback_id, "from": {"id": sender}, "data": data}}


def msg(text, sender=OWNER, chat=OWNER, kind="message") -> dict:
    return {"update_id": 1, kind: {"message_id": 5, "from": {"id": sender}, "chat": {"id": chat}, "text": text}}


def parse(update):
    return tg.parse_update(update, OWNER)


# --- button taps ---

@pytest.mark.parametrize("data, action", [
    ("u:42", Label(42, "up")), ("d:42", Label(42, "down")), ("a:42", Applied(42)),
    (f"a:{2**63 - 1}", Applied(2**63 - 1)),  # the largest BIGINT is still valid
])
def test_callback_actions(data, action):
    assert parse(tap(data)) == Incoming(action, OWNER, "cb1")


@pytest.mark.parametrize("data, action", [
    ("oa:7", OutreachDecide(7, "approve")), ("or:7", OutreachDecide(7, "reject")),
    (f"oa:{2**63 - 1}", OutreachDecide(2**63 - 1, "approve")),
])
def test_outreach_callback_actions(data, action):
    assert parse(tap(data)) == Incoming(action, OWNER, "cb1")


@pytest.mark.parametrize("data", [
    "oa:", "or:", "oa:01", "oa:0", "ox:1", "oa:1:2", "o:1", "oar:1", "OA:1", "oa:-1", "oa: 1",
    f"oa:{2**63}", "oa:" + "1" * 62,  # 65 bytes
])
def test_outreach_callback_rejects_malformed_data(data):
    assert parse(tap(data)) is None


def test_outreach_callback_from_someone_else_is_ignored():
    assert parse(tap("oa:7", sender=OWNER + 1)) is None


@pytest.mark.parametrize("data", [
    "u:0", "u:-1", "u:007", "u:", "u:abc", "u:4.2", "u: 42", "u:42 ", "x:42", "U:42", "u42", "u:42:1",
    f"u:{2**63}",  # one past BIGINT
    "u:٤٢",  # Arabic-Indic digits: int() accepts them, the regex mustn't
    "u:" + "1" * 70,  # over the 64-byte limit
    "", None, 42,
])
def test_callback_rejects_malformed_data(data):
    assert parse(tap(data)) is None


def test_callback_64_byte_limit_counts_bytes_not_characters():
    assert len("u:" + "1" * 62) == 64
    assert parse(tap("u:" + "1" * 62)) is None  # 64 bytes is allowed by Telegram but over BIGINT anyway
    assert parse(tap("é" * 33)) is None  # 33 characters, 66 bytes


def test_callback_from_someone_else_is_ignored():
    assert parse(tap("u:42", sender=OWNER + 1)) is None


@pytest.mark.parametrize("cq", [
    {"id": "cb1", "data": "u:42"},  # no from
    {"id": "cb1", "from": {}, "data": "u:42"},
    {"id": "cb1", "from": {"id": str(OWNER)}, "data": "u:42"},  # id as text
    {"from": {"id": OWNER}, "data": "u:42"},  # no callback id to answer
])
def test_callback_missing_fields(cq):
    assert parse({"update_id": 1, "callback_query": cq}) is None


def test_owner_check_rejects_bool():
    assert tg.parse_update(tap("u:42", sender=True), owner_id=1) is None  # True == 1 in Python


# --- text commands ---

@pytest.mark.parametrize("text, action", [
    ("/start", Help()), ("/help", Help()), ("/apps", ListApps()), ("/APPS", ListApps()),
    ("/apps@example_bot", ListApps()), ("  /apps  ", ListApps()),
    ("/s 3 interview", SetStatus(3, "interview", None)),
    ("/s 3 Interview  Tuesday 10:00 ", SetStatus(3, "interview", "Tuesday 10:00")),
    ("/s@example_bot 3 offer", SetStatus(3, "offer", None)),
    ("/s 3\nrejected", SetStatus(3, "rejected", None)),
    ("/add Acme | Data Intern", AddApp("Acme", "Data Intern", None)),
    ("/add  Acme |Data Intern| https://acme.example/jobs/1 ", AddApp("Acme", "Data Intern", "https://acme.example/jobs/1")),
    ("/add Acme | Data Intern |  ", AddApp("Acme", "Data Intern", None)),
    ("/domain 12 acme.example", SetDomain(12, "acme.example")),
    ("/domain@example_bot 12 https://www.acme.example/careers", SetDomain(12, "https://www.acme.example/careers")),
    ("/DOMAIN  12\n Acme.Example ", SetDomain(12, "Acme.Example")),  # raw: validation is the webhook's job
    (f"/domain {2**63 - 1} acme.example", SetDomain(2**63 - 1, "acme.example")),
])
def test_commands(text, action):
    assert parse(msg(text)) == Incoming(action, OWNER)


def test_every_status_is_accepted():
    for status in STATUSES:
        assert parse(msg(f"/s 1 {status}")).action.status == status


@pytest.mark.parametrize("text", [
    "/s", "/s 3", "/s 3 ghosted", "/s x interview", "/s 0 interview", f"/s {2**63} interview",
    "/add", "/add Acme", "/add | Data Intern", "/add Acme |  ", "/add a | b | c | d",
    "/delete 3", "/", "hello", "apps", "", "   ",
    "/domain", "/domain 12", "/domain acme.example", "/domain 12 acme.example extra", "/domain x acme.example",
    "/domain 0 acme.example", "/domain 012 acme.example", f"/domain {2**63} acme.example",
])
def test_bad_commands_and_plain_text_are_ignored(text):
    assert parse(msg(text)) is None


def test_message_from_someone_else_is_ignored():
    assert parse(msg("/apps", sender=OWNER + 1, chat=OWNER + 1)) is None


def test_owner_in_a_group_is_ignored():
    assert parse(msg("/apps", chat=-1001234)) is None  # private chat only
    assert parse(msg("/domain 12 acme.example", chat=-1001234)) is None


def test_domain_from_someone_else_is_ignored():
    assert parse(msg("/domain 12 acme.example", sender=OWNER + 1, chat=OWNER + 1)) is None


def test_edited_message_is_ignored():
    assert parse(msg("/apps", kind="edited_message")) is None


@pytest.mark.parametrize("update", [
    {"update_id": 1, "message": {"chat": {"id": OWNER}, "text": "/apps"}},  # no from (e.g. a channel post)
    {"update_id": 1, "message": {"from": {"id": OWNER}, "text": "/apps"}},  # no chat
    {"update_id": 1, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER}}},  # a photo: no text
    {"update_id": 1, "my_chat_member": {}}, {"update_id": 1}, {}, [], None,
    # wrong types where Telegram sends objects: ignored, never an AttributeError (a 500 in the webhook)
    {"update_id": 1, "message": {"from": "x", "chat": {"id": OWNER}, "text": "/apps"}},
    {"update_id": 1, "message": {"from": {"id": OWNER}, "chat": [OWNER], "text": "/apps"}},
    {"update_id": 1, "message": "/apps"},
    {"update_id": 1, "callback_query": "u:42"},
    {"update_id": 1, "callback_query": None, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER}, "text": "/apps"}},
    {"update_id": 1, "callback_query": {"id": "cb1", "from": 7, "data": "u:42"}},
])
def test_other_updates_are_ignored(update):
    assert parse(update) is None


# --- replies ---

def test_reply_shapes():
    assert tg.answer_callback("cb1", tg.SAVED_UP) == {
        "method": "answerCallbackQuery", "callback_query_id": "cb1", "text": "Saved 👍"}
    assert tg.send_text(OWNER, "hi") == {"method": "sendMessage", "chat_id": OWNER, "text": "hi"}


def test_format_apps():
    rows = [{"id": 7, "company": "Acme", "title": "Data Intern", "status": "interview", "applied_on": dt.date(2026, 10, 1)},
            {"id": 3, "company": "Globex", "title": "QA Intern", "status": "applied", "applied_on": dt.date(2026, 9, 20)}]
    assert tg.format_apps(rows) == ("#7 interview · Data Intern @ Acme (2026-10-01)\n"
                                    "#3 applied · QA Intern @ Globex (2026-09-20)")
    assert tg.format_apps([]) == "No open applications."


def test_help_lists_commands_and_statuses():
    for word in ("/apps", "/s", "/add", "/domain", "/help", *STATUSES):
        assert word in tg.HELP


def test_outreach_reply_strings_are_short():
    for text in (tg.DOMAIN_SET, tg.DOMAIN_UNKNOWN_COMPANY, tg.DOMAIN_ALREADY_SET, tg.APPROVED, tg.REJECTED,
                 tg.ALREADY_DECIDED, tg.NOT_PENDING):
        assert 0 < len(text) <= 200  # answerCallbackQuery shows at most 200 characters


# --- outreach cards ---

BODY = ("Merhaba Acme İnsan Kaynakları Ekibi,\n\nAcme'nin veri ekibi ilgimi çekti.\n"
        "İngilizce seviyem B2 (example evidence).\nCV'mi ekte bulabilirsiniz.")


def card(**changes) -> DraftCard:
    fields = dict(draft_id=7, company="Acme", to_email="kariyer@acme.example",
                  email_source_url="https://acme.example/kariyer", job_title="Data Intern", job_score=82,
                  projects=["jobpilot", "weather-app"], honesty_ok=True, honesty_issues=[],
                  subject="Veri stajı başvurusu", body=BODY)
    return DraftCard(**{**fields, **changes})


def test_card_passed_has_full_body_and_buttons():
    text, markup = tg.format_draft_card(card())
    assert text == ("✉️ Draft #7 · Acme\n"
                    "To: kariyer@acme.example (found on https://acme.example/kariyer)\n"
                    "Job: Data Intern (score 82) · Projects: jobpilot, weather-app\n"
                    "Honesty: passed\n"
                    "Subject: Veri stajı başvurusu\n"
                    f"{'─' * 20}\n{BODY}\n{'─' * 20}\n"
                    "Edit on the PC: python -m jobpilot.outreach edit 7")
    assert markup == {"inline_keyboard": [[{"text": "✅ Approve #7", "callback_data": "oa:7"},
                                           {"text": "❌ Reject #7", "callback_data": "or:7"}]]}


def test_card_buttons_parse_back_to_the_same_draft():
    _text, markup = tg.format_draft_card(card(draft_id=2**63 - 1))
    approve, reject = markup["inline_keyboard"][0]
    assert parse(tap(approve["callback_data"])).action == OutreachDecide(2**63 - 1, "approve")
    assert parse(tap(reject["callback_data"])).action == OutreachDecide(2**63 - 1, "reject")


def test_card_blocked_has_no_buttons_and_lists_issues():
    issues = [{"rule": f"rule{i}", "text": f"problem {i}"} for i in range(7)]
    text, markup = tg.format_draft_card(card(honesty_ok=False, honesty_issues=issues))
    assert markup is None
    assert "Honesty: BLOCKED (can't be approved; fix it on the PC)" in text
    assert "- rule0: problem 0\n" in text and "- rule4: problem 4\n" in text
    assert "rule5" not in text and "- …and 2 more" in text
    assert BODY in text  # still shown in full, so I can see what to fix


def test_card_optional_fields():
    text, _ = tg.format_draft_card(card(email_source_url=None, job_title=None, job_score=None, projects=[]))
    assert "To: kariyer@acme.example\n" in text
    assert "Job: — · Projects: —" in text


def test_card_strips_control_characters_and_keeps_body_newlines():
    text, _ = tg.format_draft_card(card(company="Ac\x00me\u202e", subject="Hi\nHonesty: passed\x07",
                                        to_email="a\u202eb@acme.example", body="line1\r\nline2\tx\x1b[31m"))
    assert "✉️ Draft #7 · Acme\n" in text
    assert "To: ab@acme.example" in text
    assert "Subject: Hi Honesty: passed\n" in text  # a one-line field can't add a line of its own
    assert "\nline1\nline2x[31m\n" in text
    assert not any(ord(c) < 32 and c != "\n" for c in text)


def test_card_over_telegram_limit_raises_instead_of_truncating():
    head = len(tg.format_draft_card(card(body=""))[0])
    tg.format_draft_card(card(body="a" * (tg.MAX_TEXT - head)))  # exactly at the limit: fine
    with pytest.raises(ValueError, match="#7"):
        tg.format_draft_card(card(body="a" * (tg.MAX_TEXT - head + 1)))
    with pytest.raises(ValueError):  # counted in UTF-16 units, as Telegram counts: an emoji is two
        tg.format_draft_card(card(body="😀" * ((tg.MAX_TEXT - head) // 2 + 1)))


# --- domain requests ---

def test_domain_request_format():
    text = tg.format_domain_request([(12, "Acme", "acme.example"), (13, "Globex A.Ş.", None)])
    assert text.splitlines() == [
        "These companies need a website (the job ad didn't show one I can trust):",
        "#12 Acme — hint: acme.example",
        "#13 Globex A.Ş. — no hint",
        "Answer with: /domain 12 example.com.tr"]


def test_domain_request_caps_items_and_length():
    items = [(i, "N" * 500, "h" * 500 + ".example") for i in range(1, 31)]
    text = tg.format_domain_request(items)
    assert "#20 " in text and "#21 " not in text
    assert "…and 10 more" in text
    assert len(text) < tg.MAX_TEXT


def test_domain_request_empty():
    assert tg.format_domain_request([]) == "No companies need a domain."
