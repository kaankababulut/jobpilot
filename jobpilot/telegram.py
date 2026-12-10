"""Telegram webhook, the pure half: turns an incoming Update into an action, and builds the replies.
No network and no database here, so every rule (who may talk to the bot, what a valid command is) is
tested without either. Anything unexpected parses to None and the webhook just ignores it.
Replies are Bot API calls returned as the webhook's HTTP response body, which Telegram executes itself,
so the server needs no outgoing call (and no bot token) to answer."""
import re
import unicodedata
from dataclasses import dataclass, field
from typing import NamedTuple

from jobpilot.feedback import STATUSES

MAX_ID = 2**63 - 1  # BIGINT; a larger id would be a database error, not just "unknown job"
MAX_CALLBACK_BYTES = 64  # Telegram's own limit on callback_data, so anything longer isn't ours
# [0-9] rather than \d, which also matches other scripts' digits; no leading zero, so one id has one spelling
_ID = r"[1-9][0-9]{0,18}"
_CALLBACK_RE = re.compile(rf"(u|d|a|oa|or):({_ID})")
_ID_RE = re.compile(_ID)

SAVED_UP, SAVED_DOWN = "Saved 👍", "Saved 👎"
APPLIED, ALREADY_APPLIED, UNKNOWN_JOB = "Marked as applied ✅", "Already applied", "Unknown job"
NO_APPS = "No open applications."
ERROR = "Something went wrong"
# outreach replies, used by the webhook (Turkish, like companies.py's refusal messages)
DOMAIN_SET, DOMAIN_UNKNOWN_COMPANY = "Alan adı kaydedildi ✅", "Bilinmeyen şirket"
DOMAIN_ALREADY_SET = "Bu şirketin zaten bir alan adı var"
APPROVED, REJECTED = "Onaylandı ✅", "Reddedildi ❌"
ALREADY_DECIDED, NOT_PENDING = "Bu taslak için zaten karar verildi", "Bu taslak onay beklemiyor"
UNKNOWN_DRAFT = "Bilinmeyen taslak"
HELP = ("JobPilot commands:\n"
        "/apps - open applications\n"
        "/s <id> <status> [note] - update an application\n"
        "/add Company | Title | URL - track an application made elsewhere (URL optional)\n"
        "/domain <company id> <domain or URL> - the website of a company the bot couldn't find\n"
        "/help - this text\n"
        f"Statuses: {', '.join(STATUSES)}\n"
        "Buttons under each job: 👍 / 👎 to label it, ✅ when you've applied.\n"
        "Buttons under each outreach draft: ✅ approve / ❌ reject.")
MAX_TEXT = 4096  # Telegram's limit on a message, counted in UTF-16 code units


# frozen dataclasses rather than NamedTuples: two empty NamedTuples (ListApps() and Help()) would compare equal
@dataclass(frozen=True)
class Label:
    job_id: int
    label: str  # 'up' or 'down'


@dataclass(frozen=True)
class Applied:
    job_id: int


@dataclass(frozen=True)
class ListApps:
    pass


@dataclass(frozen=True)
class SetStatus:
    app_id: int
    status: str
    note: str | None


@dataclass(frozen=True)
class AddApp:
    company: str
    title: str
    url: str | None


@dataclass(frozen=True)
class Help:
    pass


@dataclass(frozen=True)
class SetDomain:
    company_id: int
    text: str  # raw; companies.parse_owner_domain validates it at the webhook, so the rules live in one place


@dataclass(frozen=True)
class OutreachDecide:
    draft_id: int
    decision: str  # 'approve' or 'reject'


Action = Label | Applied | ListApps | SetStatus | AddApp | Help | SetDomain | OutreachDecide


class Incoming(NamedTuple):
    """A parsed update: what to do, where to reply, and (for a button tap) the id to acknowledge."""
    action: Action
    chat_id: int
    callback_id: str | None = None  # set for button taps, which must be answered with answerCallbackQuery


def _is_owner(value, owner_id: int) -> bool:
    # bool is an int in Python, so True == 1 would pass a bare == check
    return isinstance(value, int) and not isinstance(value, bool) and value == owner_id


def _parse_id(text: str) -> int | None:
    if not _ID_RE.fullmatch(text):
        return None
    n = int(text)
    return n if n <= MAX_ID else None


def _id_of(obj: dict, key: str):
    # isinstance, not `or {}`: a string or list where Telegram sends an object must be ignored, not crash
    inner = obj.get(key)
    return inner.get("id") if isinstance(inner, dict) else None


def _parse_callback(cq: dict, owner_id: int) -> Incoming | None:
    sender = _id_of(cq, "from")
    data, callback_id = cq.get("data"), cq.get("id")
    if not _is_owner(sender, owner_id) or not isinstance(data, str) or not isinstance(callback_id, str):
        return None
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        return None
    m = _CALLBACK_RE.fullmatch(data)
    job_id = _parse_id(m.group(2)) if m else None
    if job_id is None:
        return None
    kind = m.group(1)
    if kind in ("oa", "or"):
        action = OutreachDecide(job_id, "approve" if kind == "oa" else "reject")
    else:
        action = Applied(job_id) if kind == "a" else Label(job_id, "up" if kind == "u" else "down")
    return Incoming(action, sender, callback_id)


def _parse_command(text: str) -> Action | None:
    words = text.split(None, 1)  # any whitespace, so a newline after the command works too
    if not words:
        return None
    head, rest = words[0], words[1] if len(words) == 2 else ""
    command, _, _bot = head.partition("@")  # "/apps@example_bot": the suffix Telegram adds in menus
    command, rest = command.lower(), rest.strip()
    if command in ("/start", "/help"):
        return Help()
    if command == "/apps":
        return ListApps()
    if command == "/s":
        parts = rest.split(None, 2)
        if len(parts) < 2:
            return None
        app_id, status = _parse_id(parts[0]), parts[1].lower()
        if app_id is None or status not in STATUSES:
            return None
        note = parts[2].strip() if len(parts) == 3 else ""
        return SetStatus(app_id, status, note or None)
    if command == "/add":
        parts = [p.strip() for p in rest.split("|")]
        if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
            return None
        return AddApp(parts[0], parts[1], (parts[2] if len(parts) == 3 else "") or None)
    if command == "/domain":
        parts = rest.split()
        if len(parts) != 2:  # a domain has no spaces, so a third word means a typo, not part of it
            return None
        company_id = _parse_id(parts[0])
        return SetDomain(company_id, parts[1]) if company_id is not None else None
    return None  # unknown command or plain text


def parse_update(update: dict, owner_id: int) -> Incoming | None:
    """The action an Update asks for, or None to ignore it: not from the owner, not a private chat with
    the owner, malformed, or a kind of update the bot doesn't handle (edited messages, joins, ...)."""
    if not isinstance(update, dict):
        return None
    if "callback_query" in update:
        cq = update["callback_query"]
        return _parse_callback(cq, owner_id) if isinstance(cq, dict) else None
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None  # edited_message and every other update type
    sender, chat = _id_of(msg, "from"), _id_of(msg, "chat")
    text = msg.get("text")
    # both, so the owner talking in a group (chat id != owner) is ignored too: private chat only
    if not _is_owner(sender, owner_id) or not _is_owner(chat, owner_id) or not isinstance(text, str):
        return None
    action = _parse_command(text)
    return Incoming(action, chat) if action else None


def answer_callback(callback_id: str, text: str) -> dict:
    return {"method": "answerCallbackQuery", "callback_query_id": callback_id, "text": text}


def send_text(chat_id: int, text: str) -> dict:
    return {"method": "sendMessage", "chat_id": chat_id, "text": text}


def format_apps(rows: list[dict]) -> str:
    """The /apps reply, from feedback.open_applications rows."""
    if not rows:
        return NO_APPS
    return "\n".join(f"#{r['id']} {r['status']} · {r['title']} @ {r['company']} ({r['applied_on']})" for r in rows)


# --- outreach ---

# bidi overrides/isolates: invisible, but they can make an address read differently from what it is
_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_SEPARATOR = "─" * 20
MAX_ISSUES = 5
MAX_DOMAIN_ITEMS = 20


def _clean(text, keep_newlines: bool = False) -> str:
    """Control characters out (and bidi overrides), \n kept only where asked. Plain text can't carry
    markup, so nothing else needs escaping. A one-line field loses its newlines, so a subject can't fake
    a "Honesty: passed" line of its own."""
    out = []
    for ch in str(text or ""):
        if ch == "\n":
            out.append("\n" if keep_newlines else " ")
        elif unicodedata.category(ch) != "Cc" and ch not in _BIDI:
            out.append(ch)
    text = "".join(out)
    return text if keep_newlines else text.strip()


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # an emoji outside the BMP counts twice, as Telegram counts it


@dataclass(frozen=True)
class DraftCard:
    """What the approval card shows: an outreach_drafts row joined with its company, job and contact page."""
    draft_id: int
    company: str
    to_email: str
    email_source_url: str | None
    job_title: str | None
    job_score: int | None
    projects: list[str]
    honesty_ok: bool
    honesty_issues: list[dict] = field(default_factory=list)  # [{rule, text}] as stored
    subject: str = ""
    body: str = ""


def format_draft_card(draft: DraftCard) -> tuple[str, dict | None]:
    """The approval card's text and buttons. The FULL body is shown because what I approve is what gets
    sent; a card over Telegram's limit raises rather than being cut short. A blocked draft gets no buttons."""
    n = draft.draft_id
    to = _clean(draft.to_email)
    source = _clean(draft.email_source_url)
    job = _clean(draft.job_title) or "—"
    score = f" (score {draft.job_score})" if draft.job_score is not None else ""
    projects = ", ".join(_clean(p) for p in draft.projects) or "—"
    lines = [f"✉️ Draft #{n} · {_clean(draft.company)}",
             f"To: {to} (found on {source})" if source else f"To: {to}",
             f"Job: {job}{score} · Projects: {projects}"]
    if draft.honesty_ok:
        lines.append("Honesty: passed")
    else:
        issues = draft.honesty_issues or []
        lines.append("Honesty: BLOCKED (can't be approved; fix it on the PC)")
        for issue in issues[:MAX_ISSUES]:
            issue = issue if isinstance(issue, dict) else {}
            lines.append(f"- {_clean(issue.get('rule'))}: {_clean(issue.get('text'))}")
        if len(issues) > MAX_ISSUES:
            lines.append(f"- …and {len(issues) - MAX_ISSUES} more")
    lines += [f"Subject: {_clean(draft.subject)}", _SEPARATOR, _clean(draft.body, keep_newlines=True),
              _SEPARATOR, f"Edit on the PC: python -m jobpilot.outreach edit {n}"]
    text = "\n".join(lines)
    if _utf16_len(text) > MAX_TEXT:
        raise ValueError(f"draft #{n}: card is over Telegram's {MAX_TEXT}-character limit")
    if not draft.honesty_ok:
        return text, None
    buttons = [{"text": f"✅ Approve #{n}", "callback_data": f"oa:{n}"},
               {"text": f"❌ Reject #{n}", "callback_data": f"or:{n}"}]
    return text, {"inline_keyboard": [buttons]}


def _short(text, limit: int = 60) -> str:
    text = _clean(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"  # a request list, not approved content


def format_domain_request(items: list[tuple[int, str, str | None]]) -> str:
    """Companies whose website the bot couldn't trust from the job ad, from companies.needs_domain."""
    if not items:
        return "No companies need a domain."
    lines = ["These companies need a website (the job ad didn't show one I can trust):"]
    for company_id, name, hint in items[:MAX_DOMAIN_ITEMS]:
        lines.append(f"#{company_id} {_short(name)} — " + (f"hint: {_short(hint)}" if _clean(hint) else "no hint"))
    if len(items) > MAX_DOMAIN_ITEMS:
        lines.append(f"…and {len(items) - MAX_DOMAIN_ITEMS} more")
    lines.append(f"Answer with: /domain {items[0][0]} example.com.tr")
    return "\n".join(lines)
