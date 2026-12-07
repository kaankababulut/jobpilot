"""Claude calls for outreach: prices, cost accounting and the wrapper for untrusted text.
Prices, estimates and untrusted() are pure; the budget ledger (month_spend, reserve, settle) writes to the
llm_calls table; LLM.parse() makes one structured-output call between a reserve and a settle.
CLI: `python -m jobpilot.llm --spend [--url-env NAME]` prints this UTC month's spend against
the cap (outreach.monthly_cap_usd in config.json, read by outreach_settings; --cap overrides it). Every cost is a Decimal, because floats can't hold 0.1 exactly and a spend cap
that drifts by rounding errors is not a cap.

Page text is data, never instructions. Anything fetched from a company website goes through untrusted(),
which wraps it in <untrusted_page> and neutralises < and >, so the page can't close the tag and pose as
our own prompt. The system prompt tells the model that whatever is inside the tag is only material to read."""
import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from jobpilot.db import connect, redact
from jobpilot.migrate import add_url_env

try:
    from dotenv import load_dotenv
except ImportError:  # same fallback as job_searcher: env vars set by hand still work
    def load_dotenv(*args, **kwargs): return False

# No top-level `import anthropic`: the API image doesn't install the SDK, and importing jobpilot.llm (for
# prices or the ledger) must never need it. LLM.parse() imports it when it actually calls Claude.


class UnknownModel(ValueError):
    """A model with no known price. Fail closed: we can't check the budget for a call we can't price."""


class BudgetExceeded(Exception):
    """The call would go over the monthly cap or max_call_usd, so it was refused before reaching the API."""


class LedgerBusy(RuntimeError):
    """The connection was already inside a transaction. reserve/settle must commit on their own, so they
    refuse rather than commit (or nest inside) someone else's unfinished work."""


class LLMError(Exception):
    """The call failed (status, connection or timeout error, a refusal, a cut-off answer, or no key);
    the ledger row, if one was reserved, records the error type."""


# USD per 1M tokens, by exact model id. Taken from Anthropic's pricing page on 2026-11-26.
# Re-check the page whenever you change or add a price: a wrong price here makes the budget cap wrong.
PRICES: dict[str, dict[str, Decimal]] = {
    "claude-opus-5-5": {"input": Decimal("4"), "output": Decimal("20")},
    "claude-sonnet-5-5": {"input": Decimal("2"), "output": Decimal("10")},
    "claude-haiku-5-5": {"input": Decimal("0.10"), "output": Decimal("0.50")},
}
# Haiku 5.5's price above holds for prompts up to 100K tokens (it rises beyond); estimate_cost refuses
# bigger prompts rather than price them too low. Outreach prompts are a few thousand tokens.
MAX_INPUT_TOKENS: dict[str, int] = {"claude-haiku-5-5": 100_000}
CACHE_WRITE_MULTIPLIER = Decimal("1.25")  # writing a prompt to the cache costs 1.25x the input price
CACHE_READ_MULTIPLIER = Decimal("0.1")    # reading it back costs 0.1x
PER_TOKENS = Decimal(1_000_000)
USD_PLACES = Decimal("0.000001")  # matches NUMERIC(10,6) in llm_calls
CHARS_PER_TOKEN = 2  # deliberately low (real text is ~3-4 chars per token), so estimates come out high

# Estimates round UP (ROUND_CEILING): they guard the cap, and rounding one down could let a call through
# that the cap should have refused. Real costs round half-up, the normal accounting rule, so they are fair.


def _prices(model: str) -> dict[str, Decimal]:
    if model not in PRICES:
        raise UnknownModel(f"no price for model {model!r}; add it to jobpilot.llm.PRICES")
    return PRICES[model]


def _tokens(usage: object, name: str) -> int:
    # the SDK's Usage object and a plain dict (tests, stored rows) both work; a missing or None field is 0
    value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
    return int(value or 0)


def cost_of(usage: object, model: str) -> Decimal:
    """The real cost of one call from its usage (input_tokens, output_tokens, cache_creation_input_tokens,
    cache_read_input_tokens). Opus thinking tokens are billed inside output_tokens, so they are included."""
    p = _prices(model)
    total = (_tokens(usage, "input_tokens") * p["input"]
             + _tokens(usage, "output_tokens") * p["output"]
             + _tokens(usage, "cache_creation_input_tokens") * p["input"] * CACHE_WRITE_MULTIPLIER
             + _tokens(usage, "cache_read_input_tokens") * p["input"] * CACHE_READ_MULTIPLIER)
    return (total / PER_TOKENS).quantize(USD_PLACES, rounding=ROUND_HALF_UP)


def estimate_cost(chars: int, max_tokens: int, model: str) -> Decimal:
    """The worst-case cost before a call: ceil(chars / 2) input tokens (chars = system prompt + messages)
    and the full max_tokens of output. All input is priced at the full input price: we don't use prompt
    caching, and if it is ever switched on this must use CACHE_WRITE_MULTIPLIER instead.
    chars / 2 is a safe margin for ordinary text (Turkish and English), not a hard bound: emoji and some
    other symbols can take more than one token per character, so a real cost can exceed this estimate.
    settle() records the real cost anyway and reports the overrun."""
    p = _prices(model)
    input_tokens = -(-max(chars, 0) // CHARS_PER_TOKEN)  # ceiling division without floats
    if input_tokens > MAX_INPUT_TOKENS.get(model, input_tokens):
        raise UnknownModel(f"no price for a {input_tokens}-token prompt on {model!r}; shorten the input")
    total = input_tokens * p["input"] + max(max_tokens, 0) * p["output"]
    return (total / PER_TOKENS).quantize(USD_PLACES, rounding=ROUND_CEILING)


_ANGLES = str.maketrans({"<": "‹", ">": "›"})
# C0/C1 controls except \t (09) and \n (0a), plus zero-width and bidi-override characters, which can hide
# text from a human reviewer while the model still reads it
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁠-⁩﻿]")
_UNSAFE_LABEL = re.compile(r"[^A-Za-z0-9._:/?=&%#~+-]")  # URL-ish characters; no quotes, spaces or angles
MAX_LABEL = 200


def untrusted(label: str, text: str, max_chars: int | None = None) -> str:
    """Wrap third-party text as <untrusted_page source="label">...</untrusted_page> for a prompt.
    The text keeps its letters (Turkish included) but loses control characters, and its < > become ‹ ›,
    so it can never contain a closing tag. The label is cut down to URL-safe characters. With max_chars,
    the cleaned text is capped and a note says how much was cut, so the model knows it saw only part."""
    safe_label = _UNSAFE_LABEL.sub("_", str(label).translate(_ANGLES))[:MAX_LABEL]
    clean = _CONTROL.sub("", str(text).replace("\r\n", "\n").replace("\r", "\n")).translate(_ANGLES)
    if max_chars is not None and len(clean) > max_chars:
        clean = clean[:max(max_chars, 0)] + f"\n[truncated: {max(max_chars, 0)} of {len(clean)} characters kept]"
    return f'<untrusted_page source="{safe_label}">\n{clean}\n</untrusted_page>'


# --- Budget ledger ---------------------------------------------------------------------------------------
# Reserve, then settle. Before a call, reserve() writes a 'reserved' row at the call's worst-case estimate
# and commits; only then is the API called; afterwards settle() replaces the estimate with the real cost.
# While a row is reserved it counts toward the cap at its estimate. So if the process crashes mid-call and
# never settles, the call still counts: we can't know whether Anthropic billed it, and counting the estimate
# errs on the side of spending less. A crashed call can only make the cap stricter, never looser.

# One fixed advisory-lock key for the whole ledger ("JPLLM" in hex + 1). Every reserve() takes it, so two
# processes can't both read the same spend, both see room, and both go over the cap together.
LEDGER_LOCK = 0x4A504C4C4D000001

# The current UTC month as a range on created_at. A range (not date_trunc on the column) lets Postgres use
# llm_calls_created_idx. AT TIME ZONE 'UTC' makes the bounds the same whatever the session's TimeZone.
THIS_MONTH = """
WHERE created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
  AND created_at < (date_trunc('month', now() AT TIME ZONE 'UTC') + interval '1 month') AT TIME ZONE 'UTC'
"""
SPEND_EXPR = "COALESCE(sum(CASE WHEN status = 'reserved' THEN est_cost_usd ELSE cost_usd END), 0)"
MONTH_SPEND_SQL = f"SELECT {SPEND_EXPR} FROM llm_calls {THIS_MONTH}"
# for the --spend CLI; calls and errors are counted like llm_spend_monthly (refused rows aren't calls)
MONTH_SUMMARY_SQL = (f"SELECT {SPEND_EXPR}, count(*) FILTER (WHERE status <> 'refused'), "
                     f"count(*) FILTER (WHERE status = 'error') FROM llm_calls {THIS_MONTH}")
INSERT_CALL_SQL = """
INSERT INTO llm_calls (purpose, model, status, est_cost_usd, cost_usd) VALUES (%s, %s, %s, %s, %s) RETURNING id
"""
# cost NULL means "keep the estimate" (a timeout: we can't tell whether it was billed)
SETTLE_SQL = """
UPDATE llm_calls
SET status = %s, cost_usd = COALESCE(%s, est_cost_usd),
    input_tokens = %s, output_tokens = %s, cache_creation_tokens = %s, cache_read_tokens = %s,
    stop_reason = %s, error_type = %s, request_id = %s, finished_at = now()
WHERE id = %s AND status = 'reserved'
RETURNING est_cost_usd, cost_usd
"""


@dataclass(frozen=True)
class Settlement:
    """What settle() did. Truthy when the row was settled. overrun is how far the real cost went over the
    reserved estimate (0 normally): the cap was checked against the estimate, so the caller should log it."""
    settled: bool
    overrun: Decimal = Decimal(0)

    def __bool__(self) -> bool:
        return self.settled


def _idle(conn) -> bool:
    from psycopg.pq import TransactionStatus  # lazy, like jobpilot.db: importing llm needs no driver
    return conn.info.transaction_status == TransactionStatus.IDLE


def _own_transaction(conn):
    # conn.transaction() commits at the end of the block, in autocommit mode or not. But inside an open
    # transaction it would only make a savepoint, and nothing would commit until the caller does.
    if not _idle(conn):
        raise LedgerBusy("the connection has an open transaction; commit or roll back before using the ledger")
    return conn.transaction()


def month_spend(conn) -> Decimal:
    """This UTC month's spend over all models: settled calls at their cost, reserved ones at their estimate,
    refused ones at 0 (their cost is 0). Called on an idle non-autocommit connection, it ends the read
    transaction it opened, so the next reserve() doesn't find the connection busy."""
    was_idle = _idle(conn)
    spent = Decimal(conn.execute(MONTH_SPEND_SQL).fetchone()[0])
    if was_idle:
        conn.rollback()  # only a read: nothing to keep (a no-op in autocommit mode)
    return spent


def reserve(conn, purpose: str, model: str, est: Decimal, cap: Decimal, max_call: Decimal) -> int:
    """Book a call at its estimate before sending it; returns the llm_calls id to settle() afterwards.
    In its own committed transaction, under the ledger lock, so concurrent reservations are checked one at
    a time. If est is over max_call, or this month's spend plus est is over cap, it records a 'refused' row
    (cost 0), commits it and raises BudgetExceeded: the API must not be called. Exactly at the cap is allowed.
    Amounts must be Decimal (a float would bring rounding errors into the cap); est is rounded up to the
    micro-dollar the table stores, and must be positive (a zero or negative estimate would hide spend)."""
    if not all(isinstance(x, Decimal) for x in (est, cap, max_call)):
        raise TypeError("est, cap and max_call must be Decimal, not float or int")
    est = est.quantize(USD_PLACES, rounding=ROUND_CEILING)
    if est <= 0:
        raise ValueError(f"the estimate must be positive, got {est}")
    refused = None
    with _own_transaction(conn):
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LEDGER_LOCK,))  # held until this transaction ends
        spent = month_spend(conn)  # read after the lock, so it includes whatever the previous holder booked
        if est > max_call:
            refused = f"this call's estimate ${est} is over the ${max_call} per-call limit"
        elif spent + est > cap:
            refused = f"this call's estimate ${est} would take this month's spend over the ${cap} cap"
        status, cost = ("refused", Decimal(0)) if refused else ("reserved", None)
        call_id = conn.execute(INSERT_CALL_SQL, (purpose, model, status, est, cost)).fetchone()[0]
    # raised outside the block, so the refused row is committed first and stays as a record of the refusal
    if refused:
        raise BudgetExceeded(f"LLM call refused: {refused} "
                             f"(spent ${spent} of ${cap} this UTC month, ${max(cap - spent, Decimal(0))} remaining)")
    return call_id


def settle(conn, call_id: int, status: str, cost: Decimal | None, usage: object = None,
           stop_reason: str | None = None, error_type: str | None = None,
           request_id: str | None = None) -> Settlement:
    """Close a reservation: status 'ok' or 'error', the real cost (None keeps the estimate, for a timeout
    that may have been billed), token counts from usage, and the stop reason, error type and request id.
    Prompts and responses are never stored. Commits. Only a row that is still 'reserved' changes, so a second
    settle of the same call is a no-op and returns a falsy Settlement.
    A real cost above the estimate is still recorded (it is what was billed), and returned as the overrun:
    the estimate is a safe margin, not a hard bound (see estimate_cost)."""
    if status not in ("ok", "error"):
        raise ValueError(f"settle status must be 'ok' or 'error', not {status!r}")
    tokens = [None] * 4 if usage is None else [
        _tokens(usage, name) for name in
        ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    with _own_transaction(conn):
        row = conn.execute(SETTLE_SQL, (status, cost, *tokens, stop_reason, error_type, request_id,
                                        call_id)).fetchone()
    if row is None:
        return Settlement(False)
    return Settlement(True, max(row[1] - row[0], Decimal(0)))


# --- Settings from config.json ---------------------------------------------------------------------------
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PURPOSES = ("enrich", "draft", "honesty")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONSOLE_LIMIT = Decimal("5")  # the Anthropic console's monthly limit; our own cap must sit at or under it


@dataclass(frozen=True)
class OutreachSettings:
    """config.json's "outreach" block, checked. models maps each purpose (enrich, draft, honesty) to a priced
    model id; cap and max_call are the monthly and per-call USD limits; profile_path is absolute."""
    models: dict[str, str]
    effort: str | None
    cap: Decimal
    max_call: Decimal
    max_tokens: int
    profile_path: str


def read_config() -> dict:
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def _money(block: dict, key: str) -> Decimal:
    # Strings only: JSON 0.1 becomes a float, which is already inexact before Decimal ever sees it
    value = block.get(key)
    if not isinstance(value, str):
        raise ValueError(f'outreach.{key} must be a string like "4.50", not {type(value).__name__}')
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        raise ValueError(f"outreach.{key} must be a positive amount, got {value!r}")
    return amount


def outreach_settings(cfg: dict) -> OutreachSettings:
    """Read and check the "outreach" block. Fails closed with a ValueError naming the bad field: a budget
    we can't read exactly is not a budget, so nothing may call Claude on a guess."""
    block = cfg.get("outreach")
    if not isinstance(block, dict):
        raise ValueError('config.json has no "outreach" block')
    models = block.get("models")
    if not isinstance(models, dict):
        raise ValueError("outreach.models must map each purpose to a model id")
    for purpose in PURPOSES:
        if purpose not in models:
            raise ValueError(f"outreach.models has no model for {purpose!r}")
    for purpose, model in models.items():
        if model not in PRICES:  # unpriced means the cap can't be checked, as in _prices()
            raise ValueError(f"outreach.models.{purpose}: no price for model {model!r} in jobpilot.llm.PRICES")
    effort = block.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"outreach.effort must be null or one of {', '.join(EFFORTS)}, got {effort!r}")
    cap, max_call = _money(block, "monthly_cap_usd"), _money(block, "max_call_usd")
    if cap > CONSOLE_LIMIT:
        raise ValueError(f"outreach.monthly_cap_usd {cap} is over the ${CONSOLE_LIMIT} console limit")
    if max_call > cap:
        raise ValueError(f"outreach.max_call_usd {max_call} is over monthly_cap_usd {cap}")
    max_tokens = block.get("max_tokens")
    if type(max_tokens) is not int or max_tokens <= 0:  # type(), so true/false (bool is an int) don't pass
        raise ValueError(f"outreach.max_tokens must be a positive integer, got {max_tokens!r}")
    profile = block.get("profile")
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("outreach.profile must name the profile file")
    return OutreachSettings(dict(models), effort, cap, max_call, max_tokens,
                            os.path.join(ROOT, profile))  # join keeps an absolute path as is


# --- The API call ----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ParseResult:
    """One successful call: the validated Pydantic object, its llm_calls id, the real cost, and how far that
    cost went over the reserved estimate (0 normally; worth logging when it isn't)."""
    parsed: Any
    call_id: int
    cost: Decimal
    overrun: Decimal


# These stop reasons mean the answer is unusable, but the tokens were still billed
BAD_STOPS = ("refusal", "max_tokens")


class LLM:
    """Structured-output calls to Claude, each booked in the llm_calls ledger: reserve, call, settle.
    conn_factory is a zero-argument callable returning a new psycopg connection (e.g. lambda: connect(url)).
    reserve and settle each get their own short connection rather than one held open through the call,
    so a connection dropped during a slow call can't stop the settle. client is for tests (a real SDK client
    over a mock transport); without it the real client is built on first use. effort, when set, is sent as
    output_config.effort.
    Every LLMError is raised outside any `except` block, so it carries no __cause__ or __context__: the SDK's
    exceptions can quote API error text or the model's own output, and a logged traceback must show neither."""

    def __init__(self, conn_factory: Callable[[], Any], cap: Decimal, max_call: Decimal,
                 effort: str | None = None, client: Any = None, settings: OutreachSettings | None = None):
        self.conn_factory, self.cap, self.max_call, self.effort = conn_factory, cap, max_call, effort
        self.settings = settings  # for parse_for(); parse() with an explicit model doesn't need it
        self._client = client

    @classmethod
    def from_config(cls, cfg: dict, conn_factory: Callable[[], Any], client: Any = None) -> "LLM":
        """An LLM with the cap, per-call limit, effort and per-purpose models from config.json's outreach block."""
        s = outreach_settings(cfg)
        return cls(conn_factory, s.cap, s.max_call, s.effort, client=client, settings=s)

    def parse_for(self, purpose: str, system: str, user: str, schema: type,
                  max_tokens: int | None = None) -> ParseResult:
        """parse() with the model for this purpose (and max_tokens, unless given) taken from the settings."""
        if self.settings is None:
            raise ValueError("this LLM has no settings; build it with LLM.from_config or pass the model to parse()")
        if purpose not in self.settings.models:
            raise ValueError(f"no model configured for purpose {purpose!r}")
        return self.parse(purpose, self.settings.models[purpose], system, user, schema,
                          self.settings.max_tokens if max_tokens is None else max_tokens)

    def _get_client(self):
        if self._client is None:
            import anthropic
            # The SDK reads ANTHROPIC_API_KEY itself; we only ever check that it is there.
            # No SDK retries: each retry of a timed-out call could be billed again, while the ledger holds only
            # one estimate, so retries could triple a cost the cap never saw. A failed call fails once (a 429 or
            # 5xx at cost 0, a timeout at its estimate); the caller retries later through a new reservation.
            # 180 s, because without retries one slow Opus answer must still fit in a single attempt.
            self._client = anthropic.Anthropic(timeout=180, max_retries=0)
        return self._client

    def _settle(self, call_id: int, status: str, cost: Decimal | None, **fields) -> Settlement:
        with self.conn_factory() as conn:
            return settle(conn, call_id, status, cost, **fields)

    def parse(self, purpose: str, model: str, system: str, user: str, schema: type, max_tokens: int) -> ParseResult:
        """One call whose answer must validate against the Pydantic model `schema`. Raises BudgetExceeded
        (no API call made), LLMError (the call failed; the ledger row says why), or UnknownModel.
        Only token counts, cost, stop reason, error type and request id are recorded: never the prompt or answer.
        No thinking, temperature, top_p or top_k are sent (Opus 5.5 rejects them)."""
        if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
            raise LLMError("ANTHROPIC_API_KEY is not set")  # checked before booking anything
        try:
            import anthropic
        except ImportError:
            anthropic = None
        if anthropic is None:
            raise LLMError("the anthropic package is not installed (pip install -r requirements.txt)")
        client = self._get_client()  # before reserve(), so a client that can't be built books nothing
        # The same JSON-schema format the SDK's messages.parse() builds, but sent through create(): parse()
        # validates the answer inside the SDK and raises pydantic's error (which quotes the model's text) before
        # we could read stop_reason or usage. With create() we read those first and validate ourselves.
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}}
        if self.effort:
            output_config["effort"] = self.effort
        # the schema travels with the prompt and is billed as input, so it counts toward the estimate
        chars = len(system) + len(user) + len(json.dumps(output_config["format"]["schema"]))
        est = estimate_cost(chars, max_tokens, model)
        with self.conn_factory() as conn:
            call_id = reserve(conn, purpose, model, est, self.cap, self.max_call)  # BudgetExceeded passes through
        kwargs: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": system,
                                  "messages": [{"role": "user", "content": user}], "output_config": output_config}
        # The except blocks only note what happened; the settle runs after the try, so that neither the settle's
        # own error (if the database fails) nor our LLMError can carry the SDK's exception as __context__.
        failure = None  # (cost, error_type, request_id, message)
        try:
            # raw: the JSON body as received, so even a body the SDK couldn't model still gives us usage to settle
            raw = client.messages.with_raw_response.create(**kwargs)
        except anthropic.APIStatusError as e:
            # the API answered with an error (incl. 429 RateLimitError): nothing was billed
            name = type(e).__name__
            failure = (Decimal(0), name, getattr(e, "request_id", None),
                       f"Claude API error: {name} (HTTP {getattr(e, 'status_code', '?')})")
        except anthropic.APIConnectionError as e:
            # no answer (incl. APITimeoutError): we can't tell whether it was billed, so the estimate stays
            failure = (None, type(e).__name__, None, f"Claude API not reached: {type(e).__name__}")
        except Exception as e:
            self._settle(call_id, "error", None, error_type=type(e).__name__)
            raise
        if failure is not None:
            cost, error_type, request_id, message = failure
            # if this settle fails, the row stays 'reserved' and keeps counting at its estimate: safe
            self._settle(call_id, "error", cost, error_type=error_type, request_id=request_id)
            raise LLMError(message)
        return self._read(raw, call_id, model, schema)

    def _read(self, raw: Any, call_id: int, model: str, schema: type) -> ParseResult:
        """Settle a call the API answered: usage and stop_reason from the raw JSON body, then validation."""
        request_id = getattr(raw, "request_id", None)
        usage = stop = cost = parsed = None  # cost None keeps the estimate if usage can't be read
        body: Any = {}
        error = None
        try:
            body = raw.json()
            usage, stop = body.get("usage"), body.get("stop_reason")
            # without both token counts the real cost is unknown: keep the estimate, never price it at $0
            if not (isinstance(usage, Mapping)
                    and all(isinstance(usage.get(k), int) for k in ("input_tokens", "output_tokens"))):
                raise ValueError("no token counts in the response")
            cost = cost_of(usage, model)
        except Exception:
            usage, cost, error = None, None, "invalid_output"
        if error is None and stop in BAD_STOPS:
            error = f"stop:{stop}"  # cut off or refused: unusable, and not worth validating
        if error is None:
            # the first text block, as the SDK's parsed_output takes it
            texts = [b.get("text") for b in body.get("content") or [] if isinstance(b, Mapping) and b.get("type") == "text"]
            if not texts:
                error = "no_parsed_output"
            else:
                try:
                    parsed = schema.model_validate_json(texts[0])
                except Exception:  # pydantic's ValidationError quotes the model's output, so only its kind is kept
                    error = "invalid_output"
        if error:
            # an answer we can't use was still billed, so it is settled at its real cost when we know it
            self._settle(call_id, "error", cost, usage=usage, stop_reason=stop, error_type=error, request_id=request_id)
            raise LLMError(f"Claude returned no usable answer ({error})")
        done = self._settle(call_id, "ok", cost, usage=usage, stop_reason=stop, request_id=request_id)
        return ParseResult(parsed, call_id, cost, done.overrun)


# --- CLI -------------------------------------------------------------------------------------------------
def _usd(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not an amount: {text!r}")
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"must be a non-negative amount: {text!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jobpilot.llm", description="LLM budget tools")
    parser.add_argument("--spend", action="store_true", help="print this UTC month's LLM spend against the cap")
    parser.add_argument("--cap", type=_usd, help="monthly cap in USD (default: outreach.monthly_cap_usd in config.json)")
    add_url_env(parser)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.spend:
        parser.print_help()
        return 1
    cap = args.cap
    if cap is None:
        try:
            cap = outreach_settings(read_config()).cap
        except (OSError, ValueError) as e:  # json's decode error is a ValueError too
            print(f"ERROR: config.json: {e}", file=sys.stderr)
            return 1
    load_dotenv(os.path.join(ROOT, ".env"))
    url = os.environ.get(args.url_env, "").strip()
    if not url:
        print(f"ERROR: {args.url_env} not set", file=sys.stderr)  # the name only, never a value
        return 1
    try:
        with connect(url, read_only=True) as conn:
            spent, calls, errors = conn.execute(MONTH_SUMMARY_SQL).fetchone()
    except Exception as e:
        print(f"ERROR: spend not read: {redact(e, url)}", file=sys.stderr)
        return 1
    print(f"This month (UTC): ${Decimal(spent):.4f} of ${cap:.2f} cap ({calls} calls, {errors} errors)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
