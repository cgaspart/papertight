"""What a team used in its current period against its plan (billing.PLANS), and documents held over the cap.

The allowance runs in periods of PERIOD_DAYS from the day the team's account was made, or for a subscriber from the
day the subscription started: an account made on 14 November starts again on 14 December, 13 January, and so on.
Subscribing starts a fresh period at once, so documents held over the Free cap are read right away. A document counts in the period it is let
through to be read (`documents.counted_at`), never again: not when it is retried, not when the same file is dropped
twice. Over the cap nothing is lost: the file is stored as `held` and read when the next period starts or the plan
grows (release_held, from the parse worker). Only files someone sends count; what is found inside them (attachments,
files in an archive) is read with them. Questions count when asked. Nothing is capped while billing is off.
ponytail: two uploads at the same instant can both take the last place; a row lock per team if that ever matters.
"""
from __future__ import annotations

from datetime import timedelta

from psycopg import Connection

from classeur import billing, telemetry

PERIOD_DAYS = 30
MCP_METER_LOCK = 4245  # with a team id: one MCP window opens at a time per team
MCP_WINDOW_SECONDS = 60


def of_team(conn: Connection, team_id: int) -> dict:
    """{plan, documents: {used, limit}, questions: {used, limit}, held, resets_at}. `limit` is None while billing is
    off. Paid plans don't count the team's first `archive_free` documents (the archive brought in on day one)."""
    team = conn.execute("""select t.created_at, t.plan_override, t.plan_override_until, b.plan as sub_plan,
                                  b.status as sub_status, b.started_at
                           from teams t left join team_billing b on b.team_id = t.id where t.id = %s""",
                        [team_id]).fetchone()
    plan, source = billing.effective_plan(team["plan_override"], team["plan_override_until"], team["sub_plan"],
                                          team["sub_status"])
    rules = billing.PLANS[plan]
    anchor = team["started_at"] if source == "polar" and team["started_at"] else team["created_at"]
    row = conn.execute("""
        with period as (
          select %(anchor)s::timestamptz + floor(extract(epoch from now() - %(anchor)s::timestamptz)
                                                 / extract(epoch from %(days)s)) * %(days)s as starts)
        select (select count(*) from (select counted_at, row_number() over (order by id) as n
                                      from documents where team_id = %(team)s and parent_id is null) d
                where counted_at >= period.starts and n > %(free)s) as documents,
               (select count(*) from documents where team_id = %(team)s and status = 'held') as held,
               (select count(*) from questions where team_id = %(team)s and asked_at >= period.starts
                 and (source = 'chat' or (source = 'mcp' and %(is_free)s))) as questions,
               period.starts + %(days)s as resets_at
        from period""",
        {"team": team_id, "anchor": anchor, "free": rules["archive_free"], "is_free": plan == "free",
         "days": timedelta(days=PERIOD_DAYS)}).fetchone()
    on = billing.billing_enabled()
    return {"plan": plan,
            "documents": {"used": row["documents"], "limit": rules["documents_per_month"] if on else None},
            "questions": {"used": row["questions"], "limit": rules["questions_per_month"] if on else None},
            "held": row["held"], "resets_at": row["resets_at"].isoformat()}


def left(meter: dict) -> int | None:
    return None if meter["limit"] is None else max(0, meter["limit"] - meter["used"])


def document_room(conn: Connection, team_id: int) -> bool:
    """Whether one more document can be read in this period. False also while older ones wait, so they go first."""
    use = of_team(conn, team_id)
    room = left(use["documents"])
    return room is None or (room > 0 and use["held"] == 0)


def ask(conn: Connection, team_id: int) -> bool:
    """Counts a question, or says False when the period's are used up."""
    use = of_team(conn, team_id)
    if left(use["questions"]) == 0:
        telemetry.record("limit.reached", kind="questions", plan=use["plan"], limit=use["questions"]["limit"])
        return False
    conn.execute("insert into questions (team_id) values (%s)", [team_id])
    return True


def open_mcp_window(conn: Connection, team_id: int) -> str | None:
    """Charges one question per 60 s window of MCP calls. None when the call may go ahead (inside an open window, or a
    new one was just opened); else the date the Free pool comes back."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, %s)", [MCP_METER_LOCK, team_id])
        if conn.execute("select 1 from questions where team_id = %s and source = 'mcp' and window_ends_at > now()",
                        [team_id]).fetchone():
            return None
        use = of_team(conn, team_id)
        if use["plan"] == "free" and left(use["questions"]) == 0:
            return use["resets_at"]
        conn.execute("insert into questions (team_id, source, window_ends_at) values (%s, 'mcp', now() + %s)",
                     [team_id, timedelta(seconds=MCP_WINDOW_SECONDS)])
        telemetry.record("mcp.window_opened", plan=use["plan"])
    return None


def release_held(admin: Connection) -> int:
    """As the superuser, every team: held documents go to be read, oldest first, as far as the period allows. Run by
    the parse worker; picks up a new period and an upgrade alike. How many went."""
    released = 0
    for team in [r["team_id"] for r in admin.execute("select distinct team_id from documents where status = 'held'")]:
        room = left(of_team(admin, team)["documents"])
        if room == 0:
            continue
        with admin.transaction():
            ids = [r["id"] for r in admin.execute(
                """update documents set status = 'queued', counted_at = now()
                   where id in (select id from documents where team_id = %s and status = 'held' order by id
                                limit %s for update skip locked)
                   returning id""", [team, room]).fetchall()]
            admin.execute("insert into jobs (document_id, stage, team_id) select id, 'parse', team_id from documents "
                          "where id = any(%s)", [ids])
        if ids:
            telemetry.record("document.released", team_id=team, documents=len(ids))
        released += len(ids)
    return released
