"""recruiter_repo.py - Postgres data access for job-seeker recruiter outreach.

System of record is the `recruiter_contacts` table (see schema.sql). One row is
one recruiter we may email about one job. The row carries the whole sequence:
the first email, up to two follow-ups, the Gmail thread, and the follow-up
timer (`next_send_at`).

Status flow:
    found -> drafted -> approved -> sent -> replied | bounced
    skipped / opted_out / finished stop the sequence at any point.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

import psycopg2.extras

import seen_jobs_db as _db
from recruiter_logic import next_send_at

STATUS_VALUES = {"found", "drafted", "approved", "sent", "replied", "bounced",
                 "skipped", "opted_out", "finished"}
# Statuses a human may set from the UI / API.
PATCHABLE_STATUS = {"drafted", "approved", "skipped", "opted_out", "finished"}
# Any of these on ANY row for an address means: never email it again.
DO_NOT_CONTACT = ("replied", "bounced", "opted_out")

_COLS = (
    "c.contact_id, c.job_id, c.company, c.company_domain, c.name, c.first_name, "
    "c.title, c.profile_url, c.email, c.email_source, c.email_confidence, c.status, "
    "c.subject, c.body, c.followup_1, c.followup_2, c.emails_sent, c.last_sent_at, "
    "c.next_send_at, c.gmail_thread_id, c.gmail_message_ids, c.rfc_message_ids, "
    "c.replied_at, c.last_error, c.created_at, "
    "j.title AS job_title, j.source_url AS job_url, j.stage AS job_stage"
)


def _cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _rows(sql: str, params: tuple | list = ()) -> list[dict]:
    with _db._conn() as c, _cursor(c) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def _one(sql: str, params: tuple | list = ()) -> Optional[dict]:
    rows = _rows(sql, params)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------

def jobs_needing_recruiters(*, trigger: str = "applied", max_age_days: int = 21,
                            limit: int = 10) -> list[dict]:
    """Jobs that should get recruiter outreach and have no contacts yet.

    trigger:
      applied   (default) jobs you marked Applied (status or funnel stage)
      top_tier  also Top Tier jobs you have not applied to yet
    """
    cond = "(j.status = 'Applied' OR j.stage = 'Applied')"
    if trigger == "top_tier":
        cond = f"({cond} OR j.tier = 'Top Tier')"
    sql = f"""
        SELECT j.job_id, j.title, j.company, j.location, j.source_url
          FROM jobs j
         WHERE {cond}
           AND j.company <> ''
           AND COALESCE(j.stage_updated_at, j.updated_at) > now() - (%s || ' days')::interval
           AND NOT EXISTS (SELECT 1 FROM recruiter_contacts c WHERE c.job_id = j.job_id)
         ORDER BY COALESCE(j.stage_updated_at, j.updated_at) DESC
         LIMIT %s"""
    return _rows(sql, (str(int(max_age_days)), int(limit)))


def add_placeholder(job_id: str, company: str, note: str) -> None:
    """Record that we searched and found nobody, so the job is not re-searched
    every day. Shows in the UI as a skipped row you can fill in by hand."""
    with _db._conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO recruiter_contacts (job_id, company, status, last_error)
               VALUES (%s, %s, 'skipped', %s)""",
            (job_id, company, note[:500]))


def insert_contact(job_id: str, contact: dict) -> Optional[int]:
    sql = """
        INSERT INTO recruiter_contacts
            (job_id, company, company_domain, name, first_name, title, profile_url,
             email, email_source, email_confidence, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING contact_id"""
    with _db._conn() as c, c.cursor() as cur:
        cur.execute(sql, (
            job_id, contact.get("company", ""), contact.get("company_domain", ""),
            contact.get("name", ""), contact.get("first", ""), contact.get("title", ""),
            contact.get("profile_url", ""), contact.get("email", ""),
            contact.get("email_source", ""), int(contact.get("email_confidence") or 0),
            "found",
        ))
        row = cur.fetchone()
        return row[0] if row else None


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

def contacts_to_draft(limit: int = 20) -> list[dict]:
    sql = f"""
        SELECT {_COLS}, j.description AS job_description, j.location AS job_location
          FROM recruiter_contacts c JOIN jobs j ON j.job_id = c.job_id
         WHERE c.status = 'found' AND c.email <> ''
         ORDER BY c.created_at
         LIMIT %s"""
    return _rows(sql, (int(limit),))


def save_draft(contact_id: int, *, subject: str, body: str, followup_1: str,
               followup_2: str, approve: bool) -> None:
    with _db._conn() as c, c.cursor() as cur:
        cur.execute(
            """UPDATE recruiter_contacts
                  SET subject = %s, body = %s, followup_1 = %s, followup_2 = %s,
                      status = %s, next_send_at = CASE WHEN %s THEN now() ELSE NULL END,
                      last_error = ''
                WHERE contact_id = %s AND status = 'found'""",
            (subject, body, followup_1, followup_2,
             "approved" if approve else "drafted", approve, contact_id))


def record_error(contact_id: int, error: str) -> None:
    with _db._conn() as c, c.cursor() as cur:
        cur.execute("UPDATE recruiter_contacts SET last_error = %s WHERE contact_id = %s",
                    (error[:500], contact_id))


# ---------------------------------------------------------------------------
# UI / API reads and edits
# ---------------------------------------------------------------------------

def list_contacts(*, status: str = "all", limit: int = 200) -> list[dict]:
    where, params = "", []
    if status and status != "all":
        where = "WHERE c.status = %s"
        params.append(status)
    params.append(int(limit))
    return _rows(f"""SELECT {_COLS} FROM recruiter_contacts c JOIN jobs j ON j.job_id = c.job_id
                     {where} ORDER BY c.created_at DESC LIMIT %s""", params)


def get_contact(contact_id: int) -> Optional[dict]:
    return _one(f"""SELECT {_COLS} FROM recruiter_contacts c JOIN jobs j ON j.job_id = c.job_id
                    WHERE c.contact_id = %s""", (contact_id,))


_TEXT_FIELDS = {"name", "first_name", "title", "subject", "body", "followup_1", "followup_2"}


def patch_contact(contact_id: int, data: dict) -> Optional[dict]:
    current = get_contact(contact_id)
    if current is None:
        return None
    sets: list[str] = []
    params: list[Any] = []
    for key, value in data.items():
        if key in _TEXT_FIELDS:
            sets.append(f"{key} = %s")
            params.append(str(value))
        elif key == "email":
            if str(value).strip().lower() == (current["email"] or "").lower():
                continue  # unchanged: keep the original source and confidence
            sets += ["email = %s", "email_source = 'manual'", "email_confidence = 100"]
            params.append(str(value).strip())
            # A hand-entered address on an undrafted row sends it back to the
            # drafter on the next run.
            if (str(value).strip() and "status" not in data and not current["body"]
                    and current["status"] in ("found", "skipped")):
                sets += ["status = 'found'", "last_error = ''"]
        elif key == "status":
            if value not in PATCHABLE_STATUS:
                raise ValueError(f"bad_status:{value}")
            sets.append("status = %s")
            params.append(value)
            if value == "approved":
                if not (data.get("email") or current["email"]):
                    raise ValueError("no_email")
                if not (data.get("body") or current["body"]):
                    raise ValueError("no_draft")
                if current["emails_sent"] == 0:
                    sets.append("next_send_at = now()")
            elif value in ("skipped", "opted_out", "finished"):
                sets.append("next_send_at = NULL")
        else:
            raise ValueError(f"unknown_field:{key}")
    if not sets:
        return current
    params.append(contact_id)
    with _db._conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE recruiter_contacts SET {', '.join(sets)} WHERE contact_id = %s", params)
    return get_contact(contact_id)


# ---------------------------------------------------------------------------
# Sending (called by the n8n workflow)
# ---------------------------------------------------------------------------

def sent_today() -> int:
    row = _one("""SELECT count(*) AS n FROM recruiter_sends
                  WHERE sent_at >= date_trunc('day', now())""")
    return int(row["n"]) if row else 0


def claim_outbox(*, daily_limit: int, lease_minutes: int = 120,
                 recontact_days: int = 30) -> list[dict]:
    """Return emails that are due now and lease them for `lease_minutes`, so a
    failed run retries later and two overlapping runs never double-send.

    Guards applied here (rows that trip one are stopped, not just skipped):
      * the address replied, bounced, or opted out on ANY job -> stop
      * a first email to an address already emailed in the last
        `recontact_days` days about another job -> skip
    """
    budget = max(0, daily_limit - sent_today())
    if budget == 0:
        return []
    with _db._conn() as c, _cursor(c) as cur:
        cur.execute(f"""
            UPDATE recruiter_contacts c
               SET status = 'skipped', next_send_at = NULL,
                   last_error = 'address already replied, bounced or opted out'
             WHERE c.status IN ('approved', 'sent') AND c.next_send_at IS NOT NULL
               AND EXISTS (SELECT 1 FROM recruiter_contacts o
                            WHERE lower(o.email) = lower(c.email) AND o.contact_id <> c.contact_id
                              AND o.status IN {DO_NOT_CONTACT})""")
        cur.execute("""
            UPDATE recruiter_contacts c
               SET status = 'skipped', next_send_at = NULL,
                   last_error = 'already emailed this recruiter recently about another job'
             WHERE c.status = 'approved' AND c.emails_sent = 0
               AND EXISTS (SELECT 1 FROM recruiter_contacts o
                            WHERE lower(o.email) = lower(c.email) AND o.contact_id <> c.contact_id
                              AND o.last_sent_at > now() - (%s || ' days')::interval)""",
                    (str(int(recontact_days)),))
        cur.execute(f"""
            WITH due AS (
                SELECT contact_id FROM recruiter_contacts
                 WHERE status IN ('approved', 'sent') AND email <> ''
                   AND next_send_at IS NOT NULL AND next_send_at <= now()
                 ORDER BY emails_sent, next_send_at
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED)
            UPDATE recruiter_contacts c
               SET next_send_at = now() + (%s || ' minutes')::interval
              FROM due WHERE c.contact_id = due.contact_id
            RETURNING c.contact_id""", (budget, str(int(lease_minutes))))
        ids = [r["contact_id"] for r in cur.fetchall()]
    if not ids:
        return []
    return _rows(f"""SELECT {_COLS} FROM recruiter_contacts c JOIN jobs j ON j.job_id = c.job_id
                     WHERE c.contact_id = ANY(%s) ORDER BY c.emails_sent, c.contact_id""", (ids,))


def mark_sent(contact_id: int, *, gmail_message_id: str, gmail_thread_id: str,
              rfc_message_id: str, followup_days: list[int],
              has_followup: dict[int, bool]) -> Optional[dict]:
    """Record a send and arm the follow-up timer.

    `has_followup` maps follow-up number (1, 2) to whether that follow-up has
    text; an empty follow-up ends the sequence early.
    """
    current = get_contact(contact_id)
    if current is None:
        return None
    now = datetime.now(timezone.utc)
    sent = current["emails_sent"] + 1
    nxt = next_send_at(now, sent, followup_days)
    if nxt is not None and not has_followup.get(sent, False):
        nxt = None
    with _db._conn() as c, c.cursor() as cur:
        cur.execute(
            """UPDATE recruiter_contacts
                  SET emails_sent = %s, last_sent_at = %s, next_send_at = %s, status = 'sent',
                      gmail_thread_id = COALESCE(NULLIF(%s, ''), gmail_thread_id),
                      gmail_message_ids = array_append(gmail_message_ids, %s),
                      rfc_message_ids = CASE WHEN %s = '' THEN rfc_message_ids
                                             ELSE array_append(rfc_message_ids, %s) END,
                      last_error = ''
                WHERE contact_id = %s""",
            (sent, now, nxt, gmail_thread_id, gmail_message_id,
             rfc_message_id, rfc_message_id, contact_id))
        cur.execute("""INSERT INTO recruiter_sends (contact_id, step, gmail_message_id, sent_at)
                       VALUES (%s, %s, %s, %s)""", (contact_id, sent - 1, gmail_message_id, now))
    return get_contact(contact_id)


def awaiting_reply(*, window_days: int = 30) -> list[dict]:
    return _rows(f"""SELECT {_COLS} FROM recruiter_contacts c JOIN jobs j ON j.job_id = c.job_id
                     WHERE c.status = 'sent' AND c.gmail_thread_id <> ''
                       AND c.last_sent_at > now() - (%s || ' days')::interval
                     ORDER BY c.last_sent_at""", (str(int(window_days)),))


def mark_outcome(contact_id: int, outcome: str, *, error: str = "") -> Optional[dict]:
    """Apply a thread check. A reply stops this contact's follow-ups, stops the
    other recruiters' follow-ups for the same job, and moves the job's funnel
    stage from Applied to Heard Back. A bounce stops this contact only."""
    current = get_contact(contact_id)
    if current is None:
        return None
    with _db._conn() as c, c.cursor() as cur:
        if outcome == "replied":
            cur.execute("""UPDATE recruiter_contacts SET status = 'replied', replied_at = now(),
                                  next_send_at = NULL WHERE contact_id = %s""", (contact_id,))
            cur.execute("""UPDATE recruiter_contacts
                              SET next_send_at = NULL,
                                  status = CASE WHEN status = 'sent' THEN 'finished' ELSE 'skipped' END,
                                  last_error = 'another recruiter for this job replied'
                            WHERE job_id = %s AND contact_id <> %s
                              AND status IN ('found', 'drafted', 'approved', 'sent')""",
                        (current["job_id"], contact_id))
            cur.execute("""UPDATE jobs SET stage = 'Heard Back', stage_updated_at = now()
                            WHERE job_id = %s AND stage IN ('', 'Applied')""", (current["job_id"],))
        elif outcome == "bounced":
            cur.execute("""UPDATE recruiter_contacts SET status = 'bounced', next_send_at = NULL,
                                  last_error = %s WHERE contact_id = %s""",
                        (error or "email bounced", contact_id))
        elif outcome == "send_failed":
            cur.execute("UPDATE recruiter_contacts SET last_error = %s WHERE contact_id = %s",
                        ((error or "send failed")[:500], contact_id))
        else:
            raise ValueError(f"bad_outcome:{outcome}")
    return get_contact(contact_id)


def stats() -> dict:
    rows = _rows("SELECT status, count(*) AS n FROM recruiter_contacts GROUP BY status")
    by = {r["status"]: int(r["n"]) for r in rows}
    return {"by_status": by, "sent_today": sent_today(),
            "total": sum(by.values())}
