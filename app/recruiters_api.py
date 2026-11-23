"""Job-seeker recruiter outreach endpoints.

  POST /recruiters/run                 find recruiters + draft emails (subprocess)
  /recruiters/api/*                    review UI + the n8n sender's calls

The n8n workflow (n8n/workflow-recruiter-outreach.json) owns the Gmail
credential. This service never holds Gmail tokens: it hands n8n ready-to-send
RFC 822 messages from the outbox, and n8n reports back what Gmail did.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from typing import Any

from fastapi import APIRouter, HTTPException, Path as FPath, Query
from pydantic import BaseModel, Field

from .config import PIPELINE_PATH

import profile_config  # noqa: E402  (importable once config sets sys.path)
import recruiter_repo  # noqa: E402
from recruiter_logic import (build_raw_message, classify_thread,  # noqa: E402
                             is_valid_email, parse_followup_days, reply_subject)

log = logging.getLogger("jobpipeline.recruiters")

SCRIPT = PIPELINE_PATH / "recruiter_outreach.py"
_RUN_LOCK = threading.Lock()

FOLLOWUP_DAYS = parse_followup_days(os.environ.get("FOLLOWUP_DAYS", "5,7"))
DAILY_SEND_LIMIT = int(os.environ.get("DAILY_SEND_LIMIT", "15"))
REPLY_WINDOW_DAYS = int(os.environ.get("REPLY_WINDOW_DAYS", "30"))


class RunInProgress(Exception):
    pass


def run(*, limit: int | None, find_only: bool, draft_only: bool) -> dict[str, Any]:
    if not _RUN_LOCK.acquire(blocking=False):
        raise RunInProgress("A recruiter run is already active")
    try:
        cmd = ["python", str(SCRIPT), "--json"]
        if limit is not None:
            cmd += ["--limit", str(limit)]
        if find_only:
            cmd.append("--find-only")
        if draft_only:
            cmd.append("--draft-only")
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=3300,
                                 cwd=str(PIPELINE_PATH))
        except subprocess.TimeoutExpired:
            return {"error": "timeout"}
        if res.returncode != 0:
            log.error("recruiter_outreach failed rc=%d: %s", res.returncode, res.stderr[:1000])
            return {"error": "nonzero_exit", "rc": res.returncode, "stderr": res.stderr[:2000]}
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            return {"error": "bad_json", "stdout": res.stdout[:2000]}
    finally:
        _RUN_LOCK.release()


def _sender() -> tuple[str, str]:
    cand = profile_config.candidate(profile_config.load_profile())
    email = os.environ.get("OUTREACH_FROM_EMAIL", "").strip() or str(cand.get("email", ""))
    return email, str(cand.get("name", ""))


def _message_for(c: dict) -> dict | None:
    """Build the next email in a contact's sequence, or None if there is none."""
    step = int(c["emails_sent"])
    texts = [c["body"], c["followup_1"], c["followup_2"]]
    if step >= len(texts) or not (texts[step] or "").strip():
        return None
    sender, sender_name = _sender()
    rfc_ids = list(c.get("rfc_message_ids") or [])
    built = build_raw_message(
        to=c["email"],
        subject=c["subject"] if step == 0 else reply_subject(c["subject"]),
        body=texts[step],
        sender=sender, sender_name=sender_name,
        in_reply_to=rfc_ids[-1] if (step > 0 and rfc_ids) else "",
        references=" ".join(rfc_ids[:-1]) if step > 0 else "",
    )
    return {
        "contact_id": c["contact_id"],
        "to": c["email"],
        "name": c["name"],
        "company": c["company"],
        "job_title": c["job_title"],
        "step": step,                       # 0 = first email, 1-2 = follow-ups
        "thread_id": c["gmail_thread_id"] if step > 0 else "",
        "raw": built["raw"],
        "message_id": built["message_id"],
    }


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/recruiters/api", tags=["recruiters"])


class ContactPatch(BaseModel):
    name:       str | None = Field(None, max_length=200)
    first_name: str | None = Field(None, max_length=100)
    title:      str | None = Field(None, max_length=300)
    email:      str | None = Field(None, max_length=320)
    subject:    str | None = Field(None, max_length=200)
    body:       str | None = Field(None, max_length=5000)
    followup_1: str | None = Field(None, max_length=5000)
    followup_2: str | None = Field(None, max_length=5000)
    status:     str | None = Field(None)


class SentReport(BaseModel):
    gmail_message_id: str = Field(..., min_length=1, max_length=200)
    gmail_thread_id:  str = Field("", max_length=200)
    rfc_message_id:   str = Field("", max_length=500)


class FailureReport(BaseModel):
    error: str = Field("send failed", max_length=2000)


class ThreadReport(BaseModel):
    thread: dict


def _cid(contact_id: int = FPath(..., ge=1)) -> int:
    return contact_id


def _or_404(row: dict | None, contact_id: int) -> dict:
    if row is None:
        raise HTTPException(status_code=404, detail={"error": "not_found", "contact_id": contact_id})
    return row


@router.get("/contacts")
def list_contacts(status_: str = Query("all", alias="status"),
                  limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    return recruiter_repo.list_contacts(status=status_, limit=limit)


@router.get("/contacts/{contact_id}")
def get_contact(contact_id: int = FPath(..., ge=1)) -> dict:
    return _or_404(recruiter_repo.get_contact(contact_id), contact_id)


@router.patch("/contacts/{contact_id}")
def patch_contact(body: ContactPatch, contact_id: int = FPath(..., ge=1)) -> dict:
    data = body.model_dump(exclude_unset=True)
    if "email" in data and data["email"] and not is_valid_email(data["email"]):
        raise HTTPException(status_code=400, detail={"error": "bad_email"})
    try:
        row = recruiter_repo.patch_contact(contact_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"error": "bad_patch", "detail": str(e)})
    return _or_404(row, contact_id)


@router.get("/stats")
def stats() -> dict:
    return {**recruiter_repo.stats(), "daily_send_limit": DAILY_SEND_LIMIT,
            "followup_days": FOLLOWUP_DAYS}


@router.post("/outbox")
def outbox() -> dict:
    """Claim every email that is due now (up to the daily limit) and return it
    ready for Gmail's users.messages.send. Claimed rows are leased for two
    hours; if n8n never reports back, they come due again after that."""
    items: list[dict] = []
    for c in recruiter_repo.claim_outbox(daily_limit=DAILY_SEND_LIMIT):
        msg = _message_for(c)
        if msg is None:
            # Sequence text ran out (e.g. follow-up deleted in the UI): finish it.
            recruiter_repo.patch_contact(c["contact_id"], {"status": "finished"})
            continue
        items.append(msg)
    log.info("outbox: %d due", len(items))
    return {"items": items, "count": len(items)}


@router.post("/contacts/{contact_id}/sent")
def report_sent(body: SentReport, contact_id: int = FPath(..., ge=1)) -> dict:
    c = _or_404(recruiter_repo.get_contact(contact_id), contact_id)
    has_followup = {1: bool(c["followup_1"].strip()), 2: bool(c["followup_2"].strip())}
    return _or_404(recruiter_repo.mark_sent(
        contact_id, gmail_message_id=body.gmail_message_id,
        gmail_thread_id=body.gmail_thread_id, rfc_message_id=body.rfc_message_id,
        followup_days=FOLLOWUP_DAYS, has_followup=has_followup), contact_id)


@router.post("/contacts/{contact_id}/send-failed")
def report_failure(body: FailureReport, contact_id: int = FPath(..., ge=1)) -> dict:
    err = body.error
    outcome = "bounced" if any(s in err.lower() for s in ("invalid to header", "invalid recipient")) \
        else "send_failed"
    return _or_404(recruiter_repo.mark_outcome(contact_id, outcome, error=err), contact_id)


@router.get("/awaiting-reply")
def awaiting_reply() -> dict:
    rows = recruiter_repo.awaiting_reply(window_days=REPLY_WINDOW_DAYS)
    return {"items": [{"contact_id": r["contact_id"], "thread_id": r["gmail_thread_id"]}
                      for r in rows], "count": len(rows)}


@router.post("/contacts/{contact_id}/thread")
def report_thread(body: ThreadReport, contact_id: int = FPath(..., ge=1)) -> dict:
    """n8n posts the Gmail thread (users.threads.get, format=metadata); this
    decides whether the recruiter replied or the address bounced."""
    c = _or_404(recruiter_repo.get_contact(contact_id), contact_id)
    sender, _ = _sender()
    verdict = classify_thread(body.thread, own_addresses=[sender],
                              sent_message_ids=c.get("gmail_message_ids") or [])
    if verdict["outcome"] in ("replied", "bounced"):
        recruiter_repo.mark_outcome(contact_id, verdict["outcome"],
                                    error=f"bounce from {verdict['from']}")
        log.info("contact %s: %s", contact_id, verdict["outcome"])
    return {"contact_id": contact_id, **verdict}
