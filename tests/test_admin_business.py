"""The admin page's business views: the roll-up that outlives telemetry, the funnel, visits, subscriptions, email."""
from datetime import timedelta

import pytest

from classeur import admin_business, telemetry_store

BUSINESS = ("overview", "visits", "people", "subscriptions", "email")


def record(event: str, *, days_ago: float = 0, **fields) -> None:
    when = telemetry_store.now() - timedelta(days=days_ago)
    telemetry_store.append({"time": telemetry_store.stamp(when), "event": event, "level": "info", **fields})


def guest(admin, name: str, *, signed_up: bool = True, documents: int = 0, plan: str | None = None) -> int:
    """A guest workspace: its team, one person, `documents` read, and a live subscription when `plan` is given."""
    team = admin.execute("insert into teams (name) values (%s) returning id", [name]).fetchone()["id"]
    user = admin.execute("insert into users (team_id, name, email, password_hash) values (%s, %s, %s, %s) returning id",
                         [team, name, f"{name.lower()}@example.com", "set" if signed_up else None]).fetchone()["id"]
    admin.execute("insert into invites (token_hash, user_id, used_at) values (%s, %s, %s)",
                  [f"hash-{team}", user, telemetry_store.now() if signed_up else None])
    for n in range(documents):
        admin.execute("insert into documents (sha256, filename, status, team_id) values (%s, 'a.pdf', 'done', %s)",
                      [f"{team}-{n}", team])
    if plan:
        admin.execute("insert into team_billing (team_id, plan, interval, status) values (%s, %s, 'month', 'active')", [team, plan])
    return team


def test_the_roll_up_keeps_what_telemetry_forgets(admin, data_dir):
    team = guest(admin, "Ana")
    record("chat.started", team_id=team)
    record("chat.started", team_id=team)
    record("document.uploaded", team_id=team, days_ago=1)
    record("chat.started", team_id=999)  # a team that is gone: its numbers are not copied
    record("page.viewed", page="/", bot=False, member=False)
    record("page.viewed", page="/", bot=True, member=False)
    record("page.viewed", page="/security", bot=False, member=True)  # a guest reading a public page is not a visit
    record("access.requested", result="added")
    record("access.requested", result="known")
    admin_business.roll_up(admin)
    admin_business.roll_up(admin)  # again: the same days are counted once
    counted = admin.execute("select team_id, metric, sum(n)::int as n from daily_counts group by 1, 2").fetchall()
    assert {(row["team_id"], row["metric"]): row["n"] for row in counted} == {
        (team, "questions"): 2, (team, "uploads"): 1, (None, "visits"): 1, (None, "robots"): 1, (None, "access_requests"): 1}

    telemetry_store.database_path().unlink()  # telemetry's 30 days pass
    admin_business.roll_up(admin)
    assert admin.execute("select sum(n)::int as n from daily_counts where metric = 'questions'").fetchone()["n"] == 2
    asked = next(t for t in admin_business.workspaces(admin, own_team=1) if t["team"] == team)
    assert asked["questions"] == 2 and asked["active_days"] == 2


def test_the_funnel_leaves_the_owner_out_and_fills_each_glass_by_the_invited(admin, data_dir):
    admin.execute("insert into documents (sha256, filename, status, team_id) values ('own', 'own.pdf', 'done', 1)")
    paying = guest(admin, "Karim", documents=5, plan="essential")
    guest(admin, "Elodie", documents=1)
    guest(admin, "Dubois", signed_up=False)
    record("chat.started", team_id=paying)
    record("chat.started", team_id=1)  # the owner's own question
    admin_business.roll_up(admin)
    teams = admin_business.workspaces(admin, own_team=1)
    assert [t["name"] for t in teams] == ["Karim", "Elodie", "Dubois"]
    steps = {s["name"]: s for s in admin_business.funnel(teams, telemetry_store.now() - timedelta(days=7))}
    assert [(name, s["count"]) for name, s in steps.items()] == [
        ("Invited", 3), ("Signed up", 2), ("Brought a document", 2), ("Asked a question", 1), ("Came back", 0),
        ("Activated", 1), ("Paying", 1)]
    assert steps["Signed up"]["share"] == pytest.approx(66.7) and steps["Paying"]["share"] == pytest.approx(33.3)
    assert steps["Signed up"]["new"] == 2 and steps["Came back"]["new"] is None
    assert all(s["share"] <= 100 for s in steps.values())
    cash = admin_business.money(teams)
    assert cash["mrr"] == 9.0 and cash["paying"] == 1 and dict(cash["plans"]) == {"Essential": 1}


def test_a_plan_given_by_the_owner_is_not_revenue(admin, data_dir):
    team = guest(admin, "Thomas")
    admin.execute("update teams set plan_override = 'pro' where id = %s", [team])
    cash = admin_business.money(admin_business.workspaces(admin, own_team=1))
    assert cash == {"mrr": 0, "paying": 0, "plans": {}, "comped": 1, "past_due": 0, "canceling": 0}


def test_lately_says_who_did_what_and_how_often_without_the_owner_or_the_content(admin):
    events = [{"id": 5, "time": "2026-11-28T10:00:00+00:00", "event": "chat.started", "team_id": 2, "question": "Who owes me?"},
              {"id": 4, "time": "2026-11-28T09:00:00+00:00", "event": "access.requested", "result": "added"},
              {"id": 3, "time": "2026-11-28T08:00:00+00:00", "event": "chat.started", "team_id": 2, "question": "And Lefèvre?"},
              {"id": 2, "time": "2026-11-28T07:00:00+00:00", "event": "chat.started", "team_id": 1, "question": "Mine"},
              {"id": 1, "time": "2026-11-28T06:00:00+00:00", "event": "billing.checkout_created", "team_id": 2, "plan": "pro"}]
    lines = admin_business.feed(events, 1, {2: "Karim"}, {})
    assert [(line["who"], line["text"], line["times"]) for line in lines] == [
        ("Karim", "asked a question", 2), ("A visitor", "signed up", 1),
        ("Karim", "opened the checkout for Pro", 1)]
    assert "owes" not in str(lines)


def test_the_business_views_are_the_owners_and_open_on_the_overview(anon, client, owner_client, admin):
    for view in BUSINESS:
        for visitor in (anon, client):
            assert visitor.get("/admin/telemetry", params={"tab": view}).status_code == 404
        assert owner_client.get("/admin/telemetry", params={"tab": view}).status_code == 200  # with nothing counted yet
    first = owner_client.get("/admin/telemetry").text
    assert "From an invite to a paying customer" in first and "Nothing counted yet" in first
    assert 'aria-current="page"' in first and "font-src 'self'" in owner_client.get("/admin/telemetry").headers["content-security-policy"]


def test_the_views_show_visits_plans_and_emails(owner_client, admin):
    paying = guest(admin, "Karim", documents=5, plan="essential")
    admin.execute("insert into waitlist (email) values ('nadia@example.com')")
    admin.execute("""insert into billing_webhook_events (webhook_id, event_type, team_id, event_timestamp, summary)
                     values ('w1', 'subscription.active', %s, now(), '{"plan": "essential", "interval": "month", "status": "active"}')""", [paying])
    admin.execute("insert into mail_log (kind, to_hash, error) values ('access', 'h1', null), ('reset', 'h2', '429 Too Many Requests')")
    record("chat.started", team_id=paying)
    for referrer in ("www.linkedin.com", "www.linkedin.com", None):
        record("page.viewed", page="/demo", lang="fr", referrer=referrer, utm_source="spring" if referrer else None,
               utm_medium="email" if referrer else None, utm_content="first" if referrer else None, bot=False, member=False)
    record("page.viewed", page="/", lang="en", bot=True, member=False)
    record("access.requested", result="added", lang="fr")
    record("billing.checkout_created", team_id=paying, plan="essential", interval="month")
    record("mail.received", team_id=paying, bytes=2048, created=True)

    overview = owner_client.get("/admin/telemetry", params={"tab": "overview"}).text
    assert "1 person is waiting for an invite" in overview and "1 email did not leave" in overview
    assert "€9.00" in overview and "From 1 paying workspace: 1 Essential." in overview
    assert "<strong>Karim</strong> asked a question" in overview and "Team 1" not in overview

    visits = owner_client.get("/admin/telemetry", params={"tab": "visits"}).text
    assert "www.linkedin.com" in visits and "spring · email · first" in visits and "Typed, bookmarked or unknown" in visits
    # One address from the waiting list and one sign-up, for three visits; the robot is not a visit.
    assert "66.7% of visits" in visits

    plans = owner_client.get("/admin/telemetry", params={"tab": "subscriptions"}).text
    assert "Paid through Polar" in plans and "subscription.active" in plans and "1 became a subscription" in plans

    mail = owner_client.get("/admin/telemetry", params={"tab": "email"}).text
    assert "Access link" in mail and "429 Too Many Requests" in mail and "Password reset" in mail

    people = owner_client.get("/admin/telemetry", params={"tab": "people"}).text
    assert "activated" in people and "<strong>1</strong> question" in people


def test_daily_counts_include_mcp_calls_and_windows(admin, data_dir):
    team = guest(admin, "Ana")
    record("mcp.tool_called", team_id=team)
    record("mcp.tool_called", team_id=team)
    record("mcp.window_opened", team_id=team)
    admin_business.roll_up(admin)
    counted = admin.execute("select team_id, metric, sum(n)::int as n from daily_counts group by 1, 2").fetchall()
    assert {(row["team_id"], row["metric"]): row["n"] for row in counted} == {(team, "mcp_calls"): 2, (team, "mcp_windows"): 1}


def test_email_tab_shows_open_click_and_weekly_rates(owner_client, admin):
    team = guest(admin, "Nadia")
    user_id = admin.execute("select id from users where team_id = %s", [team]).fetchone()["id"]
    admin.execute(
        """insert into mail_log (kind, to_hash, resend_id, delivered_at, opened_at, clicked_at)
           values ('weekly', 'h1', 're_1', now(), now(), now()),
                  ('weekly', 'h2', 're_2', now(), null, null)"""
    )
    w1 = admin.execute(
        """insert into weekly_emails (team_id, user_id, week, status, sent_at, resend_id, delivered_at, opened_at, clicked_at)
           values (%s, %s, '2026-11-23', 'sent', now(), 're_1', now(), now(), now()) returning id""",
        [team, user_id],
    ).fetchone()["id"]
    admin.execute(
        """insert into weekly_emails (team_id, user_id, week, status, sent_at, resend_id, delivered_at)
           values (%s, %s, '2026-11-30', 'sent', now(), 're_2', now())""",
        [team, user_id],
    )
    admin.execute(
        """insert into weekly_replies (team_id, weekly_email_id, message_id, verified, from_matches, status, result)
           values (%s, %s, '<r1@example.com>', true, true, 'done', '{"files": ["june.pdf"], "applied": [], "waiting": []}')""",
        [team, w1],
    )

    page = owner_client.get("/admin/telemetry", params={"tab": "email"}).text
    assert "Weekly email" in page
    assert "50.0%" in page
    assert "1 with files or changes" in page


def test_the_feed_says_who_was_turned_away_not_that_they_signed_up():
    events = [{"id": 2, "time": "2026-12-13T10:00:00+00:00", "event": "access.requested", "result": "busy"},
              {"id": 1, "time": "2026-12-13T09:00:00+00:00", "event": "access.requested", "result": "limited"}]
    texts = [line["text"] for line in admin_business.feed(events, 1, {}, {})]
    assert texts == ["was turned away: the day's emails are used up",
                     "was turned away: too many sign-ups from one network"]


def test_nudge_funnel_counts_won_within_7_days(admin):
    def nudge(team: int, email: str = "1a", *, reply_to: int | None = None) -> int:
        user = admin.execute("select id from users where team_id = %s", [team]).fetchone()["id"]
        return admin.execute(
            "insert into nudge_emails (user_id, email, dedupe_key, status, sent_at, reply_to_id, opened_at) "
            "values (%s, %s, %s, 'sent', now() - interval '10 days', %s, now()) returning id",
            [user, email, f"{email}:{team}:{reply_to}", reply_to]).fetchone()["id"]

    def asked(team: int, days_after_nudge: float) -> None:
        admin.execute("insert into questions (team_id, asked_at) values (%s, now() - interval '10 days' + %s * interval '1 day')",
                      [team, days_after_nudge])

    soon, late, before = guest(admin, "Soon"), guest(admin, "Late"), guest(admin, "Before")
    first = nudge(soon)
    nudge(late)
    nudge(before)
    asked(soon, 3)
    asked(late, 9)
    asked(before, -2)
    asked(before, 3)  # not its first question
    nudge(soon, "filed", reply_to=first)
    rows = admin_business.nudge_funnel(admin)
    assert [r["email"] for r in rows] == ["1a", "1b", "1c", "2a", "2b", "4a"]
    assert rows[0] == {"email": "1a", "sent": 3, "opened": 3, "clicked": 0, "replied": 1, "won": 1}
    assert rows[1]["sent"] == 0
