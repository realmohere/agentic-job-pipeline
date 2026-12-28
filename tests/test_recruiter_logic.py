"""Unit tests for the pure outreach rules (no database, no network)."""
import base64
import email
from datetime import datetime

from recruiter_logic import (build_raw_message, classify_thread, guess_email,
                             is_company_domain, next_send_at, parse_followup_days,
                             parse_search_title, reply_subject)


def test_parse_search_title_recruiter_at_company():
    p = parse_search_title("Jane Doe - Senior Technical Recruiter - Acme Corp | LinkedIn", "Acme")
    assert p == {"name": "Jane Doe", "first": "Jane", "last": "Doe",
                 "title": "Senior Technical Recruiter"}


def test_parse_search_title_at_style_and_credentials():
    p = parse_search_title("José Álvarez, SHRM-CP - Talent Acquisition Partner at Acme - LinkedIn", "Acme Inc.")
    assert p["first"] == "José" and p["last"] == "Álvarez"
    assert p["title"] == "Talent Acquisition Partner"


def test_parse_search_title_rejects_other_company_and_non_recruiters():
    assert parse_search_title("Jane Doe - Recruiter - Globex | LinkedIn", "Acme") is None
    assert parse_search_title("Jane Doe - Software Engineer - Acme | LinkedIn", "Acme") is None
    assert parse_search_title("Acme Careers | LinkedIn", "Acme") is None


def test_guess_email_patterns():
    assert guess_email("Jane", "Doe", "acme.com") == "jane.doe@acme.com"
    assert guess_email("Jane", "Doe", "www.acme.com", "{f}{last}") == "jdoe@acme.com"
    assert guess_email("José", "Ál-varez", "acme.com", "{first}") == "jose@acme.com"
    assert guess_email("Jane", "", "acme.com") == ""
    assert guess_email("Jane", "Doe", "acme.com", "{unknown}") == ""


def test_company_domain_filter():
    assert is_company_domain("acme.com")
    assert not is_company_domain("www.linkedin.com")
    assert not is_company_domain("jobs.lever.co")


def test_followup_timer_skips_weekends_and_ends():
    days = parse_followup_days("5, 7,x")
    assert days == [5, 7]
    fri = datetime(2026, 11, 20, 9, 30)            # Friday
    assert next_send_at(fri, 1, days) == datetime(2026, 11, 25, 9, 30)  # Wed
    tue = datetime(2026, 11, 24, 9, 30)
    assert next_send_at(tue, 1, days) == datetime(2026, 11, 30, 9, 30)  # Sun -> Mon
    assert next_send_at(tue, 2, days) == datetime(2026, 12, 1, 9, 30)   # +7 = Tue
    assert next_send_at(tue, 3, days) is None
    assert next_send_at(tue, 1, []) is None


def test_build_raw_message_threads_follow_up():
    out = build_raw_message(to="jane@acme.com", subject=reply_subject("Platform Engineer role"),
                            body="Hi Jane", sender="me@example.com", sender_name="Me",
                            in_reply_to="<a@x>", references="<root@x>")
    raw = base64.urlsafe_b64decode(out["raw"] + "=" * (-len(out["raw"]) % 4))
    msg = email.message_from_bytes(raw)
    assert msg["To"] == "jane@acme.com"
    assert msg["Subject"] == "Re: Platform Engineer role"
    assert msg["In-Reply-To"] == "<a@x>"
    assert msg["References"] == "<root@x> <a@x>"
    assert msg["Message-ID"] == out["message_id"]
    assert reply_subject("RE: x") == "RE: x"


def _m(mid, frm, subject="Re: role", ts=1, labels=None, extra=None):
    hs = [{"name": "From", "value": frm}, {"name": "Subject", "value": subject}] + (extra or [])
    return {"id": mid, "internalDate": str(ts), "labelIds": labels or [], "payload": {"headers": hs}}


def test_classify_thread_outcomes():
    own = ["me@example.com"]
    ours = ["m1"]
    t = {"messages": [_m("m1", "Me <me@example.com>")]}
    assert classify_thread(t, own_addresses=own, sent_message_ids=ours)["outcome"] == "none"

    t["messages"].append(_m("m2", "Jane <jane@acme.com>", ts=5))
    v = classify_thread(t, own_addresses=own, sent_message_ids=ours)
    assert v["outcome"] == "replied" and v["at"] == 5

    ooo = {"messages": [_m("m1", "me@example.com"),
                        _m("m2", "jane@acme.com", subject="Out of Office: back Monday")]}
    assert classify_thread(ooo, own_addresses=own, sent_message_ids=ours)["outcome"] == "auto_reply"

    auto = {"messages": [_m("m2", "jane@acme.com", extra=[{"name": "Auto-Submitted", "value": "auto-replied"}])]}
    assert classify_thread(auto, own_addresses=own, sent_message_ids=ours)["outcome"] == "auto_reply"

    bounce = {"messages": [_m("m1", "me@example.com"),
                           _m("m2", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>")]}
    assert classify_thread(bounce, own_addresses=own, sent_message_ids=ours)["outcome"] == "bounced"

    draft = {"messages": [_m("m3", "jane@acme.com", labels=["DRAFT"])]}
    assert classify_thread(draft, own_addresses=own, sent_message_ids=ours)["outcome"] == "none"
    assert classify_thread({}, own_addresses=own, sent_message_ids=ours)["outcome"] == "none"


def test_lint_draft_flags_problems_but_passes_clean_drafts():
    from recruiter_logic import lint_draft
    sig = "Alex Example\nChicago, IL\nalex@example.com"
    words = " ".join(["word"] * 90)
    clean = {"subject": "Platform Engineer application",
             "body": f"Hi Jane,\n\n{words}\n\n{sig}",
             "followup_1": "Hi Jane, " + " ".join(["nudge"] * 50) + "\n\n" + sig,
             "followup_2": "Hi Jane, " + " ".join(["bye"] * 35) + "\n\n" + sig}
    assert lint_draft(clean, banned=["synergy"], signature=sig) == []

    bad = dict(clean, subject="A very long subject line that keeps going and going and going!",
               body="I hope this email finds you well \u2014 synergy. YOUR_GMAIL_ADDRESS")
    w = " | ".join(lint_draft(bad, banned=["synergy"], signature=sig))
    for expected in ("over 60 characters", "exclamation", "body is", "em dash",
                     "'synergy'", "placeholder", "stock opening"):
        assert expected in w, expected
