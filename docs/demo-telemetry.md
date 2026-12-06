# Demo telemetry

Sign in with an admin account and open **Admin** in the sidebar (or under **Who I am** on mobile), or go to
**`/admin`** / **`/admin/telemetry`** on the demo host. The page has two groups of views in its side bar.

**Business** opens first and leaves the owner's own workspace out of every number: **Overview** (visits and access
requests in the window, every invited workspace step by step from invite to paying, the last 7 days against the 7
before, month by month, what needs the owner, recurring revenue and cost, what guests did lately), **Visits** (public
pages by day, landing page, referring site, campaign and language, robots apart), **People** (invites, the waiting
list, plans, what each person uses and costs), **Subscriptions** (plans, checkouts against payments, what Polar sent)
and **Email** (sent, failed and held back by kind, mail forwarded in). Telemetry keeps 30 days; once a day and each
time a business view opens, its daily numbers are copied to the `daily_counts` table (numbers only, no content), so
the funnel and the months stay true after that. Recurring revenue is the price list times the live plans, before
Polar's fee and VAT: no amount is stored here.

**System** combines telemetry and GPU monitoring: a live system health strip (job queue backlog, active GPUs, worker status, and telemetry store size),
full cost breakdown (chat models, extraction models, live GPU spend, and past OCR runs), and dedicated tabs for
**Chats**, **GPU** (live telemetry cards, autoscale config, and past OCR runs), **Jobs** (current running/queued and
past completed/failed Postgres jobs plus pipeline logs), **Requests**, **Issues**, and **Logs**. Filter by time
window, team, severity, event type, or keyword search; toggle 10-second auto-refresh; export filtered JSONL at
`/admin/telemetry/export`; or follow **Request**, **Conversation**, **Document**, or **Job** to read a chronological
trace with `+0.00s` timing deltas and formatted tool/answer/error cards.

## Enable or pause capture

Capture is **off by default** (`DEMO_TELEMETRY=off`). To enable capture, set `DEMO_TELEMETRY=on`
in your `.env` and recreate the services. Signed-in admins then see a live **Admin · On** indicator in the
sidebar (and under **Who I am** on mobile) linking to `/admin/telemetry`:

```sh
docker compose up -d app worker ocr extract embed-worker
```

For a public deployment, configure private database credentials, set `PUBLIC_HOSTS=docs.example.com` in the app
and account CLI environment, and route `https://docs.example.com` to the app through the reverse proxy. The account
CLI uses the first hostname in `PUBLIC_HOSTS` when generating invite links.

Keep the app and all workers on the same host with the same persistent, writable `DATA_DIR`. The SQLite database
lives at `DATA_DIR/telemetry/events.sqlite3`, with owner-only permissions and WAL for readers and writers. The app
removes records older than 30 days on startup and daily, including while capture is paused. It serves an error reporter
with the built frontend: signed-in reports are tied to the session's team, and signed-out visitors (such as on the
landing, sign-in, or invite pages) can report client-side errors under a per-hour cap while chat feedback and preview
events still require a session. A chat client can send an optional
`conversation_id` UUID on each `POST /api/chat` turn to group follow-up questions. Each turn gets a server-generated
`X-Request-ID`.
The main SQLite file is capped at 512 MiB. Capture skips new records if the store cannot grow. The application
continues to run, and expired rows free space for new events.

The capture contains tester prompts and replies, document excerpts passed to tools, and diagnostics. Keep its data
directory and any exports private to the demo operator. Mention this capture when inviting testers.

## Connect a debugging agent

Generate a random token and store it as `DEMO_TELEMETRY_TOKEN` in the app service's environment. Put the same value
in the agent's secret store. The API is available at **`POST /api/admin/telemetry/query`**, with
`Authorization: Bearer <token>` and `Content-Type: application/json`. This credential reads telemetry across teams.
It has no privileges on the account or application APIs.

Production requests use HTTPS. Behind a TLS-terminating reverse proxy, configure Uvicorn's `FORWARDED_ALLOW_IPS`
to the trusted proxy address or network so the app sees the original HTTPS scheme. Leaving the token empty disables
agent access. Change the token and recreate the app service to rotate or revoke access.

```sh
PAPERTIGHT_URL=https://docs.example.com
curl --fail-with-body "$PAPERTIGHT_URL/api/admin/telemetry/query" \
  -H "Authorization: Bearer $DEMO_TELEMETRY_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"level":"error","limit":25}'
```

All query fields are optional and combine with AND:

- `since` and `until` are timezone-aware timestamps. The start is inclusive, and the end is exclusive.
- `event` matches an exact event name such as `chat.started`, `chat.error`, `browser.error`, or `job.error`.
  `level` accepts `info`, `warning`, or `error`.
- `id`, `team_id`, `user_id`, `document_id`, and `job_id` are positive integers. A document query also finds
  answers that cite it.
- `request_id`, `conversation_id`, and `turn_id` are UUIDs. A request query includes browser reports tied to
  that request.
- `text` finds a substring in a captured event's fields. Send search text in the JSON body.
- `limit` defaults to 100 and accepts 1 to 200. Results are newest first. Pass the returned `next_before_id` as
  `before_id` with the same filters to read older events. A null cursor marks the end.

The response contains `events`, `next_before_id`, `summary`, and an `at_capacity` flag for a nearly full store.
The summary covers all matching retained events, independent of the page limit. A useful debugging sequence is
to query errors, select a request or job ID, then repeat the query for that ID without the severity filter.

## Local inspection

```sh
docker compose exec -T app python -m classeur.telemetry --summary
docker compose exec -T app python -m classeur.telemetry --errors
docker compose exec -T app python -m classeur.telemetry --request REQUEST_ID
```

The CLI emits JSONL with full event fields unless `--summary` is set. Use `--file` to inspect an earlier JSONL
capture. The dashboard and agent API query the current SQLite store.
