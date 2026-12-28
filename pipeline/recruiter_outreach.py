"""recruiter_outreach.py - find recruiters for jobs you applied to and draft
a short email sequence to each one.

Two legs, both run by default:

  find   For each job marked Applied (no contacts yet), look up up to
         RECRUITERS_PER_JOB recruiters at that company and a work email for
         each. Sources, in order:
           * Hunter.io (if HUNTER_API_KEY is set): company domain, the
             company's email pattern, HR/recruiting emails, and verified
             email lookups.
           * Serper.dev Google search (if SERPER_API_KEY is set): public
             search results for recruiters at the company. This reads Google's
             result titles only; it never logs in to or scrapes LinkedIn.
         Without Hunter, emails are guessed from the company's pattern and
         get a low confidence score so they wait for your review.

  draft  For each found contact with an email, Claude writes a first email
         and two short follow-ups grounded only in profile/profile.md. Drafts
         wait for your approval in /recruiters/ui unless
         OUTREACH_REQUIRE_APPROVAL=false, and even then only high-confidence
         emails are auto-approved.

Nothing is sent here. Sending happens in the n8n workflow
(n8n/workflow-recruiter-outreach.json) through your Gmail account.

Usage:
    python recruiter_outreach.py [--find-only | --draft-only] [--limit N] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Callable

import requests

import profile_config
import recruiter_repo
from recruiter_logic import (DEFAULT_PATTERN, RECRUITER_TITLE_RE, domain_from_url,
                             guess_email, is_company_domain, is_valid_email,
                             lint_draft, parse_search_title)

HUNTER_API_KEY = os.environ.get("HUNTER_API_KEY", "").strip()
SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "").strip()
WRITER_MODEL = os.environ.get("WRITER_MODEL", "claude-sonnet-5")

RECRUITERS_PER_JOB = int(os.environ.get("RECRUITERS_PER_JOB", "2"))
OUTREACH_TRIGGER = os.environ.get("OUTREACH_TRIGGER", "applied")   # applied | top_tier
OUTREACH_MAX_JOB_AGE_DAYS = int(os.environ.get("OUTREACH_MAX_JOB_AGE_DAYS", "21"))
REQUIRE_APPROVAL = os.environ.get("OUTREACH_REQUIRE_APPROVAL", "true").strip().lower() != "false"
MIN_AUTO_CONFIDENCE = int(os.environ.get("OUTREACH_MIN_CONFIDENCE", "70"))

PATTERN_GUESS_CONFIDENCE = 50   # company pattern known (from Hunter), address not verified
DEFAULT_GUESS_CONFIDENCE = 25   # pattern unknown; first.last@domain is a coin flip

HTTP_TIMEOUT = 20

# Hunter returns patterns like "{first}.{last}"; keep only ones we can render.
_HUNTER_PATTERN_RE = re.compile(r"^[a-z{}._-]+$")


# ---------------------------------------------------------------------------
# Providers (thin wrappers so tests can swap them out)
# ---------------------------------------------------------------------------

def _get(url: str, params: dict) -> dict:
    r = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return r.json()


def hunter_domain_search(company: str) -> dict:
    if not HUNTER_API_KEY:
        return {}
    data = _get("https://api.hunter.io/v2/domain-search",
                {"company": company, "api_key": HUNTER_API_KEY, "limit": 10,
                 "department": "hr"}).get("data") or {}
    return data


def hunter_email_finder(domain: str, first: str, last: str) -> dict:
    if not HUNTER_API_KEY:
        return {}
    return _get("https://api.hunter.io/v2/email-finder",
                {"domain": domain, "first_name": first, "last_name": last,
                 "api_key": HUNTER_API_KEY}).get("data") or {}


def serper_search(query: str, num: int = 10) -> dict:
    if not SERPER_API_KEY:
        return {}
    r = requests.post("https://google.serper.dev/search",
                      headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                      json={"q": query, "num": num}, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Find
# ---------------------------------------------------------------------------

def resolve_domain(company: str, hunter: dict, search: Callable[[str], dict] = serper_search) -> str:
    if hunter.get("domain"):
        return str(hunter["domain"]).lower()
    res = search(f'"{company}" official website')
    site = ((res.get("knowledgeGraph") or {}).get("website")) or ""
    if site and is_company_domain(domain_from_url(site)):
        return domain_from_url(site)
    for item in res.get("organic") or []:
        d = domain_from_url(item.get("link", ""))
        if is_company_domain(d):
            return d
    return ""


def find_for_job(job: dict, *,
                 hunter_search: Callable[[str], dict] = hunter_domain_search,
                 hunter_find: Callable[[str, str, str], dict] = hunter_email_finder,
                 search: Callable[[str], dict] = serper_search,
                 per_job: int = RECRUITERS_PER_JOB) -> list[dict]:
    """Return up to `per_job` contact dicts for one job (not yet saved)."""
    company = job["company"]
    hunter = hunter_search(company) or {}
    domain = resolve_domain(company, hunter, search)
    pattern = hunter.get("pattern") or ""
    if pattern and not _HUNTER_PATTERN_RE.match(pattern):
        pattern = ""

    found: list[dict] = []
    seen_names: set[str] = set()

    # 1. Recruiting people Hunter already knows, with their real addresses.
    for e in hunter.get("emails") or []:
        position = e.get("position") or ""
        if not RECRUITER_TITLE_RE.search(position) or not is_valid_email(e.get("value", "")):
            continue
        first, last = e.get("first_name") or "", e.get("last_name") or ""
        key = f"{first} {last}".lower().strip()
        if not first or key in seen_names:
            continue
        seen_names.add(key)
        found.append({
            "company": company, "company_domain": domain,
            "name": f"{first} {last}".strip(), "first": first, "title": position,
            "profile_url": e.get("linkedin") or "",
            "email": e["value"], "email_source": "hunter",
            "email_confidence": int(e.get("confidence") or 0),
        })
        if len(found) >= per_job:
            return found

    # 2. Public Google results for recruiters at the company.
    loc = (job.get("location") or "").split(",")[0].strip()
    queries = [
        f'site:linkedin.com/in ("recruiter" OR "talent acquisition") "{company}"'
        + (f' "{loc}"' if loc and "remote" not in loc.lower() else ""),
    ]
    if loc:
        queries.append(f'site:linkedin.com/in ("recruiter" OR "talent acquisition") "{company}"')
    for q in queries:
        for item in (search(q) or {}).get("organic") or []:
            person = parse_search_title(item.get("title", ""), company)
            if not person:
                continue
            key = person["name"].lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            email, source, conf = "", "", 0
            if domain:
                hf = hunter_find(domain, person["first"], person["last"]) or {}
                if is_valid_email(hf.get("email") or ""):
                    email, source, conf = hf["email"], "hunter", int(hf.get("score") or 0)
                else:
                    email = guess_email(person["first"], person["last"], domain,
                                        pattern or DEFAULT_PATTERN)
                    source = "pattern"
                    conf = PATTERN_GUESS_CONFIDENCE if pattern else DEFAULT_GUESS_CONFIDENCE
            found.append({
                "company": company, "company_domain": domain,
                "name": person["name"], "first": person["first"], "title": person["title"],
                "profile_url": item.get("link", ""),
                "email": email, "email_source": source if email else "",
                "email_confidence": conf if email else 0,
            })
            if len(found) >= per_job:
                return found
        if found:
            break
    return found


def run_find(limit: int | None) -> dict:
    if not (HUNTER_API_KEY or SERPER_API_KEY):
        return {"jobs": 0, "contacts": 0, "error": "no_provider",
                "note": "Set HUNTER_API_KEY and/or SERPER_API_KEY to look up recruiters."}
    jobs = recruiter_repo.jobs_needing_recruiters(
        trigger=OUTREACH_TRIGGER, max_age_days=OUTREACH_MAX_JOB_AGE_DAYS, limit=limit or 10)
    added, failures, per_job = 0, [], []
    for job in jobs:
        try:
            contacts = find_for_job(job)
        except Exception as e:  # noqa: BLE001
            failures.append({"job_id": job["job_id"], "error": str(e)[:300]})
            print(f"[error] find {job['job_id']}: {e}", file=sys.stderr)
            continue
        n = 0
        for ct in contacts:
            if recruiter_repo.insert_contact(job["job_id"], ct):
                n += 1
        if n == 0:
            recruiter_repo.add_placeholder(
                job["job_id"], job["company"],
                "No recruiter found automatically. Add a name and email by hand if you have one.")
        added += n
        per_job.append({"job_id": job["job_id"], "company": job["company"],
                        "title": job["title"], "contacts": n})
    return {"jobs": len(jobs), "contacts": added, "per_job": per_job, "failures": failures}


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------

def _banned_phrases() -> list[str]:
    return [str(b) for b in
            (profile_config.style_cfg(profile_config.load_profile()).get("banned_phrases") or [])]


def _writer_system() -> str:
    profile = profile_config.load_profile()
    digest = profile_config.load_digest()
    name = profile_config.candidate(profile).get("name", "the candidate")
    banned = (profile_config.style_cfg(profile).get("banned_phrases") or [])
    signature = profile_config.contact_block(profile)
    return f"""You write short emails from {name}, a job seeker, to a recruiter at a
company where {name} has applied (or is about to apply) for a specific role.

{name}'s background (the ONLY facts you may claim about them):
{digest}

Write a three-email sequence in English. Word counts below do not include
the signature block.
1. "body": the first email, 70 to 120 words. Greet the recruiter by first name.
   Say which role {name} applied for. Give one or two concrete, relevant
   reasons they fit, taken from the background above and matched to the job
   description. Ask one easy question (for example whether they are the right
   person for this role, or whether a short call would help). No attachments
   are mentioned.
2. "followup_1": sent about a week later in the same thread, 40 to 70 words.
   A polite nudge that adds one new, specific point. Do not repeat email 1.
3. "followup_2": the last note, 30 to 50 words. Close the loop kindly and say
   you will not keep following up.

Hard rules:
- Never invent experience, numbers, employers, or credentials.
- If the background marks something as OPEN or unconfirmed, do not state it
  (no dates, no claims); follow any wording hint given next to it.
- Do not paste the background's wording verbatim; write it naturally.
- Do not give the candidate lessons, opinions or feelings the background does
  not state (no "I learned that...", "I believe..."). Stick to what they did.
- No time-of-year remarks ("I know January is busy").
- Plain, warm, confident peer voice. No "I hope this email finds you well".
- No em dashes. No exclamation marks in the subject.
- Never use: {", ".join(map(str, banned)) or "corporate buzzwords"}.
- Each email ends with this signature block, exactly:
{signature}
- Subject: under 60 characters, names the role.

Return ONLY this JSON object, no markdown, no code fence:
{{"subject": "...", "body": "...", "followup_1": "...", "followup_2": "..."}}"""


def _user_msg(c: dict) -> str:
    return (
        f"Recruiter first name: {c.get('first_name') or c.get('name') or 'there'}\n"
        f"Recruiter title: {c.get('title', '')}\n"
        f"Company: {c.get('company', '')}\n"
        f"Role applied for: {c.get('job_title', '')}\n"
        f"Location: {c.get('job_location', '')}\n"
        f"Job posting: {c.get('job_url', '')}\n"
        f"Job description:\n{(c.get('job_description') or '')[:4000]}\n"
    )


def parse_draft(text: str) -> dict:
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"no JSON object in model output: {text[:200]}")
    obj = json.loads(text[start:end + 1])
    out = {k: re.sub(r"\s*—\s*", ", ", str(obj.get(k, "")).strip())
           for k in ("subject", "body", "followup_1", "followup_2")}
    if not out["subject"] or not out["body"]:
        raise ValueError("model returned an empty subject or body")
    return out


def should_auto_approve(contact: dict) -> bool:
    return (not REQUIRE_APPROVAL) and int(contact.get("email_confidence") or 0) >= MIN_AUTO_CONFIDENCE


def run_draft(limit: int | None) -> dict:
    queue = recruiter_repo.contacts_to_draft(limit or 20)
    if not queue:
        return {"eligible": 0, "drafted": 0, "approved": 0, "failures": []}
    import anthropic  # imported here so --find-only works without the SDK key

    key = os.environ.get("ANTHROPIC_JOB_KEY") or os.environ["ANTHROPIC_API_KEY"]
    client = anthropic.Anthropic(api_key=key)
    system = _writer_system()
    signature = profile_config.contact_block(profile_config.load_profile())
    drafted, approved, failures = 0, 0, []
    for c in queue:
        try:
            msg = client.messages.create(
                model=WRITER_MODEL, max_tokens=1500, system=system,
                messages=[{"role": "user", "content": _user_msg(c)}])
            text = next((b.text for b in msg.content
                         if getattr(b, "type", "") == "text" and b.text), None)
            d = parse_draft(text or "")
            warnings = lint_draft(d, banned=_banned_phrases(), signature=signature)
            auto = should_auto_approve(c) and not warnings
            recruiter_repo.save_draft(c["contact_id"], subject=d["subject"], body=d["body"],
                                      followup_1=d["followup_1"], followup_2=d["followup_2"],
                                      approve=auto)
            if warnings:
                recruiter_repo.record_error(c["contact_id"], "check before approving: " + "; ".join(warnings))
            drafted += 1
            approved += int(auto)
        except Exception as e:  # noqa: BLE001
            recruiter_repo.record_error(c["contact_id"], f"draft failed: {e}")
            failures.append({"contact_id": c["contact_id"], "error": str(e)[:300]})
            print(f"[error] draft {c['contact_id']}: {e}", file=sys.stderr)
    return {"eligible": len(queue), "drafted": drafted, "approved": approved,
            "awaiting_approval": drafted - approved, "failures": failures,
            "model": WRITER_MODEL}


def main() -> None:
    ap = argparse.ArgumentParser(description="Find recruiters and draft outreach")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--find-only", action="store_true")
    g.add_argument("--draft-only", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    result: dict[str, Any] = {}
    if not args.draft_only:
        result["find"] = run_find(args.limit)
    if not args.find_only:
        result["draft"] = run_draft(args.limit)

    if args.json:
        print(json.dumps(result, default=str))
    else:
        f, d = result.get("find") or {}, result.get("draft") or {}
        print(f"find: {f.get('contacts', 0)} contacts for {f.get('jobs', 0)} jobs; "
              f"draft: {d.get('drafted', 0)} drafted, {d.get('approved', 0)} auto-approved")


if __name__ == "__main__":
    main()
