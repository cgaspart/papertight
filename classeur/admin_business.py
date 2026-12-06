"""The admin page's business views: who came, who was let in, who uses papertight, who pays, and what was mailed.
Every number leaves the owner's own team out: it holds most of the documents and would hide everyone else."""
import asyncio
import os
from collections import Counter
from datetime import UTC, datetime, time, timedelta

from psycopg import Connection

from classeur import billing, telemetry, telemetry_store
from classeur.db import connect_admin

# Euros a month, before Polar's fee and VAT. No amount is stored here: Polar holds what was really charged.
PRICES = {("essential", "month"): 9.0, ("essential", "year"): 90 / 12, ("pro", "month"): 19.0, ("pro", "year"): 190 / 12}
FOUNDING_MONTH = 90 / 12  # Pro, billed yearly at the Essential price
ACTIVATED_DOCUMENTS = 5   # with one question asked: the founder review's "activated"
USING = ("questions", "uploads", "mails")  # what makes a workspace active on a day; a sign-in alone does not
# What a guest did, for the Overview's "Lately".
FEED = ("access.requested", "auth.invite_accepted", "auth.signed_in", "document.uploaded", "mail.received",
        "chat.started", "browser.citation_opened", "billing.checkout_created", "billing.webhook_received")
BILLING = ("billing.checkout_created", "billing.checkout_error", "billing.plan_override_set", "billing.portal_error",
           "billing.portal_opened", "billing.revoke_error", "billing.subscription_revoked_on_delete",
           "billing.sync_error", "billing.synced", "billing.webhook_ignored", "billing.webhook_ignored_missing_team",
           "billing.webhook_received", "billing.webhook_rejected", "billing.webhook_stale",
           "billing.webhook_unknown_product", "billing.webhook_unmatched_customer")
MAIL = ("mail.sent", "mail.failed", "mail.limited", "mail.received",
        "mail.webhook", "mail.webhook_rejected",
        "weekly.sent", "weekly.limited", "weekly.action", "weekly.reply", "weekly.unsubscribed")
VISITS = ("page.viewed", "access.requested")
MAIL_KINDS = {"access": "Access link", "reset": "Password reset", "deleted": "Account deleted",
              "weekly": "Weekly email", "weekly_reply": "Weekly email reply",
              "signup_alert": "New sign-up alert, to you", "waitlist_alert": "Waiting-list alert, to you (before sign-up)"}


def roll_up(admin: Connection) -> None:
    """Copies telemetry's days into daily_counts, from the last day copied (it was copied before it ended) to today.
    Telemetry forgets after 30 days; this is what the admin page still knows after that."""
    last = admin.execute("select max(day) as day from daily_counts").fetchone()["day"]
    since = (datetime.combine(last, time.min, UTC) if last
             else telemetry_store.now() - timedelta(days=telemetry_store.RETENTION_DAYS))
    teams = {row["id"] for row in admin.execute("select id from teams")}
    rows = [row for row in telemetry_store.daily_counts(since) if row[1] is None or row[1] in teams]
    if rows:
        with admin.cursor() as cursor:
            cursor.executemany("""insert into daily_counts (day, team_id, metric, n) values (%s, %s, %s, %s)
                                  on conflict (day, team_id, metric) do update set n = excluded.n""", rows)


def _roll_up_once() -> None:
    with connect_admin() as admin:
        roll_up(admin)


async def roll_up_daily() -> None:
    """Once a day, whether or not anyone opens the admin page: a day never copied is lost when telemetry drops it."""
    while True:
        try:
            await asyncio.to_thread(_roll_up_once)
        except Exception as exc:  # the database or the store is away: the next turn copies the same days again
            await telemetry.record_exception_async("telemetry.rollup_error", exc)
        await asyncio.sleep(86400)


# ponytail: a handful of sub-selects per team, fine for hundreds of teams; one grouped join each when there are thousands.
_WORKSPACES = """
select t.id as team, t.name, t.plan_override, t.plan_override_until,
       b.plan as sub_plan, b.interval as sub_interval, b.status as sub_status, b.polar_product_id,
       b.cancel_at_period_end, b.current_period_end,
       (select min(u.created_at) from users u where u.team_id = t.id) as invited_at,
       exists (select from users u where u.team_id = t.id
               and (u.password_hash is not null or u.google_sub is not null)) as signed_up,
       (select min(i.used_at) from invites i join users u on u.id = i.user_id where u.team_id = t.id) as signed_up_at,
       (select count(*) from documents d where d.team_id = t.id and d.parent_id is null) as documents,
       (select min(d.created_at) from documents d where d.team_id = t.id and d.parent_id is null) as first_document_at,
       (select count(*) from documents d where d.team_id = t.id and d.parent_id is null and d.status = 'done') as read,
       (select d.created_at from documents d where d.team_id = t.id and d.parent_id is null and d.status = 'done'
         order by d.created_at, d.id offset %(nth)s limit 1) as enough_read_at,
       (select coalesce(sum(c.n), 0) from daily_counts c where c.team_id = t.id and c.metric = 'questions') as questions,
       (select coalesce(sum(c.n), 0) from daily_counts c where c.team_id = t.id and c.metric = 'citations') as citations,
       (select min(c.day) from daily_counts c where c.team_id = t.id and c.metric = 'questions') as first_question_day,
       (select count(distinct c.day) from daily_counts c where c.team_id = t.id and c.metric = any(%(using)s)) as active_days,
       (select max(c.day) from daily_counts c where c.team_id = t.id and c.metric = any(%(using)s)) as last_active_day,
       (select min(e.event_timestamp) from billing_webhook_events e where e.team_id = t.id
          and e.summary->>'status' = any(%(live)s) and e.summary->>'plan' = any(%(paid)s)) as paid_at
from teams t left join team_billing b on b.team_id = t.id
where t.id is distinct from %(own)s order by t.id
"""


def workspaces(admin: Connection, own_team: int | None) -> list[dict]:
    """Every team but the owner's, with what it did and when, its plan, and what it pays a month."""
    rows = admin.execute(_WORKSPACES, {
        "own": own_team, "nth": ACTIVATED_DOCUMENTS - 1, "using": list(USING),
        "live": sorted(billing.LIVE_STATUSES), "paid": list(billing.PAID_PLANS)}).fetchall()
    founding = os.environ.get(billing.FOUNDING_ENV, "").strip()
    for row in rows:
        row["plan"], row["plan_source"] = billing.effective_plan(
            row["plan_override"], row["plan_override_until"], row["sub_plan"], row["sub_status"])
        row["paying"] = row["plan_source"] == "polar"
        row["founding"] = bool(founding) and row["polar_product_id"] == founding
        row["monthly"] = (0.0 if not row["paying"] else FOUNDING_MONTH if row["founding"]
                          else PRICES.get((row["plan"], row["sub_interval"]), 0.0))
        row["activated"] = row["read"] >= ACTIVATED_DOCUMENTS and row["questions"] > 0
        asked = row["first_question_day"]
        row["activated_at"] = (max(row["enough_read_at"], datetime.combine(asked, time.min, UTC))
                               if row["activated"] and row["enough_read_at"] and asked else None)
    return rows


def _share(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def funnel(teams: list[dict], since: datetime) -> list[dict]:
    """From an invite to a paying customer: how many workspaces reached each step since the start, what share of the
    invited that is, and how many reached it in the window. "Came back" has no date, so no number for the window."""
    def new(moment: str) -> int:
        return sum(1 for t in teams if t[moment] is not None and t[moment] >= since)

    asked = sum(1 for t in teams if t["questions"] > 0)
    steps = [
        ("Invited", sum(1 for t in teams if t["invited_at"]), new("invited_at"), "You sent them a link."),
        ("Signed up", sum(1 for t in teams if t["signed_up"]), new("signed_up_at"), "They set a password or used Google."),
        ("Brought a document", sum(1 for t in teams if t["documents"]), new("first_document_at"), "At least one file or forwarded email."),
        ("Asked a question", asked, sum(1 for t in teams if t["first_question_day"] and t["first_question_day"] >= since.date()),
         "At least one question in the chat."),
        ("Came back", sum(1 for t in teams if t["active_days"] >= 2), None, "Used it on two days or more."),
        ("Activated", sum(1 for t in teams if t["activated"]), new("activated_at"),
         f"{ACTIVATED_DOCUMENTS} documents read and one question asked."),
        ("Paying", sum(1 for t in teams if t["paying"]), new("paid_at"), "A live subscription through Polar."),
    ]
    invited = steps[0][1]  # every later step is part of it, so no glass is ever fuller than the first
    return [{"name": name, "count": count, "new": fresh, "meaning": meaning, "share": _share(count, invited)}
            for name, count, fresh, meaning in steps]


NUDGES = ("1a", "1b", "1c", "2a", "2b", "4a")


def nudge_funnel(admin: Connection) -> list[dict]:
    """Per nudge email: sent, opened, clicked, answered by a filed document, and won (the team's first question
    came within 7 days after it). Counts only."""
    rows = admin.execute("""
        select n.email, count(*) as sent, count(n.opened_at) as opened, count(n.clicked_at) as clicked,
               (select count(*) from nudge_emails f where f.email = 'filed' and f.reply_to_id in
                  (select id from nudge_emails where email = n.email and sent_at is not null)) as replied,
               count(*) filter (where q.first_asked > n.sent_at and q.first_asked <= n.sent_at + interval '7 days') as won
        from nudge_emails n
        join users u on u.id = n.user_id
        left join (select team_id, min(asked_at) as first_asked from questions group by team_id) q on q.team_id = u.team_id
        where n.sent_at is not null and n.email = any(%s)
        group by n.email""", [list(NUDGES)]).fetchall()
    by = {r["email"]: r for r in rows}
    zero = {"sent": 0, "opened": 0, "clicked": 0, "replied": 0, "won": 0}
    return [{"email": e, **{k: int(by.get(e, zero)[k]) for k in zero}} for e in NUDGES]


def money(teams: list[dict]) -> dict:
    paying = [t for t in teams if t["paying"]]
    return {
        "mrr": sum(t["monthly"] for t in paying),
        "paying": len(paying),
        "plans": Counter(("Founding" if t["founding"] else t["plan"].capitalize()) for t in paying),
        "comped": sum(1 for t in teams if t["plan_source"] == "override" and t["plan"] in billing.PAID_PLANS),
        "past_due": sum(1 for t in paying if t["sub_status"] == "past_due"),
        "canceling": sum(1 for t in paying if t["cancel_at_period_end"]),
    }


def weeks(admin: Connection, teams: list[dict], own_team: int | None) -> list[dict]:
    """The last seven days (today included) against the seven before, whatever window the page shows."""
    rows = admin.execute("""
        select metric, team_id, coalesce(sum(n) filter (where day > current_date - 7), 0) as now,
               coalesce(sum(n) filter (where day <= current_date - 7), 0) as before
        from daily_counts where day > current_date - 14 and team_id is distinct from %s group by metric, team_id""",
        [own_team]).fetchall()
    site = {row["metric"]: row for row in rows if row["team_id"] is None}
    active_now = {row["team_id"] for row in rows if row["team_id"] and row["metric"] in USING and row["now"]}
    active_before = {row["team_id"] for row in rows if row["team_id"] and row["metric"] in USING and row["before"]}
    mcp = {metric: [sum(row[week] for row in rows if row["team_id"] and row["metric"] == metric) for week in ("now", "before")]
           for metric in ("mcp_calls", "mcp_windows")}
    brought = [sum(row[week] for row in rows if row["team_id"] and row["metric"] in ("uploads", "mails"))
               for week in ("now", "before")]
    week_ago = telemetry_store.now() - timedelta(days=7)
    signed = [sum(1 for t in teams if t["signed_up_at"] and (t["signed_up_at"] >= week_ago) == recent
                  and t["signed_up_at"] >= week_ago - timedelta(days=7)) for recent in (True, False)]

    def line(name: str, now, before, meaning: str, unit: str = "") -> dict:
        return {"name": name, "now": now, "before": before, "meaning": meaning, "unit": unit}

    return [
        line("Visits", site.get("visits", {}).get("now", 0), site.get("visits", {}).get("before", 0),
             "Public pages opened by people who are not signed in."),
        line("New sign-ups", signed[0], signed[1], "People who set a password."),
        line("Active workspaces", len(active_now), len(active_before), "Added a document or asked a question."),
        line("Came back", _share(len(active_now & active_before), len(active_before)), None,
             "Of last week's active workspaces, the share active again this week.", "%"),
        line("Documents per active workspace", round(brought[0] / len(active_now), 1) if active_now else None,
             round(brought[1] / len(active_before), 1) if active_before else None, "Uploaded or forwarded."),
        line("MCP calls", *mcp["mcp_calls"], "Tool calls from connected apps."),
        line("MCP windows", *mcp["mcp_windows"], "60-second windows opened by connected apps."),
    ]


def months(admin: Connection, own_team: int | None) -> list[dict]:
    """Month by month since the first day counted: what telemetry alone would have forgotten."""
    return admin.execute("""
        select to_char(date_trunc('month', day), 'YYYY-MM') as month,
               coalesce(sum(n) filter (where metric = 'visits'), 0) as visits,
               coalesce(sum(n) filter (where metric = 'access_requests'), 0) as access_requests,
               coalesce(sum(n) filter (where metric = 'questions'), 0) as questions,
               coalesce(sum(n) filter (where metric in ('uploads', 'mails')), 0) as documents,
               count(distinct team_id) filter (where metric = any(%s)) as active
        from daily_counts where team_id is distinct from %s group by 1 order by 1 desc limit 12""",
        [list(USING), own_team]).fetchall()


def reach(admin: Connection, since: datetime, hourly: bool, buckets: list[str]) -> dict:
    """The public pages in the window: visits by people and by robots over time, where they landed, who sent them,
    in which language, and how many left an address."""
    rows = telemetry_store.visits(since, hourly=hourly)
    people = [row for row in rows if not row["bot"] and not row["member"]]
    by_bucket = {key: {"people": 0, "robots": 0} for key in buckets}
    for row in rows:
        if row["bucket"] in by_bucket and not row["member"]:
            by_bucket[row["bucket"]]["robots" if row["bot"] else "people"] += row["n"]

    def top(field: str, missing: str) -> list[tuple[str, int]]:
        counted = Counter()
        for row in people:
            counted[row[field] or missing] += row["n"]
        return counted.most_common(12)

    pages = Counter()
    robot_pages = Counter()
    for row in rows:
        if not row["member"]:
            (robot_pages if row["bot"] else pages)[row["page"] or "?"] += row["n"]
    asked = telemetry_store.counts_by("access.requested", "result", since)
    visits = sum(row["n"] for row in people)
    # The waiting list counts the days before sign-up opened (and before the event existed); sign-ups since are events.
    waiting = admin.execute("select count(*) as n from waitlist where created_at >= %s", [since]).fetchone()["n"]
    waiting += asked.get("added", 0)
    return {
        "visits": visits,
        "robots": sum(row["n"] for row in rows if row["bot"] and not row["member"]),
        "members": sum(row["n"] for row in rows if row["member"]),
        "series": [(key, by_bucket[key]["people"], by_bucket[key]["robots"]) for key in buckets],
        "peak": max([1, *(v["people"] + v["robots"] for v in by_bucket.values())]),
        "pages": [(page, n, robot_pages.get(page, 0)) for page, n in pages.most_common(12)]
                 + [(page, 0, n) for page, n in robot_pages.most_common(12) if page not in pages],
        "referrers": top("referrer", "Typed, bookmarked or unknown"),
        "campaigns": top("campaign", "No campaign"),
        "langs": top("lang", "?"),
        "asked": waiting,  # the waiting list before sign-up opened, and new accounts since
        "asked_known": asked.get("known", 0),
        "asked_full": asked.get("full", 0),
        "rate": _share(waiting, visits),
    }


def subscriptions(admin: Connection, teams: list[dict], since: datetime) -> dict:
    """Who has a plan and why, what Polar told us lately, and how many checkouts opened in the window became paid."""
    listed = [t for t in teams if t["plan_source"] != "free" or (t["sub_status"] or "none") != "none"]
    log = admin.execute("""
        select e.received_at, e.event_timestamp, e.event_type, e.team_id, t.name as team_name, e.summary
        from billing_webhook_events e left join teams t on t.id = e.team_id
        order by e.received_at desc limit 40""").fetchall()
    return {
        "teams": sorted(listed, key=lambda t: (not t["paying"], -t["monthly"], t["team"])),
        "log": log,
        "checkouts": telemetry_store.counts_by("billing.checkout_created", "plan", since),
        "started": sum(1 for t in teams if t["paid_at"] and t["paid_at"] >= since),
    }


def _mail_rate(part: int, delivered: int, sent: int) -> float | None:
    denom = delivered or sent
    if not denom or (delivered == 0 and part == 0):
        return None
    return round(min(100.0, 100.0 * part / denom), 1)


def mail(admin: Connection, since: datetime) -> dict:
    """What the app mailed (mail_log keeps 30 days and no address, only its hash) and what was forwarded in."""
    kinds = admin.execute("""
        select kind,
               count(*) filter (where error is null) as sent,
               count(*) filter (where error is not null) as failed,
               count(*) filter (where delivered_at is not null) as delivered,
               count(*) filter (where opened_at is not null) as opened,
               count(*) filter (where clicked_at is not null) as clicked,
               count(*) filter (where bounced_at is not null) as bounced,
               count(*) filter (where complained_at is not null) as complained,
               max(sent_at) as last
          from mail_log where sent_at >= %s group by kind order by count(*) desc""",
        [since]).fetchall()
    failures = admin.execute("""select sent_at, kind, error from mail_log where error is not null and sent_at >= %s
                                order by sent_at desc limit 20""", [since]).fetchall()
    received = telemetry_store.counts_by("mail.received", "created", since)
    kind_rows = [
        row | {
            "label": MAIL_KINDS.get(row["kind"], row["kind"]),
            "open_rate": _mail_rate(row["opened"], row["delivered"], row["sent"]),
            "click_rate": _mail_rate(row["clicked"], row["delivered"], row["sent"]),
        }
        for row in kinds
    ]
    total_sent = sum(row["sent"] for row in kinds)
    total_delivered = sum(row["delivered"] for row in kinds)
    total_opened = sum(row["opened"] for row in kinds)
    total_clicked = sum(row["clicked"] for row in kinds)
    total_bounced = sum(row["bounced"] for row in kinds)
    total_complained = sum(row["complained"] for row in kinds)

    w = admin.execute("""
        select count(*) as sent,
               count(*) filter (where delivered_at is not null) as delivered,
               count(*) filter (where opened_at is not null) as opened,
               count(*) filter (where clicked_at is not null) as clicked,
               count(*) filter (where bounced_at is not null) as bounced,
               count(*) filter (where complained_at is not null) as complained
          from weekly_emails
         where status = 'sent' and sent_at >= %s""", [since]).fetchone()
    w_replied = admin.execute("""
        select count(distinct r.weekly_email_id) as n
          from weekly_replies r
          join weekly_emails we on we.id = r.weekly_email_id
         where we.status = 'sent' and we.sent_at >= %s
           and r.status = 'done'
           and (jsonb_array_length(coalesce(r.result->'files', '[]'::jsonb)) > 0
                or jsonb_array_length(coalesce(r.result->'applied', '[]'::jsonb)) > 0
                or jsonb_array_length(coalesce(r.result->'waiting', '[]'::jsonb)) > 0)""", [since]).fetchone()["n"]
    weekly_stats = {
        "sent": w["sent"],
        "delivered": w["delivered"],
        "opened": w["opened"],
        "clicked": w["clicked"],
        "bounced": w["bounced"],
        "complained": w["complained"],
        "open_rate": _mail_rate(w["opened"], w["delivered"], w["sent"]),
        "click_rate": _mail_rate(w["clicked"], w["delivered"], w["sent"]),
        "replied": w_replied,
        "reply_rate": round(100.0 * w_replied / w["sent"], 1) if w["sent"] else None,
    }
    return {
        "kinds": kind_rows,
        "sent": total_sent,
        "failed": sum(row["failed"] for row in kinds),
        "delivered": total_delivered,
        "opened": total_opened,
        "clicked": total_clicked,
        "bounced": total_bounced,
        "complained": total_complained,
        "open_rate": _mail_rate(total_opened, total_delivered, total_sent),
        "click_rate": _mail_rate(total_clicked, total_delivered, total_sent),
        "weekly": weekly_stats,
        "failures": failures,
        "received": sum(received.values()),
        "limited": sum(telemetry_store.counts_by("mail.limited", "kind", since).values()),
    }


def needs_you(*, teams: list[dict], people: list[dict], waiting: int, health: dict | None, summary: dict,
              mail_failed: int, enabled: bool, at_capacity: bool) -> list[dict]:
    """What the owner should look at, each with the view that handles it. Empty when all is well."""
    cash = money(teams)
    jobs = (health or {}).get("jobs", {})
    docs = (health or {}).get("docs", {})
    expired = sum(1 for p in people if p["state"] == "invite expired")
    invited = sum(1 for p in people if p["state"] == "invited")

    def plural(n: int, one: str, many: str) -> str:
        return f"{n} {one if n == 1 else many}"

    found = [
        (waiting, plural(waiting, "person is", "people are") + " waiting for an invite", "people"),
        (expired, plural(expired, "invite", "invites") + " expired before being used", "people"),
        (invited, plural(invited, "invite", "invites") + " not opened yet", "people"),
        (cash["past_due"], plural(cash["past_due"], "payment is", "payments are") + " past due", "subscriptions"),
        (cash["canceling"], plural(cash["canceling"], "subscription ends", "subscriptions end") + " at the period's end", "subscriptions"),
        (mail_failed, plural(mail_failed, "email", "emails") + " did not leave", "email"),
        (jobs.get("failed", 0), plural(jobs.get("failed", 0), "job", "jobs") + " failed", "jobs"),
        (docs.get("failed", 0), plural(docs.get("failed", 0), "document", "documents") + " could not be read", "jobs"),
        (summary.get("flagged_chats") or 0, plural(summary.get("flagged_chats") or 0, "answer was", "answers were") + " flagged as wrong", "chats"),
        (summary.get("issues") or 0, plural(summary.get("issues") or 0, "warning or error", "warnings and errors") + " in the window", "issues"),
        (0 if enabled else 1, "Telemetry capture is paused", "logs"),
        (1 if at_capacity else 0, "The telemetry store is near its size limit", "logs"),
    ]
    return [{"text": text, "tab": tab} for n, text, tab in found if n]


def feed(events: list[dict], own_team: int | None, team_names: dict, user_names: dict, limit: int = 10) -> list[dict]:
    """The latest things guests did, newest first, as short sentences: one line per person and deed, with how often.
    Never what a question or a file said."""
    out: dict[tuple, dict] = {}
    for event in events:
        team = event.get("team_id")
        if team is not None and team == own_team:
            continue
        who = user_names.get(event.get("user_id")) or team_names.get(team) or ("A visitor" if team is None else f"Team {team}")
        kind = event["event"]
        if kind == "access.requested":
            text = {"added": "signed up", "known": "signed up again with an address that has an account",
                    "full": "was turned away: too many sign-ups that hour",
                    "busy": "was turned away: the day's emails are used up",
                    "limited": "was turned away: too many sign-ups from one network",
                    "unsent": "tried to sign up, but no email could go out"}.get(event.get("result"), "signed up")
        elif kind == "billing.checkout_created":
            text = f"opened the checkout for {str(event.get('plan') or 'a plan').capitalize()}"
        elif kind == "billing.webhook_received":
            text = f"is now on {str(event.get('plan') or 'free').capitalize()} ({event.get('status') or 'no status'})"
        else:
            text = {"auth.invite_accepted": "set a password", "auth.signed_in": "signed in",
                    "document.uploaded": "added a document", "mail.received": "forwarded an email",
                    "chat.started": "asked a question", "browser.citation_opened": "opened a source"}[kind]
        line = out.setdefault((who, text), {"time": event["time"], "who": who, "text": text, "times": 0})
        line["times"] += 1
    return list(out.values())[:limit]


def bucket_keys(until: datetime, hourly: bool, day_count: int) -> list[tuple[str, str]]:
    """(key, label) for each hour of the last day or each day of the window, oldest first."""
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    count = 24 if hourly else day_count
    return [((until - step * i).isoformat()[:13 if hourly else 10],
             (until - step * i).strftime("%H:00" if hourly else "%b %d")) for i in range(count, -1, -1)]

