"""LLM.parse() against the real ledger (pytest -m db). The client is a real anthropic.Anthropic over an
httpx2.MockTransport (FakeAnthropicClient), so the SDK's own parsing and error mapping run, but nothing is
ever sent: never the real API. Every row goes into the pg fixture's throwaway schema."""
import json
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from pydantic import BaseModel

from jobpilot import llm
from test_db import one
from test_llm_budget_db import row, statuses
from tests.fakes import FakeAnthropicClient, api_error, message

pytestmark = pytest.mark.db

MODEL = "claude-opus-5-5"
CAP, MAX_CALL = Decimal("4.50"), Decimal("0.50")
SYSTEM, USER, MAX_TOKENS = "You extract facts.", "Acme makes widgets.", 2000
REAL = Decimal("0.012000")  # message()'s 1500 in + 300 out on Opus
MODEL_TEXT = "MODEL-SAYS-SOMETHING-PRIVATE"  # must never reach an exception message or chain
API_TEXT = "API-ERROR-DETAIL-TEXT"


class Facts(BaseModel):
    summary: str


SCHEMA = anthropic.transform_schema(Facts)  # what the API receives
EST = llm.estimate_cost(len(SYSTEM) + len(USER) + len(json.dumps(SCHEMA)), MAX_TOKENS, MODEL)


class Borrowed:
    """A conn_factory handing out the fixture's connection without closing it; counts how often it was opened."""
    def __init__(self, conn):
        self.conn, self.opened = conn, 0

    def __call__(self):
        self.opened += 1
        return self

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")  # only checked for presence; the client is fake


def run(pg, client, effort=None, cap=CAP):
    return llm.LLM(Borrowed(pg), cap, MAX_CALL, effort=effort, client=client).parse(
        "enrich", MODEL, SYSTEM, USER, Facts, MAX_TOKENS)


def only_row(pg) -> tuple:
    (call_id,) = one(pg, "SELECT id FROM llm_calls WHERE status <> 'refused'")
    return row(pg, call_id)


def assert_clean(exc: BaseException, *secrets: str) -> None:
    # no chained exception at all, so a logged traceback can't show the SDK's or pydantic's text
    assert exc.__cause__ is None and exc.__context__ is None
    assert not any(s in str(exc) for s in secrets)


def test_ok_records_the_real_cost_and_sends_only_the_expected_fields(pg):
    fake = FakeAnthropicClient(message('{"summary": "widgets"}'))
    result = run(pg, fake.client)
    assert result.parsed == Facts(summary="widgets") and result.cost == REAL and result.overrun == 0
    assert row(pg, result.call_id) == ("ok", EST, REAL, 1500, 300, 0, 0, "end_turn", None, "req_test_1", True)
    (body,) = fake.requests
    # exactly these fields: no thinking, temperature, top_p or top_k; output_config holds only the schema
    assert set(body) == {"model", "max_tokens", "system", "messages", "output_config"}
    assert (body["model"], body["max_tokens"], body["system"]) == (MODEL, MAX_TOKENS, SYSTEM)
    assert body["messages"] == [{"role": "user", "content": USER}]
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}


def test_effort_is_sent_only_when_set(pg):
    fake = FakeAnthropicClient(message('{"summary": "x"}'))
    run(pg, fake.client, effort="low")
    assert fake.requests[0]["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"}


def test_max_tokens_with_truncated_json_is_an_error_at_the_billed_cost(pg):
    fake = FakeAnthropicClient(message('{"summary": "' + MODEL_TEXT, stop_reason="max_tokens"))
    with pytest.raises(llm.LLMError, match="stop:max_tokens") as e:
        run(pg, fake.client)
    assert_clean(e.value, MODEL_TEXT)
    assert only_row(pg) == ("error", EST, REAL, 1500, 300, 0, 0, "max_tokens", "stop:max_tokens", "req_test_1", True)


def test_plain_text_refusal_is_an_error_at_the_billed_cost(pg):
    fake = FakeAnthropicClient(message(f"I can't help with that. {MODEL_TEXT}", stop_reason="refusal"))
    with pytest.raises(llm.LLMError, match="stop:refusal") as e:
        run(pg, fake.client)
    assert_clean(e.value, MODEL_TEXT)
    assert only_row(pg) == ("error", EST, REAL, 1500, 300, 0, 0, "refusal", "stop:refusal", "req_test_1", True)


def test_json_that_fails_the_schema_is_invalid_output(pg):
    fake = FakeAnthropicClient(message(json.dumps({"wrong": MODEL_TEXT})))
    with pytest.raises(llm.LLMError, match="invalid_output") as e:
        run(pg, fake.client)
    assert_clean(e.value, MODEL_TEXT)
    assert only_row(pg) == ("error", EST, REAL, 1500, 300, 0, 0, "end_turn", "invalid_output", "req_test_1", True)


def test_unreadable_body_is_invalid_output_at_the_estimate(pg):
    with pytest.raises(llm.LLMError, match="invalid_output") as e:
        run(pg, FakeAnthropicClient(MODEL_TEXT.encode()).client)  # not JSON: no usage to price
    assert_clean(e.value, MODEL_TEXT)
    assert only_row(pg) == ("error", EST, EST, None, None, None, None, None, "invalid_output", "req_test_1", True)


@pytest.mark.parametrize("usage", ["null", "empty", "missing", "partial"])
def test_body_without_token_counts_is_invalid_output_at_the_estimate(pg, usage):
    body = message('{"summary": "x"}')
    if usage == "missing":
        del body["usage"]
    else:
        body["usage"] = {"null": None, "empty": {}, "partial": {"input_tokens": 1500}}[usage]
    with pytest.raises(llm.LLMError, match="invalid_output"):
        run(pg, FakeAnthropicClient(body).client)
    # never $0: the call was answered, so it was billed at some unknown amount
    assert only_row(pg) == ("error", EST, EST, None, None, None, None, "end_turn", "invalid_output", "req_test_1", True)


def test_failed_settle_after_a_status_error_carries_no_api_text(pg, monkeypatch):
    def db_down(*args, **kwargs):
        raise RuntimeError("database went away")
    monkeypatch.setattr(llm, "settle", db_down)
    fake = FakeAnthropicClient(api_error("rate_limit_error", API_TEXT), status=429)
    with pytest.raises(RuntimeError, match="database went away") as e:
        run(pg, fake.client)
    assert_clean(e.value, API_TEXT)
    assert only_row(pg)[:3] == ("reserved", EST, None)  # unsettled, so it keeps counting at its estimate


def test_missing_parsed_output_is_an_error(pg):
    with pytest.raises(llm.LLMError, match="no_parsed_output"):
        run(pg, FakeAnthropicClient(message(None)).client)  # no text block at all
    got = only_row(pg)
    assert got[:3] == ("error", EST, REAL) and got[8] == "no_parsed_output"


@pytest.mark.parametrize("name, status, kind", [("RateLimitError", 429, "rate_limit_error"),
                                                ("InternalServerError", 500, "api_error"),
                                                ("BadRequestError", 400, "invalid_request_error")])
def test_status_error_costs_nothing(pg, name, status, kind):
    fake = FakeAnthropicClient(api_error(kind, API_TEXT), status=status, request_id="req_err_1")
    with pytest.raises(llm.LLMError, match=rf"{name} \(HTTP {status}\)") as e:
        run(pg, fake.client)
    assert_clean(e.value, API_TEXT)
    assert len(fake.requests) == 1  # no SDK retry
    assert only_row(pg) == ("error", EST, Decimal(0), None, None, None, None, None, name, "req_err_1", True)


@pytest.mark.parametrize("error, name", [(httpx2.ConnectError("refused"), "APIConnectionError"),
                                         (httpx2.ReadTimeout("slow"), "APITimeoutError")])
def test_connection_error_keeps_the_estimate(pg, error, name):
    fake = FakeAnthropicClient(error=error)
    with pytest.raises(llm.LLMError, match=f"not reached: {name}") as e:
        run(pg, fake.client)
    assert_clean(e.value)
    assert len(fake.requests) == 1  # one attempt, so at most one billed call behind one estimate
    got = only_row(pg)
    assert got[:3] == ("error", EST, EST) and got[8] == name


def test_unexpected_error_is_settled_at_the_estimate_and_reraised(pg):
    def boom(**kwargs):
        raise ZeroDivisionError("boom")
    client = SimpleNamespace(messages=SimpleNamespace(with_raw_response=SimpleNamespace(create=boom)))
    with pytest.raises(ZeroDivisionError):
        run(pg, client)
    got = only_row(pg)
    assert got[:3] == ("error", EST, EST) and got[8] == "ZeroDivisionError"


def test_budget_exceeded_never_calls_the_api(pg):
    fake = FakeAnthropicClient(message('{"summary": "x"}'))
    with pytest.raises(llm.BudgetExceeded):
        run(pg, fake.client, cap=EST - Decimal("0.000001"))
    assert fake.requests == [] and statuses(pg) == ["refused"]


def test_an_overrun_is_reported(pg):
    # far more input tokens than the chars/2 estimate allowed for (e.g. emoji-heavy text)
    fake = FakeAnthropicClient(message('{"summary": "x"}', input_tokens=100_000, output_tokens=0))
    result = run(pg, fake.client)
    assert result.cost == Decimal("0.400000") and result.overrun == Decimal("0.400000") - EST > 0


def test_each_ledger_step_gets_its_own_connection(pg):
    factory = Borrowed(pg)
    llm.LLM(factory, CAP, MAX_CALL, client=FakeAnthropicClient(message('{"summary": "x"}')).client).parse(
        "enrich", MODEL, SYSTEM, USER, Facts, MAX_TOKENS)
    assert factory.opened == 2  # one for reserve, one for settle; none held open through the call


# --- the --spend CLI ---

class BorrowedCli(Borrowed):
    def __call__(self, url, read_only=False):
        self.read_only = read_only
        return super().__call__()


def test_spend_cli_prints_this_months_total(pg, monkeypatch, capsys):
    monkeypatch.setattr(llm, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # only checked for presence
    borrowed = BorrowedCli(pg)
    monkeypatch.setattr(llm, "connect", borrowed)
    assert llm.main(["--spend"]) == 0
    assert capsys.readouterr().out == "This month (UTC): $0.0000 of $4.50 cap (0 calls, 0 errors)\n"
    pg.execute("INSERT INTO llm_calls (purpose, model, status, est_cost_usd, cost_usd) VALUES "
               "('draft','m','ok',0.2,0.012), ('draft','m','error',0.2,0), ('draft','m','reserved',0.1,NULL), "
               "('draft','m','refused',0.9,0), ('draft','m','ok',0.2,0.5)")
    pg.execute("INSERT INTO llm_calls (purpose, model, status, est_cost_usd, cost_usd, created_at) "
               "VALUES ('draft','m','ok',1,1, now() - interval '40 days')")  # last month: not counted
    assert llm.main(["--spend", "--cap", "5"]) == 0
    assert capsys.readouterr().out == "This month (UTC): $0.6120 of $5.00 cap (4 calls, 1 errors)\n"
    assert borrowed.read_only is True
