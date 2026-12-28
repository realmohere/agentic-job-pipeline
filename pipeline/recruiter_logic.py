"""recruiter_logic.py - pure helpers for job-seeker recruiter outreach.

No database, network, or API imports live here, so every rule that decides who
gets emailed and when can be unit tested in isolation (see tests/).

Covers:
  * parsing recruiter names/titles out of web-search result titles
  * guessing a work email from a name + company domain + known pattern
  * the follow-up timer (when the next email in the sequence is due)
  * building the RFC 822 message Gmail's API sends (with threading headers)
  * reading a Gmail thread to tell a real reply from a bounce
"""
from __future__ import annotations

import base64
import re
import unicodedata
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Recruiter search results
# ---------------------------------------------------------------------------

RECRUITER_TITLE_RE = re.compile(
    r"\b(recruit\w*|talent\s+acquisition|talent\s+partner|sourc(er|ing)|"
    r"people\s+partner|hiring\s+(manager|lead)|head\s+of\s+talent)\b",
    re.IGNORECASE,
)

_SUFFIX_RE = re.compile(r"\s*[|\-–—]\s*linkedin\s*$", re.IGNORECASE)
_CREDENTIALS_RE = re.compile(r",?\s+\b(phd|mba|cpa|shrm-cp|shrm-scp|phr|sphr|cir)\b\.?",
                             re.IGNORECASE)


def parse_search_title(title: str, company: str) -> Optional[dict]:
    """Parse a search-result title like
    "Jane Doe - Senior Technical Recruiter - Acme | LinkedIn"
    into {"name", "first", "last", "title"}.

    Returns None when the result is not a recruiter at `company` (wrong
    company, not a recruiting title, or no usable two-part name).
    """
    if not title:
        return None
    clean = _SUFFIX_RE.sub("", title.strip())
    parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+", clean) if p.strip()]
    if len(parts) < 2:
        return None

    name = _CREDENTIALS_RE.sub("", parts[0]).strip()
    rest = " ".join(parts[1:])

    if not RECRUITER_TITLE_RE.search(rest):
        return None
    if company and _norm(company) not in _norm(rest):
        # The company must be named in the headline; otherwise this is a
        # recruiter somewhere else who merely mentions the company.
        return None

    tokens = [t for t in re.split(r"\s+", name) if t and not t.endswith(".")]
    tokens = [t for t in tokens if re.match(r"^[^\W\d_][\w'’-]*$", t, re.UNICODE)]
    if len(tokens) < 2:
        return None

    job_title = parts[1]
    if company and _norm(company) == _norm(job_title) and len(parts) > 2:
        job_title = parts[2]
    job_title = re.sub(r"\s+at\s+.*$", "", job_title, flags=re.IGNORECASE).strip()

    return {
        "name": " ".join(tokens),
        "first": tokens[0],
        "last": tokens[-1],
        "title": job_title,
    }


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"\b(inc|llc|ltd|gmbh|corp|corporation|co|company|plc|ag|sa)\b\.?", "", s,
               flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]", "", s.lower())


# ---------------------------------------------------------------------------
# Email guessing
# ---------------------------------------------------------------------------

def _ascii_lower(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s.lower())


# Hunter.io-style pattern tokens -> rendering.
_PATTERN_TOKENS = {
    "{first}": lambda f, l: f,
    "{last}": lambda f, l: l,
    "{f}": lambda f, l: f[:1],
    "{l}": lambda f, l: l[:1],
}

DEFAULT_PATTERN = "{first}.{last}"


def guess_email(first: str, last: str, domain: str, pattern: str | None = None) -> str:
    """Render an email from a pattern like "{first}.{last}" or "{f}{last}".
    Returns "" when inputs are unusable."""
    f, l = _ascii_lower(first), _ascii_lower(last)
    domain = (domain or "").strip().lower().removeprefix("www.")
    if not f or not l or not domain or "." not in domain:
        return ""
    local = pattern or DEFAULT_PATTERN
    for tok, fn in _PATTERN_TOKENS.items():
        local = local.replace(tok, fn(f, l))
    if "{" in local or not re.match(r"^[a-z0-9._-]+$", local):
        return ""
    return f"{local}@{domain}"


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.IGNORECASE)


def is_valid_email(addr: str) -> bool:
    return bool(addr) and bool(EMAIL_RE.match(addr.strip()))


def domain_from_url(url: str) -> str:
    m = re.match(r"^(?:https?://)?(?:www\.)?([^/:?#]+)", (url or "").strip(), re.IGNORECASE)
    return m.group(1).lower() if m else ""


# Domains that are never a company's own website.
NON_COMPANY_DOMAINS = {
    "linkedin.com", "glassdoor.com", "indeed.com", "wikipedia.org", "crunchbase.com",
    "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
    "bloomberg.com", "zoominfo.com", "builtin.com", "lever.co", "greenhouse.io",
    "workday.com", "myworkdayjobs.com", "ashbyhq.com", "wellfound.com", "ycombinator.com",
    "comparably.com", "levels.fyi", "rocketreach.co", "apollo.io", "pitchbook.com",
}


def is_company_domain(domain: str) -> bool:
    d = (domain or "").lower()
    return bool(d) and not any(d == n or d.endswith("." + n) for n in NON_COMPANY_DOMAINS)


# ---------------------------------------------------------------------------
# Follow-up timer
# ---------------------------------------------------------------------------

def parse_followup_days(raw: str | None) -> list[int]:
    """"5,7" -> [5, 7]: follow-up 1 goes 5 days after the first email, follow-up
    2 goes 7 days after follow-up 1. Empty/invalid -> no follow-ups."""
    out: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            out.append(int(part))
    return out


def roll_to_weekday(dt: datetime) -> datetime:
    """Push Saturday/Sunday to Monday, keeping the time of day."""
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt


def next_send_at(sent_at: datetime, emails_sent: int, followup_days: list[int]) -> Optional[datetime]:
    """When the next email in the sequence is due, or None when the sequence
    is finished. `emails_sent` counts the initial email (1 after the first send)."""
    idx = emails_sent - 1  # follow-up index that comes next
    if idx < 0 or idx >= len(followup_days):
        return None
    return roll_to_weekday(sent_at + timedelta(days=followup_days[idx]))


# ---------------------------------------------------------------------------
# Gmail message building
# ---------------------------------------------------------------------------

def build_raw_message(*, to: str, subject: str, body: str, sender: str = "",
                      sender_name: str = "", in_reply_to: str = "",
                      references: str = "", domain_hint: str = "") -> dict:
    """Build the base64url RFC 822 message for Gmail's users.messages.send.

    For a follow-up pass `in_reply_to` (the RFC Message-ID of the previous
    email) so Gmail and the recipient's client keep it in the same thread.
    Returns {"raw": ..., "message_id": ...}.
    """
    msg = EmailMessage()
    msg["To"] = to
    if sender:
        msg["From"] = f"{sender_name} <{sender}>" if sender_name else sender
    msg["Subject"] = subject
    mid = make_msgid(domain=(domain_hint or (sender.split("@")[-1] if "@" in sender else None)))
    msg["Message-ID"] = mid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip() if references else in_reply_to
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")
    return {"raw": raw, "message_id": mid}


def reply_subject(subject: str) -> str:
    s = (subject or "").strip()
    return s if re.match(r"^re:", s, re.IGNORECASE) else f"Re: {s}"


# ---------------------------------------------------------------------------
# Reading a Gmail thread
# ---------------------------------------------------------------------------

_BOUNCE_FROM_RE = re.compile(r"mailer-daemon|postmaster|mail delivery (subsystem|system)",
                             re.IGNORECASE)
_AUTO_REPLY_SUBJ_RE = re.compile(r"\b(out of (the )?office|automatic reply|auto.?reply|"
                                 r"away from (the )?office|on leave)\b", re.IGNORECASE)


def _headers(msg: dict) -> dict[str, str]:
    hs = (msg.get("payload") or {}).get("headers") or []
    return {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in hs}


def classify_thread(thread: dict, *, own_addresses: Iterable[str],
                    sent_message_ids: Iterable[str]) -> dict:
    """Decide what happened in a Gmail thread we started.

    `thread` is the JSON from users.threads.get (format=metadata). Returns
    {"outcome": "replied"|"bounced"|"auto_reply"|"none", "at": epoch_ms|None,
     "from": str}. A bounce wins over everything; an out-of-office auto reply
    does not stop the sequence.
    """
    own = {a.strip().lower() for a in own_addresses if a}
    ours = set(sent_message_ids or [])
    result: dict[str, Any] = {"outcome": "none", "at": None, "from": ""}
    for m in thread.get("messages") or []:
        if m.get("id") in ours:
            continue
        h = _headers(m)
        frm = h.get("from", "")
        frm_l = frm.lower()
        if any(a and a in frm_l for a in own):
            continue  # something else we sent (e.g. manual follow-up)
        if "DRAFT" in (m.get("labelIds") or []):
            continue
        at = int(m.get("internalDate") or 0) or None
        if _BOUNCE_FROM_RE.search(frm):
            return {"outcome": "bounced", "at": at, "from": frm}
        if _AUTO_REPLY_SUBJ_RE.search(h.get("subject", "")) or h.get("auto-submitted", "no") not in ("", "no"):
            if result["outcome"] == "none":
                result = {"outcome": "auto_reply", "at": at, "from": frm}
            continue
        result = {"outcome": "replied", "at": at, "from": frm}
    return result


# ---------------------------------------------------------------------------
# Draft checks (flag, never block)
# ---------------------------------------------------------------------------

_WORD_LIMITS = {"body": (60, 140), "followup_1": (30, 85), "followup_2": (20, 65)}
_OPEN_LEAK_RE = re.compile(r"\b(OPEN|TODO|YOUR_[A-Z_]+|DRAFT)\b")
_FILLER_RE = re.compile(r"hope (this|you).{0,20}(finds|well)|i am writing to", re.IGNORECASE)


def word_count(text: str) -> int:
    return len(re.findall(r"[\w'’-]+", text or ""))


def lint_draft(d: dict, *, banned: Iterable[str] = (), signature: str = "") -> list[str]:
    """Return human-readable warnings for a drafted sequence. An empty list
    means nothing looked off. Warnings are shown in the review screen and stop
    auto-approval; they never block a human from approving."""
    out: list[str] = []
    if len(d.get("subject", "")) > 60:
        out.append("subject is over 60 characters")
    if "!" in d.get("subject", ""):
        out.append("subject has an exclamation mark")
    for key, (lo, hi) in _WORD_LIMITS.items():
        text = d.get(key, "") or ""
        if not text.strip():
            continue
        body = text.split(signature.splitlines()[0])[0] if signature else text
        n = word_count(body)
        if n < lo or n > hi:
            out.append(f"{key.replace('_', ' ')} is {n} words")
    whole = " ".join(str(d.get(k, "")) for k in ("subject", "body", "followup_1", "followup_2"))
    if "\u2014" in whole:
        out.append("contains an em dash")
    low = whole.lower()
    for b in banned:
        if b and re.search(r"\b" + re.escape(str(b).lower()) + r"\b", low):
            out.append(f"uses the banned phrase '{b}'")
    m = _OPEN_LEAK_RE.search(whole)
    if m:
        out.append(f"contains placeholder text '{m.group(0)}'")
    if _FILLER_RE.search(whole):
        out.append("uses a stock opening line")
    return out
