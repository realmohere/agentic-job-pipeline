# Recruiter outreach and follow-ups (job seeker)

You apply to a job. The pipeline then:

1. **Finds recruiters** at that company (up to `RECRUITERS_PER_JOB`, default 2) and a work email for each.
2. **Drafts three emails** per recruiter with Claude: a first email naming the role and one or two reasons you fit, a follow-up, and a short closing note. Every claim comes from `profile/profile.md`; nothing is invented.
3. **Waits for your approval** at `http://localhost:8094/recruiters/ui`. You can edit the address, subject, and every email, or skip the recruiter.
4. **Sends from your Gmail** through the n8n workflow, weekdays at 9:30.
5. **Follows up on a timer**: follow-up 1 goes 5 days after the first email, follow-up 2 goes 7 days after that, in the same Gmail thread. Weekends roll to Monday.
6. **Stops when they answer.** Every 3 hours n8n reads each open thread. A reply stops the follow-ups for every recruiter on that job and moves the job's stage to *Heard Back*. A bounce stops that address. Out-of-office auto replies are ignored.

Nothing is ever sent through LinkedIn. LinkedIn's User Agreement prohibits bots and automated messaging, and accounts that use them get restricted. Recruiter lookup uses Hunter.io and ordinary Google search results only.

```
 jobs (status/stage = Applied)
        │  POST /recruiters/run          (n8n, weekdays 9:30, or the UI button)
        ▼
 recruiter_outreach.py ── find ──► Hunter.io / Serper (Google)  ──► recruiter_contacts: found
                      └─ draft ─► Claude (profile.md only)      ──► drafted
        you, at /recruiters/ui: edit + Approve                     ──► approved
        │  POST /recruiters/api/outbox   (n8n claims due emails, daily cap)
        ▼
 n8n ── Gmail API messages.send ──► POST .../sent               ──► sent, timer armed
 n8n ── Gmail API threads.get  ──► POST .../thread              ──► replied | bounced
```

## Setup

### 1. Database

New installs get the tables automatically. On an existing install, re-apply the schema (it is idempotent):

```bash
docker compose exec -T postgres psql -U pipeline -d jobpipeline < schema.sql
```

### 2. Recruiter lookup keys (`.env`)

Set at least one, then `docker compose up -d` to reload:

| Key | What it gives you | Free tier |
|---|---|---|
| `HUNTER_API_KEY` ([hunter.io](https://hunter.io/api-keys)) | The company's email domain and pattern, recruiters it already knows, and verified addresses | 25 searches / month |
| `SERPER_API_KEY` ([serper.dev](https://serper.dev)) | Google results for recruiters at the company (names and titles from public result titles) | 2,500 searches |

Both together work best: Serper finds the people, Hunter finds their real addresses. With Serper alone, addresses are guessed from the company's pattern and marked low confidence, so check them before approving or they may bounce.

Other knobs (all optional, see `.env.example`): `OUTREACH_TRIGGER`, `RECRUITERS_PER_JOB`, `OUTREACH_REQUIRE_APPROVAL`, `OUTREACH_MIN_CONFIDENCE`, `FOLLOWUP_DAYS`, `DAILY_SEND_LIMIT`, `OUTREACH_FROM_EMAIL`.

### 3. Profile

The writer signs every email with the contact block from `profile/profile.yaml` (`candidate.name`, `email`, `phone`, `links`) and grounds every claim in `profile/profile.md`. Fill both in first.

### 4. n8n workflow

1. Import `n8n/workflow-recruiter-outreach.json`.
2. Credentials:
   - **Job Pipeline API Bearer** (Header Auth, `Authorization: Bearer <API_BEARER_TOKEN>`), the same one the other workflows use.
   - **Gmail account** (Gmail OAuth2). Create it in n8n with the Google account you send from. n8n's docs: [Google OAuth2 credentials](https://docs.n8n.io/integrations/builtin/credentials/google/oauth-single-service/).
3. Open the **Config** and **Reply Config** nodes and set `apiUrl` to where the app is reachable from n8n (default `http://localhost:8094`; with n8n in Docker it is often `http://host.docker.internal:8094`). Optionally set `slackWebhookUrl` in **Reply Config** for a ping when a recruiter replies.
4. Activate the workflow.

These settings live in Config nodes rather than environment variables because n8n 2.x blocks `$env` inside nodes by default (`N8N_BLOCK_ENV_ACCESS_IN_NODE=true`). The other workflows in `n8n/` still read `$env.REVIEW_API_URL`; on n8n 2.x either set `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` or edit their URLs.

Tested on n8n 2.50 (Node 24): the workflow imports cleanly, and both legs were run end to end against this app and Postgres with a stand-in Gmail server (first email, threaded follow-up, failed send, reply detection, Slack alert).

The Gmail nodes are plain HTTP Request nodes calling the Gmail API with your Gmail credential, so the app builds the exact message (threading headers included) and n8n holds the only Gmail token.

## Daily use

1. In `/jobs/ui`, set a job's stage to **Applied** after you apply.
2. Next weekday morning (or press **Find recruiters + draft now** in `/recruiters/ui`), drafts appear under *drafted*.
3. Read, edit, and **Approve and queue**. Approved emails go out at the next 9:30 run.
4. Watch the *sent* and *replied* tabs. **Stop follow-ups** ends a sequence by hand.

If no recruiter is found for a job, a *skipped* row appears for it. Type in a name and email you found yourself and press **Save**; it is drafted on the next run.

## Safety rails

- Approval required by default. With `OUTREACH_REQUIRE_APPROVAL=false`, only addresses with confidence of at least `OUTREACH_MIN_CONFIDENCE` (default 70) skip review.
- `DAILY_SEND_LIMIT` (default 15) counts every email, first or follow-up. Sends are spaced 30 seconds apart.
- An address that replied, bounced, or was opted out is never emailed again, for any job.
- The same recruiter is not cold-emailed about a second job within 30 days.
- Claimed emails are leased for 2 hours, so overlapping runs never double-send and a failed send retries later.
- Every draft is checked automatically (length, em dashes, banned phrases, stock openers, leftover placeholder text such as `YOUR_GMAIL_ADDRESS`). Warnings show on the card in `/recruiters/ui` and stop auto-approval; you can still approve by hand.
- The writer may not state anything your `profile.md` marks as OPEN or unconfirmed, and may not invent lessons or opinions for you.
- At most two follow-ups; the last one says you will not follow up again. Empty a follow-up in the UI to send fewer.

## Tests

```bash
pip install -r requirements.txt pytest httpx
pytest tests/                                   # pure rules
RECRUITER_PG_TESTS=1 PG_HOST=localhost pytest tests/   # + end-to-end on a THROWAWAY database
```
