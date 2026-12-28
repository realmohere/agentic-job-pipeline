"""End-to-end outreach flow against a real Postgres, through the HTTP API.

Skipped unless RECRUITER_PG_TESTS=1. Point PG_HOST/PG_PORT/PG_DB/PG_USER/
PG_PASSWORD at a THROWAWAY database that already has schema.sql applied;
the test deletes every row in jobs and recruiter_contacts.

    RECRUITER_PG_TESTS=1 PG_HOST=localhost PG_PORT=5432 python -m pytest tests/
"""
import base64
import email
import os

import pytest

if os.environ.get("RECRUITER_PG_TESTS") != "1":
    pytest.skip("set RECRUITER_PG_TESTS=1 to run Postgres tests", allow_module_level=True)

os.environ["API_BEARER_TOKEN"] = "test-token"
os.environ["FOLLOWUP_DAYS"] = "5,7"
os.environ["DAILY_SEND_LIMIT"] = "3"
os.environ["OUTREACH_FROM_EMAIL"] = "me@example.com"

from fastapi.testclient import TestClient  # noqa: E402

import recruiter_outreach  # noqa: E402
import recruiter_repo  # noqa: E402
import seen_jobs_db  # noqa: E402
from app.main import app  # noqa: E402

H = {"Authorization": "Bearer test-token"}
client = TestClient(app)


def sql(q, params=()):
    with seen_jobs_db._conn() as c, c.cursor() as cur:
        cur.execute(q, params)
        return cur.fetchall() if cur.description else None


@pytest.fixture(autouse=True)
def clean():
    sql("DELETE FROM recruiter_sends")
    sql("DELETE FROM recruiter_contacts")
    sql("DELETE FROM jobs")
    yield


def add_job(job_id, company="Acme", stage="Applied"):
    sql("""INSERT INTO jobs (job_id, title, company, location, source_url, stage, stage_updated_at)
           VALUES (%s, 'Platform Engineer', %s, 'Chicago, IL', 'https://example.com/job', %s, now())""",
        (job_id, company, stage))


def fake_providers():
    hunter = {"domain": "acme.com", "pattern": "{first}.{last}", "emails": [
        {"value": "rita@acme.com", "first_name": "Rita", "last_name": "Recruit",
         "position": "Technical Recruiter", "confidence": 94},
        {"value": "cfo@acme.com", "first_name": "Carl", "last_name": "Finance",
         "position": "CFO", "confidence": 99},
    ]}
    serp = {"organic": [
        {"title": "Tom Talent - Talent Acquisition Partner - Acme | LinkedIn",
         "link": "https://www.linkedin.com/in/tomtalent"},
        {"title": "Rita Recruit - Technical Recruiter - Acme | LinkedIn",
         "link": "https://www.linkedin.com/in/rita"},
    ]}
    return dict(hunter_search=lambda c: hunter, hunter_find=lambda d, f, l: {},
                search=lambda q: serp)


def decode(raw):
    return email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


def draft_all():
    for c in recruiter_repo.contacts_to_draft():
        recruiter_repo.save_draft(c["contact_id"], subject="Platform Engineer application",
                                  body=f"Hi {c['first_name']}, first", followup_1="nudge",
                                  followup_2="last note", approve=False)


def test_find_respects_applied_and_dedups():
    add_job("j1")
    add_job("j2", company="Globex", stage="")      # not applied -> ignored
    jobs = recruiter_repo.jobs_needing_recruiters()
    assert [j["job_id"] for j in jobs] == ["j1"]

    contacts = recruiter_outreach.find_for_job(jobs[0], **fake_providers(), per_job=2)
    assert [c["name"] for c in contacts] == ["Rita Recruit", "Tom Talent"]
    assert contacts[0]["email"] == "rita@acme.com" and contacts[0]["email_source"] == "hunter"
    assert contacts[1]["email"] == "tom.talent@acme.com" and contacts[1]["email_confidence"] == 50
    for c in contacts:
        recruiter_repo.insert_contact("j1", c)
    assert recruiter_repo.jobs_needing_recruiters() == []   # not searched twice


def test_full_sequence_reply_stops_everything():
    add_job("j1")
    for c in recruiter_outreach.find_for_job(recruiter_repo.jobs_needing_recruiters()[0],
                                             **fake_providers(), per_job=2):
        recruiter_repo.insert_contact("j1", c)
    draft_all()

    # Nothing goes out until approved.
    assert client.post("/recruiters/api/outbox", headers=H).json()["count"] == 0
    rows = client.get("/recruiters/api/contacts?status=drafted", headers=H).json()
    assert len(rows) == 2
    rita = next(r for r in rows if r["name"] == "Rita Recruit")
    tom = next(r for r in rows if r["name"] == "Tom Talent")
    for r in (rita, tom):
        resp = client.patch(f"/recruiters/api/contacts/{r['contact_id']}", headers=H,
                            json={"status": "approved"})
        assert resp.status_code == 200, resp.text

    box = client.post("/recruiters/api/outbox", headers=H).json()
    assert box["count"] == 2 and all(i["step"] == 0 and i["thread_id"] == "" for i in box["items"])
    # Leased: a second run right away returns nothing (no double send).
    assert client.post("/recruiters/api/outbox", headers=H).json()["count"] == 0

    item = next(i for i in box["items"] if i["contact_id"] == rita["contact_id"])
    msg = decode(item["raw"])
    assert msg["To"] == "rita@acme.com" and msg["Subject"] == "Platform Engineer application"
    r = client.post(f"/recruiters/api/contacts/{rita['contact_id']}/sent", headers=H,
                    json={"gmail_message_id": "g1", "gmail_thread_id": "t1",
                          "rfc_message_id": "<rfc1@mail.gmail.com>"}).json()
    assert r["status"] == "sent" and r["emails_sent"] == 1 and r["next_send_at"] is not None
    client.post(f"/recruiters/api/contacts/{tom['contact_id']}/sent", headers=H,
                json={"gmail_message_id": "g2", "gmail_thread_id": "t2", "rfc_message_id": "<rfc2@x>"})

    # Timer fires: follow-up 1 goes into the same thread.
    sql("UPDATE recruiter_contacts SET next_send_at = now() - interval '1 minute' WHERE contact_id = %s",
        (rita["contact_id"],))
    box = client.post("/recruiters/api/outbox", headers=H).json()
    assert box["count"] == 1
    fu = box["items"][0]
    assert fu["step"] == 1 and fu["thread_id"] == "t1"
    m = decode(fu["raw"])
    assert m["Subject"] == "Re: Platform Engineer application"
    assert m["In-Reply-To"] == "<rfc1@mail.gmail.com>"
    assert m.get_payload().strip() == "nudge"
    client.post(f"/recruiters/api/contacts/{rita['contact_id']}/sent", headers=H,
                json={"gmail_message_id": "g3", "gmail_thread_id": "t1", "rfc_message_id": "<rfc3@x>"})

    # Daily limit is 3 and three emails went out today.
    sql("UPDATE recruiter_contacts SET next_send_at = now() - interval '1 minute'")
    assert client.post("/recruiters/api/outbox", headers=H).json()["count"] == 0
    assert client.get("/recruiters/api/stats", headers=H).json()["sent_today"] == 3

    # Reply check: Rita answered.
    awaiting = client.get("/recruiters/api/awaiting-reply", headers=H).json()
    assert {i["thread_id"] for i in awaiting["items"]} == {"t1", "t2"}
    thread = {"messages": [
        {"id": "g1", "internalDate": "1", "payload": {"headers": [{"name": "From", "value": "me@example.com"}]}},
        {"id": "g3", "internalDate": "2", "payload": {"headers": [{"name": "From", "value": "me@example.com"}]}},
        {"id": "x9", "internalDate": "3", "payload": {"headers": [
            {"name": "From", "value": "Rita <rita@acme.com>"}, {"name": "Subject", "value": "Re: Platform"}]}},
    ]}
    v = client.post(f"/recruiters/api/contacts/{rita['contact_id']}/thread", headers=H,
                    json={"thread": thread}).json()
    assert v["outcome"] == "replied"

    rita_row = recruiter_repo.get_contact(rita["contact_id"])
    tom_row = recruiter_repo.get_contact(tom["contact_id"])
    assert rita_row["status"] == "replied" and rita_row["next_send_at"] is None
    assert tom_row["status"] == "finished" and tom_row["next_send_at"] is None
    assert sql("SELECT stage FROM jobs WHERE job_id = 'j1'")[0][0] == "Heard Back"

    # Never email a recruiter who replied again, even for a new job.
    add_job("j9")
    recruiter_repo.insert_contact("j9", {"name": "Rita Recruit", "first": "Rita",
                                         "email": "RITA@acme.com", "email_confidence": 100})
    draft_all()
    cid = recruiter_repo.list_contacts(status="drafted")[0]["contact_id"]
    sql("UPDATE recruiter_contacts SET status = 'approved', next_send_at = now() WHERE contact_id = %s", (cid,))
    sql("UPDATE recruiter_sends SET sent_at = now() - interval '2 days'")  # free the daily budget
    assert client.post("/recruiters/api/outbox", headers=H).json()["count"] == 0
    assert recruiter_repo.get_contact(cid)["status"] == "skipped"


def test_bounce_and_manual_contact_and_guards():
    add_job("j1")
    cid = recruiter_repo.insert_contact("j1", {"name": "Guess Person", "first": "Guess",
                                               "email": "guess@acme.com", "email_confidence": 25})
    # Cannot approve before there is a draft.
    r = client.patch(f"/recruiters/api/contacts/{cid}", headers=H, json={"status": "approved"})
    assert r.status_code == 400
    assert client.patch(f"/recruiters/api/contacts/{cid}", headers=H,
                        json={"email": "not-an-email"}).status_code == 400
    draft_all()
    client.patch(f"/recruiters/api/contacts/{cid}", headers=H, json={"status": "approved"})
    item = client.post("/recruiters/api/outbox", headers=H).json()["items"][0]
    client.post(f"/recruiters/api/contacts/{cid}/sent", headers=H,
                json={"gmail_message_id": "g1", "gmail_thread_id": "t1"})
    bounce = {"messages": [{"id": "b1", "internalDate": "9", "payload": {"headers": [
        {"name": "From", "value": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"}]}}]}
    v = client.post(f"/recruiters/api/contacts/{cid}/thread", headers=H, json={"thread": bounce}).json()
    assert v["outcome"] == "bounced" and item["to"] == "guess@acme.com"
    assert recruiter_repo.get_contact(cid)["status"] == "bounced"

    # A job where nobody was found gets a placeholder; adding an email by hand
    # sends it back to the drafter.
    add_job("j2", company="Globex")
    recruiter_repo.add_placeholder("j2", "Globex", "none found")
    pid = recruiter_repo.list_contacts(status="skipped")[0]["contact_id"]
    row = client.patch(f"/recruiters/api/contacts/{pid}", headers=H,
                       json={"name": "Gina Hire", "first_name": "Gina", "email": "gina@globex.com"}).json()
    assert row["status"] == "found" and row["email_source"] == "manual"
    assert [c["contact_id"] for c in recruiter_repo.contacts_to_draft()] == [pid]

    # Auth is enforced.
    assert client.get("/recruiters/api/contacts").status_code == 401
