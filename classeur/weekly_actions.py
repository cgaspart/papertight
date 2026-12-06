"""Weekly quick actions: dismissing missing months, marking facts done, and ending relationships."""
from datetime import date
import re

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import accounts, telemetry, weekly
from classeur.corrections import (ConflictError, CorrectionError, NotFoundError, apply_proposal, entity_selector,
                                  propose_state_fact, resolve_entity_selector, undo_correction)
from classeur.db import connect, connect_admin
from classeur.missing import _norm_account, same_series

_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_NBSP = "\u00a0"
DEFAULT_TOKEN_DAYS = 14
UNSUBSCRIBE_TOKEN_DAYS = 365


def _parse_month(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError("month must be YYYY-MM")
    m = _MONTH_RE.match(value.strip())
    if not m:
        raise ValueError(f"invalid month: {value!r}")
    return date(int(m.group(1)), int(m.group(2)), 1)


def _resolve_series(conn: Connection, series: dict) -> tuple[dict, dict | None]:
    """Verifies `series` belongs to the current team and returns (normalized_series, party_entity | None).
    Raises LookupError when the series does not resolve in this team."""
    if not isinstance(series, dict):
        raise LookupError("series not found")
    kind = series.get("kind")
    if kind == "invoice":
        direction = series.get("direction")
        if direction not in ("received", "sent"):
            raise LookupError("series not found")
        party_sel = series.get("party")
        if not isinstance(party_sel, dict):
            raise LookupError("series not found")
        party, err = resolve_entity_selector(conn, party_sel)
        if err is not None or party is None:
            raise LookupError("series not found")
        own_sel = series.get("own")
        own = None
        if own_sel is not None:
            if not isinstance(own_sel, dict):
                raise LookupError("series not found")
            own, own_err = resolve_entity_selector(conn, own_sel)
            if own_err is not None or own is None:
                raise LookupError("series not found")
        normalized = {
            "kind": "invoice",
            "direction": direction,
            "own": entity_selector(own) if own is not None else None,
            "party": entity_selector(party),
        }
        return normalized, party
    if kind == "statement":
        norm = _norm_account(series.get("account"))
        if not norm:
            raise LookupError("series not found")
        rows = conn.execute(
            """select nullif(btrim(coalesce(nullif(btrim(fields->>'iban'), ''), fields->>'account')), '') as account
               from records where type in ('bank_statement', 'statement')"""
        ).fetchall()
        matched = next((r["account"].strip() for r in rows if _norm_account(r["account"]) == norm), None)
        if matched is None:
            raise LookupError("series not found")
        return {"kind": "statement", "account": matched}, None
    raise LookupError("series not found")


def dismiss_gap(conn: Connection, user_id: int | None, series: dict, months: list[str]) -> None:
    """Marks one or more YYYY-MM months of a series as 'There wasn't one'."""
    if not months:
        raise ValueError("months must not be empty")
    parsed = [_parse_month(m) for m in months]
    normalized, _ = _resolve_series(conn, series)

    sel_cache: dict[str, int | None] = {}
    existing: set[date] = set()
    for row in conn.execute(
        "select series, month from dismissals where kind = 'gap' and series is not null and month is not null"
    ).fetchall():
        if same_series(conn, row["series"], normalized, cache=sel_cache):
            m = row["month"]
            existing.add(date(m.year, m.month, 1))

    for month_date in dict.fromkeys(parsed):
        if month_date in existing:
            continue
        conn.execute(
            "insert into dismissals (kind, series, month, user_id) values ('gap', %s, %s, %s)",
            [Jsonb(normalized), month_date, user_id],
        )


def mark_done(conn: Connection, user_id: int | None, fact_key: str) -> None:
    """Hides a coming-up fact by its stable key."""
    key = (fact_key or "").strip() if isinstance(fact_key, str) else ""
    if not key or len(key) > 200:
        raise ValueError("fact_key is required")
    already = conn.execute(
        "select 1 from dismissals where kind = 'done' and fact_key = %s limit 1",
        [key],
    ).fetchone()
    if already is None:
        conn.execute(
            "insert into dismissals (kind, fact_key, user_id) values ('done', %s, %s)",
            [key, user_id],
        )


def end_relationship(conn: Connection, series: dict, today: date) -> dict:
    """Records an undoable relationship_ended state fact for the series' counterparty."""
    if not isinstance(series, dict) or series.get("kind") != "invoice":
        raise LookupError("series not found")
    _, party = _resolve_series(conn, series)
    assert party is not None
    value = "No longer a client" if series.get("direction") == "sent" else "No longer a supplier"
    prop = propose_state_fact(
        conn,
        subject_id=party["id"],
        predicate="relationship_ended",
        value=value,
        evidence="Weekly email",
        happens_at=today.isoformat(),
    )
    return apply_proposal(conn, prop["id"])


def new_action(admin: Connection, user_id: int, action: dict, *, days: int | None = None) -> str:
    """Creates a single-use action token (stored as SHA-256). Unsubscribe tokens live 365 days; others 14 days."""
    ttl = days if days is not None else (
        UNSUBSCRIBE_TOKEN_DAYS if action.get("do") == "unsubscribe" else DEFAULT_TOKEN_DAYS
    )
    token = accounts.new_token()
    admin.execute(
        """insert into action_tokens (token_hash, user_id, action, expires_at)
           values (%s, %s, %s, now() + make_interval(days => %s))""",
        [accounts.token_hash(token), user_id, Jsonb(action), int(ttl)],
    )
    return token


def prune_expired_tokens(admin: Connection) -> None:
    """Drops tokens expired more than 30 days ago."""
    admin.execute("delete from action_tokens where expires_at < now() - interval '30 days'")


def action_link(token: str) -> str:
    return accounts.public_url(f"/w/{token}")


def unsubscribe_url(token: str) -> str:
    return accounts.public_url(f"/api/w/{token}")


def _describe_action(action: dict, lang: str) -> str:
    lang = "fr" if lang == "fr" else "en"
    do = action.get("do")
    if do == "done":
        title = (action.get("title") or "").strip()
        if lang == "fr":
            return f"Marquer «{_NBSP}{title}{_NBSP}» comme fait." if title else "Marquer cet élément comme fait."
        return f'Mark "{title}" as done.' if title else "Mark this item as done."
    if do == "dismiss":
        series = action.get("series") or {}
        name = (action.get("name") or (series.get("party") or {}).get("display_name") or series.get("account") or "").strip()
        months = weekly.format_months(action.get("months") or [], lang)
        if lang == "fr":
            if name and months:
                return f"Indiquer qu’il n’y avait pas de document pour {name} ({months})."
            return "Indiquer que ces mois ne sont pas manquants."
        if name and months:
            return f"Mark {months} for {name} as \"There wasn't one\"."
        return "Mark these months as not missing."
    if do == "ended":
        series = action.get("series") or {}
        name = (action.get("name") or (series.get("party") or {}).get("display_name") or "").strip()
        is_client = series.get("direction") == "sent"
        if lang == "fr":
            role = "un client" if is_client else "un fournisseur"
            return f"Indiquer que {name} n’est plus {role}." if name else f"Indiquer que ce contact n’est plus {role}."
        role = "client" if is_client else "supplier"
        return f"Mark {name} as no longer a {role}." if name else f"Mark this party as no longer a {role}."
    if do == "undo":
        summary = (action.get("summary") or "").strip()
        if lang == "fr":
            return f"Annuler{_NBSP}: {summary}" if summary else "Annuler cette modification."
        return f"Undo: {summary}" if summary else "Undo this change."
    if do == "unsubscribe":
        return "Désactiver l’e-mail récapitulatif." if lang == "fr" else "Turn off the summary email."
    if do == "unsubscribe_nudges":  # the 2b deadline reminders stop too
        return ("Vous ne recevrez plus les conseils ni les rappels d'échéance de papertight par e-mail." if lang == "fr"
                else "You won't get papertight's tips or deadline reminders by email any more.")
    return "Confirmer cette action." if lang == "fr" else "Confirm this action."


def describe(admin: Connection, token: str) -> dict | None:
    """Describes an unexpired action token in the person's language without acting on it. Superuser connection."""
    if not token:
        return None
    row = admin.execute(
        """select t.action, t.used_at, u.lang
           from action_tokens t join users u on u.id = t.user_id
           where t.token_hash = %s and t.expires_at > now()""",
        [accounts.token_hash(token)],
    ).fetchone()
    if row is None:
        return None
    action = row["action"] or {}
    return {
        "do": action.get("do") or "",
        "what": _describe_action(action, row["lang"]),
        "used": row["used_at"] is not None,
    }


def perform(token: str, today: date) -> dict:
    """Executes an unexpired action token once inside the person's team. Raises LookupError if unknown or expired."""
    if not token:
        raise LookupError("token not found")
    th = accounts.token_hash(token)
    with connect_admin() as admin:
        with admin.transaction():
            row = admin.execute(
                """select t.token_hash, t.user_id, t.action, t.used_at, u.team_id
                   from action_tokens t join users u on u.id = t.user_id
                   where t.token_hash = %s and t.expires_at > now()
                   for update of t""",
                [th],
            ).fetchone()
            if row is None:
                raise LookupError("token not found")
            action = row["action"] or {}
            do = action.get("do") or ""
            user_id = row["user_id"]
            team_id = row["team_id"]

            if do in ("unsubscribe", "unsubscribe_nudges"):
                if row["used_at"] is not None:
                    return {"status": "used"}
                if do == "unsubscribe":
                    accounts.set_weekly_email(admin, user_id, False)
                else:
                    accounts.set_nudge_email(admin, user_id, False)
                admin.execute("update action_tokens set used_at = now() where token_hash = %s", [th])
                with telemetry.bind({"team_id": team_id, "user_id": user_id}):
                    telemetry.record("weekly.unsubscribed" if do == "unsubscribe" else "nudge.unsubscribed")
                    telemetry.record("weekly.action", do=do, status="done")
                return {"status": "done"}

            if row["used_at"] is not None:
                with telemetry.bind({"team_id": team_id, "user_id": user_id}):
                    telemetry.record("weekly.action", do=do, status="used")
                return {"status": "used"}

            status = "gone"
            with connect(team=team_id) as team_conn:
                try:
                    if do == "done":
                        mark_done(team_conn, user_id, action.get("fact_key") or "")
                        status = "done"
                    elif do == "dismiss":
                        dismiss_gap(team_conn, user_id, action.get("series") or {}, action.get("months") or [])
                        status = "done"
                    elif do == "ended":
                        end_relationship(team_conn, action.get("series") or {}, today)
                        status = "done"
                    elif do == "undo":
                        cid = action.get("correction_id")
                        if cid is not None:
                            undo_correction(team_conn, int(cid))
                            status = "done"
                except (LookupError, ValueError, NotFoundError, ConflictError, CorrectionError):
                    status = "gone"

            if status == "done":
                admin.execute("update action_tokens set used_at = now() where token_hash = %s", [th])

        with telemetry.bind({"team_id": team_id, "user_id": user_id}):
            telemetry.record("weekly.action", do=do, status=status)
        return {"status": status}
