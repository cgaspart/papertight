"""The admin page's People tab: invite someone, a fresh link, plan overrides, remove a team, and what each person costs."""
from datetime import UTC, datetime
import hashlib
import hmac
from typing import Annotated, Literal

from fastapi import Form, HTTPException, Request

from classeur import accounts, emails
from classeur.db import connect_admin

_CSRF_COOKIE = "classeur_session"


def csrf_token_for(session_cookie: str | None) -> str:
    """Derives a session-bound synchronizer CSRF token for /admin/people/* HTML forms."""
    if not session_cookie:
        return ""
    return hmac.new(b"papertight-admin-people-csrf", session_cookie.encode(), hashlib.sha256).hexdigest()


def csrf_token(request: Request) -> str:
    return csrf_token_for(request.cookies.get(_CSRF_COOKIE))


def _check_csrf(request: Request, submitted: str) -> None:
    expected = csrf_token(request)
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        raise HTTPException(403, "Invalid CSRF token")


def rows(people: list[dict], usage: dict[int, dict], gpu_cost: float) -> list[dict]:
    """`people` from accounts.list_accounts, `usage` from telemetry_store.usage_by_team. The GPU's cost is shared by
    pages read. A team's costs go on its first person's row only, so the column adds up."""
    all_pages = sum(u["gpu_pages"] for u in usage.values())
    seen, out = set(), []
    for person in people:
        row = dict(person)
        if person["team"] not in seen:
            seen.add(person["team"])
            u = usage.get(person["team"], {})
            pages = u.get("gpu_pages", 0)
            gpu = gpu_cost * pages / all_pages if all_pages else 0.0
            chat, reading = u.get("chat", 0.0), u.get("reading", 0.0)
            row |= {"chat": chat, "reading": reading, "gpu": gpu, "gpu_pages": pages,
                    "last_sign_in": u.get("last_sign_in"), "total": chat + reading + gpu}
        out.append(row)
    return out


def plan_summary(people: list[dict], own_team: int | None = None) -> dict:
    """Counts Polar-paying teams (excluding the owner's own team) and active overrides for the People header."""
    seen: set[int] = set()
    paying_essential = paying_pro = comped = 0
    for person in people:
        team = person["team"]
        if team in seen:
            continue
        seen.add(team)
        if own_team is not None and team == own_team:
            continue
        source = person.get("plan_source")
        plan = person.get("plan")
        if source == "polar":
            if plan == "essential":
                paying_essential += 1
            elif plan == "pro":
                paying_pro += 1
        elif source == "override" and plan in ("essential", "pro"):
            comped += 1
    return {
        "paying": paying_essential + paying_pro,
        "essential": paying_essential,
        "pro": paying_pro,
        "comped": comped,
    }


def _answer(request: Request, notice: dict, period: str):
    """The People tab again, with what just happened on top."""
    from classeur.admin_telemetry import WINDOWS, dashboard  # it imports this module

    request.state.people_notice = notice
    return dashboard(request, tab="people", period=period if period in WINDOWS else "30d")


def invite(request: Request, name: Annotated[str, Form(max_length=120)] = "",
           email: Annotated[str, Form(max_length=254)] = "", admin: Annotated[bool, Form()] = False,
           ask_name: Annotated[bool, Form()] = False, period: Annotated[str, Form()] = "30d",
           lang: Annotated[Literal["en", "fr"], Form()] = "fr", csrf: Annotated[str, Form(max_length=128)] = ""):
    """A guest gets a team of their own; an admin joins the owner's team. `ask_name` is the waiting list's button: no
    name is typed here, the person gives theirs when they open the link."""
    _check_csrf(request, csrf)
    try:
        with connect_admin() as conn:
            token = accounts.invite(conn, name, email, admin=admin, team=request.state.team_id if admin else None,
                                    name_later=ask_name)
    except accounts.AccountError as e:
        return _answer(request, {"error": str(e)}, period)
    return _mailed(request, token, email, name.strip(), lang, period)


def new_link(request: Request, email: Annotated[str, Form(max_length=254)] = "", period: Annotated[str, Form()] = "30d",
             lang: Annotated[Literal["en", "fr"], Form()] = "fr", csrf: Annotated[str, Form(max_length=128)] = ""):
    _check_csrf(request, csrf)
    try:
        with connect_admin() as conn:
            token = accounts.reinvite(conn, email)
            row = conn.execute("select name from users where email = %s", (email.strip().lower(),)).fetchone()
    except accounts.AccountError as e:
        return _answer(request, {"error": str(e)}, period)
    return _mailed(request, token, email, (row["name"] if row else "") or "", lang, period)


def _mailed(request: Request, token: str, email: str, name: str, lang: str, period: str):
    """Email the link (the transaction has committed), then show it on screen whatever came of the email."""
    link, to = accounts.invite_link(token), email.strip().lower()
    mailed = emails.deliver("access", to, lang, link=link, name=name)
    return _answer(request, {"link": link, "for": to, "mailed": mailed}, period)


def set_plan(request: Request, team: Annotated[int, Form()] = 0, plan: Annotated[str, Form(max_length=32)] = "",
             until: Annotated[str, Form(max_length=32)] = "", period: Annotated[str, Form()] = "30d",
             csrf: Annotated[str, Form(max_length=128)] = ""):
    _check_csrf(request, csrf)
    parsed_until: datetime | None = None
    clean_plan = plan.strip().lower()
    if until.strip() and clean_plan not in ("", "auto"):
        try:
            parsed_until = datetime.strptime(until.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=UTC)
        except ValueError:
            return _answer(request, {"error": "Override end date must be YYYY-MM-DD."}, period)
    try:
        with connect_admin() as conn:
            updated = accounts.set_plan_override(conn, team, None if clean_plan in ("", "auto") else clean_plan,
                                                 until=parsed_until)
    except accounts.AccountError as e:
        return _answer(request, {"error": str(e)}, period)
    if updated["plan_override"] is None:
        return _answer(request, {"done": f"Cleared plan override for {updated['name']} (follows Polar)."}, period)
    if updated["plan_override_until"] is not None:
        date_str = updated["plan_override_until"].date().isoformat()
        return _answer(request, {"done": f"Set {updated['name']} to {updated['plan_override']} until {date_str}."}, period)
    return _answer(request, {"done": f"Set {updated['name']} to {updated['plan_override']}."}, period)


def remove(request: Request, team: Annotated[int, Form()] = 0, typed_name: Annotated[str, Form(max_length=200)] = "",
           period: Annotated[str, Form()] = "30d", csrf: Annotated[str, Form(max_length=128)] = ""):
    _check_csrf(request, csrf)
    if team == request.state.team_id:
        return _answer(request, {"error": "You can't remove your own team."}, period)
    try:
        with connect_admin() as conn:
            done = accounts.remove(conn, team, typed_name=typed_name)
    except accounts.AccountError as e:
        return _answer(request, {"error": str(e)}, period)
    return _answer(request, {"done": f"Removed {done['name']}: {done['documents']} document(s)."}, period)
