"""People and teams: invites, passwords and sessions for the web app, and the owner's command.

    python -m classeur.accounts invite "Camille" camille@example.com       # a new team; prints the invite link
    python -m classeur.accounts invite "Me" me@example.com --admin --team 1
    python -m classeur.accounts reinvite camille@example.com               # a fresh link (forgotten password)
    python -m classeur.accounts list
    python -m classeur.accounts remove <team id>

The command runs as the superuser (DATABASE_ADMIN_URL). The web app's part (sign_in, accept_invite, the sessions) runs
as classeur_app with no team set: these tables have no row rules, because sign-in comes before any team is known.
"""
import argparse
import base64
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys

from psycopg import Connection, errors

from classeur import billing, exports, telemetry, telemetry_store
from classeur.db import apply_schema, connect_admin, drop_agent_login, ensure_agent_login
from classeur.store import unlink_unused_files

MIN_PASSWORD = 10
MAX_PASSWORD = 1024         # hashing a megabyte on every try would be a way to stall the server
MAX_WRONG = 5               # wrong passwords in a row before the account locks
LOCK_MINUTES = 15
RESET_HOURS = 1             # a "Forgot your password?" link; an invite lasts the column's 14 days
MAX_NAME = 120
SIGNUPS_PER_HOUR = 300      # accounts sign-up may make in an hour, everyone together: room for a launch day
SIGNUPS_PER_NET_HOUR = 10   # the landing form's sign-ups from one network (IPv4 address or IPv6 /64) in an hour
_N, _R, _P = 2 ** 15, 8, 1  # scrypt: 32 MB and about 0.1 s per try


class WrongPassword(Exception):
    """An unknown address, a wrong password, an invite not used yet, or an account locked for LOCK_MINUTES after
    MAX_WRONG wrong passwords: the same answer for all four, so nobody learns which addresses have an account."""

    def __init__(self, reason: str = "wrong_password", *, user_id: int | None = None,
                 team_id: int | None = None, locked: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.user_id = user_id
        self.team_id = team_id
        self.locked = locked


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=2 ** 27)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32,
                             maxmem=2 ** 27)
    except ValueError:
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


_NOBODY = hash_password(secrets.token_urlsafe(16))  # checked for an unknown address, so it takes as long as a known one


def check_new_password(password: str) -> None:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"A password is at least {MIN_PASSWORD} characters.")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


# The web app's part: as classeur_app, before a team is known.

_USER = """select u.id, u.team_id, u.name, u.email, u.is_admin, u.first_visit_done, u.mail_in, u.lang, u.weekly_email, u.digest_every, u.nudge_email,
                  t.name as team_name, u.password_hash is not null as has_password,
                  t.plan_override, t.plan_override_until,
                  b.polar_customer_id, b.polar_subscription_id, b.polar_product_id,
                  b.plan as sub_plan, b.interval as sub_interval, b.status as sub_status,
                  b.cancel_at_period_end, b.current_period_end,
                  (select count(*) from users m where m.team_id = u.team_id) as team_members
           from users u join teams t on t.id = u.team_id left join team_billing b on b.team_id = t.id"""


def user_for_session(conn: Connection, token: str | None) -> dict | None:
    if not token:
        return None
    user = conn.execute(_USER + " join sessions s on s.user_id = u.id where s.token_hash = %s and s.expires_at > now()",
                        [token_hash(token)]).fetchone()
    if user:
        touch_last_seen(conn, user["id"])
    return user


def touch_last_seen(conn: Connection, user_id: int) -> None:
    """Marks the person as active now, at most every 5 minutes (one cheap guarded statement)."""
    conn.execute("update users set last_seen_at = now() where id = %s "
                 "and (last_seen_at is null or last_seen_at < now() - interval '5 minutes')", [user_id])


def user_for_mail_in(conn: Connection, local: str) -> dict | None:
    """Who owns this mail-in address (the part before the @), or None."""
    return conn.execute("select id, team_id, email from users where mail_in = %s", [local.strip().lower()]).fetchone()


def open_session(conn: Connection, user_id: int) -> str:
    """A new session for this person. Returns the cookie's value; only its SHA-256 is stored."""
    token = new_token()
    conn.execute("delete from sessions where expires_at <= now()")  # ponytail: every sign-in sweeps the expired ones
    conn.execute("insert into sessions (token_hash, user_id) values (%s, %s)", [token_hash(token), user_id])
    return token


def close_session(conn: Connection, token: str | None) -> None:
    if token:
        conn.execute("delete from sessions where token_hash = %s", [token_hash(token)])


def _verify_user_password(conn: Connection, row: dict | None, password: str) -> None:
    if len(password) > MAX_PASSWORD:
        raise WrongPassword("too_long")
    if row is None or row["password_hash"] is None:
        check_password(password, _NOBODY)
        raise WrongPassword("unknown" if row is None else "unaccepted",
                            user_id=row["id"] if row else None, team_id=row["team_id"] if row else None)
    if row["locked"]:
        check_password(password, _NOBODY)  # as slow as any other refusal
        raise WrongPassword("locked", user_id=row["id"], team_id=row["team_id"], locked=True)
    if not check_password(password, row["password_hash"]):
        now_locked = row["failed_logins"] + 1 >= MAX_WRONG
        # The fifth wrong one locks the account and starts the count again for after the lock.
        conn.execute(
            """update users set failed_logins = case when failed_logins + 1 >= %(max)s then 0 else failed_logins + 1 end,
                                locked_until = case when failed_logins + 1 >= %(max)s
                                                    then now() + make_interval(mins => %(minutes)s) else locked_until end
               where id = %(id)s""", {"max": MAX_WRONG, "minutes": LOCK_MINUTES, "id": row["id"]})
        raise WrongPassword("locked" if now_locked else "wrong_password",
                            user_id=row["id"], team_id=row["team_id"], locked=now_locked)
    conn.execute("update users set failed_logins = 0, locked_until = null where id = %s", [row["id"]])


def sign_in(conn: Connection, email: str, password: str) -> int:
    """The person's id, or WrongPassword. After MAX_WRONG wrong passwords in a row nobody signs in to that account
    for LOCK_MINUTES, the right password included."""
    addr = email.strip().lower()
    auth_error: WrongPassword | None = None
    with conn.transaction():
        row = conn.execute(
            """select id, team_id, password_hash, failed_logins, locked_until > now() as locked
               from users where email = %s for update""",
            [addr],
        ).fetchone()
        if row is not None:
            try:
                _verify_user_password(conn, row, password)
                return row["id"]
            except WrongPassword as exc:
                # Let the transaction commit the updated failed_logins / locked_until before re-raising.
                auth_error = exc
    if auth_error is not None:
        raise auth_error
    _verify_user_password(conn, None, password)
    raise AssertionError("unreachable")


def invite_for(conn: Connection, token: str) -> dict | None:
    """Who an invite link is for, while it can still be used. `reset` says the person already has a password."""
    return conn.execute(
        """select u.id, u.name, u.email, u.password_hash is not null as reset
           from invites i join users u on u.id = i.user_id
           where i.token_hash = %s and i.used_at is null and i.expires_at > now()""", [token_hash(token)]).fetchone()


def accept_invite(conn: Connection, token: str, password: str, name: str = "") -> int | None:
    """Uses the invite once: sets the password and ends the person's old sessions. Someone invited from the waiting
    list has no name yet and gives it here; anyone else's `name` is ignored. Their id, or None for a link that was
    used, has expired or never existed. Raises ValueError for a password that is too short or a name that is missing,
    and the link stays good."""
    check_new_password(password)
    name = " ".join(name.split())
    with conn.transaction():
        invite = conn.execute("""select i.user_id, u.name from invites i join users u on u.id = i.user_id
                                 where i.token_hash = %s and i.used_at is null and i.expires_at > now()
                                 for update of i""", [token_hash(token)]).fetchone()
        if invite is None:
            return None
        if not invite["name"]:
            if not 1 <= len(name) <= MAX_NAME:
                raise ValueError("Tell us your name." if not name else f"A name is at most {MAX_NAME} characters.")
            if "@" in name:  # a password manager fills the address in, taking the field for the username
                raise ValueError("Your name, not your email address.")
            conn.execute("select name_invited(%s, %s)", [invite["user_id"], name])
        conn.execute("update users set password_hash = %s, failed_logins = 0, locked_until = null where id = %s",
                     [hash_password(password), invite["user_id"]])
        conn.execute("update invites set used_at = now() where user_id = %s and used_at is null", [invite["user_id"]])
        conn.execute("delete from sessions where user_id = %s", [invite["user_id"]])
        conn.execute("update oauth_grants set revoked_at = now() where user_id = %s and revoked_at is null",
                     [invite["user_id"]])
        conn.execute("delete from app_sign_ins where user_id = %s", [invite["user_id"]])
    return invite["user_id"]


def first_visit_done(conn: Connection, user_id: int) -> None:
    conn.execute("update users set first_visit_done = true where id = %s", [user_id])


def set_lang(conn: Connection, user_id: int, lang: str) -> None:
    if lang not in ("en", "fr"):
        raise ValueError(f"unsupported language: {lang}")
    conn.execute("update users set lang = %s where id = %s", [lang, user_id])


def set_nudge_email(conn: Connection, user_id: int, on: bool) -> None:
    conn.execute("update users set nudge_email = %s where id = %s", [bool(on), user_id])


def set_weekly_email(conn: Connection, user_id: int, on: bool, every: str | None = None) -> None:
    """The summary email on or off and, when given, its rhythm ('week' or 'month')."""
    conn.execute("update users set weekly_email = %s, digest_every = coalesce(%s, digest_every) where id = %s",
                 [bool(on), every, user_id])


def session_user(conn: Connection, user_id: int) -> dict:
    return conn.execute(_USER + " where u.id = %s", [user_id]).fetchone()


# The owner's command: as the superuser.

class AccountError(Exception):
    """Something the owner asked for that cannot be done, in words for the terminal."""


def _new_invite(conn: Connection, user_id: int, *, hours: int | None = None) -> str:
    """A fresh link for the person. It lasts `hours`, or the column's 14 days when None."""
    token = new_token()
    conn.execute("delete from invites where user_id = %s and used_at is null", [user_id])  # only the newest link works
    if hours is None:
        conn.execute("insert into invites (token_hash, user_id) values (%s, %s)", [token_hash(token), user_id])
    else:
        conn.execute("""insert into invites (token_hash, user_id, expires_at)
                        values (%s, %s, now() + make_interval(hours => %s))""", [token_hash(token), user_id, hours])
    return token


def invite(conn: Connection, name: str, email: str, *, admin: bool = False, team: int | None = None,
           name_later: bool = False) -> str:
    """Makes the person, their team (unless `team` names an existing one) and the team's model login. Returns the
    invite token. With `name_later` the name may be left out: the person gives it when they use the link
    (accept_invite), and their team goes by their address until then."""
    name, email = name.strip(), email.strip().lower()
    if "@" not in email or not (name or name_later):
        raise AccountError("An invite needs a name and an email address.")
    with conn.transaction():
        if team is None:
            team = conn.execute("insert into teams (name) values (%s) returning id", [name or email]).fetchone()["id"]
        elif not conn.execute("select 1 from teams where id = %s", [team]).fetchone():
            raise AccountError(f"There is no team {team}.")
        try:
            with conn.transaction():
                user = conn.execute(
                    "insert into users (team_id, name, email, is_admin) values (%s, %s, %s, %s) returning id",
                    [team, name, email, admin]).fetchone()["id"]
        except errors.UniqueViolation as e:
            raise AccountError(f"{email} already has an account: use `reinvite {email}` for a fresh link.") from e
        ensure_agent_login(conn, team)
        return _new_invite(conn, user)


def reinvite(conn: Connection, email: str) -> str:
    """A fresh link for someone who forgot their password. Using it sets a new password and ends their sessions; until
    then the old password still works."""
    user = conn.execute("select id from users where email = %s", [email.strip().lower()]).fetchone()
    if user is None:
        raise AccountError(f"Nobody has the address {email}.")
    with conn.transaction():
        return _new_invite(conn, user["id"])


def reset(conn: Connection, email: str) -> str | None:
    """The self-serve "Forgot your password?": a link that lasts RESET_HOURS and replaces the person's older one, or
    None for an address nobody has. Like reinvite, the old password works until the link is used."""
    user = conn.execute("select id from users where email = %s", [email.strip().lower()]).fetchone()
    if user is None:
        return None
    with conn.transaction():
        activated = conn.execute(
            "select (password_hash is not null or google_sub is not null) as p from users where id = %s",
            [user["id"]],
        ).fetchone()["p"]
        return _new_invite(conn, user["id"], hours=RESET_HOURS if activated else None)


def list_accounts(conn: Connection) -> list[dict]:
    rows = conn.execute(
        """select t.id as team, t.name as team_name, t.plan_override, t.plan_override_until,
                  b.polar_customer_id, b.plan as sub_plan, b.interval as sub_interval,
                  b.status as sub_status, b.cancel_at_period_end, b.current_period_end,
                  u.id as user_id, u.name, u.email, u.is_admin,
                  case when u.id is null then 'nobody yet'
                       when u.password_hash is not null or u.google_sub is not null then 'active'
                       when exists (select from invites i where i.user_id = u.id and i.used_at is null
                                    and i.expires_at > now()) then 'invited'
                       else 'invite expired' end as state,
                  (select count(*) from documents d where d.team_id = t.id and d.parent_id is null) as documents
           from teams t left join team_billing b on b.team_id = t.id
           left join users u on u.team_id = t.id order by t.id, u.id""").fetchall()
    for row in rows:
        plan, source = billing.effective_plan(
            row["plan_override"], row["plan_override_until"], row["sub_plan"], row["sub_status"]
        )
        row["plan"] = plan
        row["plan_source"] = source
    return rows


def set_plan_override(conn: Connection, team: int, plan: str | None, *, until: datetime | None = None) -> dict:
    """Sets or clears a manual plan override on a team. None returns the team to Polar/Free."""
    clean = (plan or "").strip().lower() or None
    if clean == "auto":
        clean = None
    if clean is not None and clean not in billing.PLANS:
        raise AccountError("Plan must be free, essential, pro, or auto.")
    if clean is None:
        until = None
    elif until is not None:
        until = until.replace(tzinfo=UTC) if until.tzinfo is None else until.astimezone(UTC)
        if until <= datetime.now(UTC):
            raise AccountError("Override end date must be in the future.")
    row = conn.execute(
        "update teams set plan_override = %s, plan_override_until = %s where id = %s "
        "returning id, name, plan_override, plan_override_until",
        [clean, until, team],
    ).fetchone()
    if row is None:
        raise AccountError(f"There is no team {team}.")
    telemetry.record("billing.plan_override_set", team_id=team, plan_override=clean,
                     plan_override_until=until.isoformat() if until else None)
    return row


def valid_email(email: str) -> str:
    """The address as it is stored, or AccountError."""
    email = email.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise AccountError("That does not look like an email address.")
    return email


def sign_up(conn: Connection, email: str) -> str | None:
    """The landing page's sign-up, as the superuser: a team of their own with no name and no password yet, and the token
    of the link that sets both (opening it is what proves the address). None when the address already has an account."""
    if conn.execute("select 1 from users where email = %s", [email]).fetchone():
        return None
    try:
        return invite(conn, "", email, name_later=True)
    except AccountError:  # the same address signed up a moment ago, in another request
        return None


class GoogleLinkRefused(Exception):
    """The address has an account Google may not step into: another Google account is already linked to it, or Google
    cannot prove the person holds the address (google.owns_address)."""


def google_user(conn: Connection, sub: str, email: str, name: str = "", *, may_link: bool = True) -> int | None:
    """Who "Continue with Google" signs in, as the superuser: the person with this Google ID, else the person with this
    address, who gets the Google ID added, their unused emailed link used up and Google's name if they had none yet.
    None for nobody; GoogleLinkRefused when the address has an account this Google account may not take."""
    row = conn.execute("select id from users where google_sub = %s", [sub]).fetchone()
    if row:
        return row["id"]
    with conn.transaction():
        row = conn.execute("select id, google_sub from users where email = %s for update", [email]).fetchone()
        if row is None:
            return None
        if row["google_sub"] is not None or not may_link:
            raise GoogleLinkRefused()
        conn.execute("update users set google_sub = %s where id = %s", [sub, row["id"]])
        conn.execute("update invites set used_at = now() where user_id = %s and used_at is null", [row["id"]])
        if name:
            conn.execute("select name_invited(%s, %s)", [row["id"], name[:MAX_NAME]])  # only fills an empty name
    return row["id"]


def google_sign_up(conn: Connection, sub: str, email: str, name: str, *, may_link: bool = True) -> int:
    """A new person and their team from "Continue with Google", as the superuser. Made like the sign-up form's, with
    Google's name (or none yet) and the link used at once, so they count as signed up from now."""
    name = name[:MAX_NAME]
    try:
        token = invite(conn, name, email, name_later=not name)
    except AccountError:  # the same address arrived a moment ago, in another request
        found = google_user(conn, sub, email, name, may_link=may_link)
        if found is None:
            raise GoogleLinkRefused() from None
        return found
    with conn.transaction():
        user = conn.execute("update invites set used_at = now() where token_hash = %s returning user_id",
                            [token_hash(token)]).fetchone()["user_id"]
        conn.execute("update users set google_sub = %s where id = %s", [sub, user])
    return user


def waiting(conn: Connection) -> list[dict]:
    """Who asked for an invite before sign-up was open and has not been given one, oldest first. The owner's: the
    app's login can't read it."""
    return conn.execute("""select w.email, w.lang, w.created_at from waitlist w
                           where not exists (select from users u where u.email = w.email)
                           order by w.created_at""").fetchall()


def remove(conn: Connection, team: int, *, typed_name: str) -> dict:
    """Deletes the team: its people, every row it owns, its model login, and each stored file no other team still
    holds. `typed_name` must be the team's name, typed back."""
    row = conn.execute("select name from teams where id = %s", [team]).fetchone()
    if row is None:
        raise AccountError(f"There is no team {team}.")
    if typed_name.strip() != row["name"]:
        raise AccountError("The name does not match: nothing was removed.")
    try:
        billing.revoke_team_subscription(conn, team)
    except billing.BillingError as e:
        raise AccountError(str(e)) from e
    with conn.transaction():
        files = [r["sha256"] for r in conn.execute("select distinct sha256 from documents where team_id = %s", [team])]
        made = exports.team_export_ids(conn, team)
        documents = conn.execute("select count(*) as n from documents where team_id = %s", [team]).fetchone()["n"]
        conn.execute("delete from waitlist where email in (select email from users where team_id = %s)", [team])
        conn.execute("delete from teams where id = %s", [team])  # everything the team owns goes with it
        drop_agent_login(conn, team)
    files_deleted = unlink_unused_files(conn, files)
    exports.unlink_exports(made)
    with suppress(OSError, sqlite3.Error):
        telemetry_store.purge_actor(team_id=team)
    return {"team": team, "name": row["name"], "documents": documents, "files_deleted": files_deleted}


def delete_own_account(conn: Connection, user_id: int, *, password: str = "", email: str = "") -> dict:
    """Closes the signed-in person's account after checking their current password, or their address typed back when
    they have no password (they came in with Google). Runs as the superuser.
    When they are the last member of their team, the entire team (documents, extracted records, stored files, model
    login) is erased too; in a shared team, only their login, sessions, invites and waitlist entry are removed."""
    row = conn.execute(
        """select id, team_id, email, is_admin, password_hash, failed_logins, locked_until > now() as locked
           from users where id = %s""",
        [user_id],
    ).fetchone()
    if row is None:
        raise AccountError("This account no longer exists.")
    if row["password_hash"] is not None:
        _verify_user_password(conn, row, password)
    elif email.strip().lower() != row["email"]:
        raise WrongPassword("wrong_email", user_id=row["id"], team_id=row["team_id"])

    team_id = row["team_id"]
    # Pre-flight before revoking any live Polar subscription so a refused deletion never cancels billing.
    if row["is_admin"] and len(conn.execute("select id from users where is_admin").fetchall()) <= 1:
        raise AccountError("You are the only admin. Add another admin before closing this account.")
    if len(conn.execute("select id from users where team_id = %s", [team_id]).fetchall()) <= 1:
        billing.revoke_team_subscription(conn, team_id)

    with conn.transaction():
        if conn.execute("select 1 from teams where id = %s for update", [team_id]).fetchone() is None:
            raise AccountError("This account no longer exists.")
        current = conn.execute("select id, email, is_admin from users where id = %s for update", [user_id]).fetchone()
        if current is None:
            raise AccountError("This account no longer exists.")
        if current["is_admin"]:
            admins = conn.execute("select id from users where is_admin for update").fetchall()
            if len(admins) <= 1:
                raise AccountError("You are the only admin. Add another admin before closing this account.")
        members = conn.execute("select id from users where team_id = %s for update", [team_id]).fetchall()
        conn.execute("delete from waitlist where email = %s", [current["email"]])
        made: list[str] = []
        if len(members) <= 1:
            files = [r["sha256"] for r in conn.execute("select distinct sha256 from documents where team_id = %s", [team_id])]
            made = exports.team_export_ids(conn, team_id)
            documents = conn.execute("select count(*) as n from documents where team_id = %s", [team_id]).fetchone()["n"]
            conn.execute("delete from teams where id = %s", [team_id])
            drop_agent_login(conn, team_id)
            scope = "team"
        else:
            conn.execute("delete from users where id = %s", [user_id])
            files, documents, scope = [], 0, "user"

    files_deleted = unlink_unused_files(conn, files) if scope == "team" else 0
    exports.unlink_exports(made)
    with suppress(OSError, sqlite3.Error):
        if scope == "team":
            telemetry_store.purge_actor(team_id=team_id, user_id=user_id)
        else:
            telemetry_store.purge_actor(user_id=user_id)
    return {"status": "deleted", "scope": scope, "documents": documents, "files_deleted": files_deleted}


def public_url(path: str) -> str:
    """The instance's own URL for links, redirects and the OAuth issuer: APP_URL when set (an HTTP-only LAN
    install or a non-standard port), else https://<first PUBLIC_HOSTS>, else localhost. Same order as emails._site."""
    if url := os.environ.get("APP_URL", "").strip().rstrip("/"):
        return f"{url}{path}"
    hosts = [h.strip() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()]
    return f"https://{hosts[0]}{path}" if hosts else f"http://localhost:8000{path}"


def invite_link(token: str) -> str:
    return public_url(f"/invite/{token}")


def main(argv: list[str] | None = None, *, ask=input) -> int:
    p = argparse.ArgumentParser(prog="python -m classeur.accounts", description="Invite and remove guests.")
    sub = p.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("invite", help="make a person and their team; prints the invite link")
    inv.add_argument("name")
    inv.add_argument("email")
    inv.add_argument("--admin", action="store_true", help="may open the GPU pages")
    inv.add_argument("--team", type=int, help="join this existing team instead of making a new one")
    fresh = sub.add_parser("reinvite", help="a fresh link for someone who forgot their password")
    fresh.add_argument("email")
    sub.add_parser("list", help="every team and person")
    plan_cmd = sub.add_parser("plan", help="set or clear a team's manual plan override")
    plan_cmd.add_argument("team", type=int)
    plan_cmd.add_argument("plan", choices=["auto", "free", "essential", "pro"])
    plan_window = plan_cmd.add_mutually_exclusive_group()
    plan_window.add_argument("--days", type=int, help="expire the override after N days")
    plan_window.add_argument("--until", help="expire the override at the end of YYYY-MM-DD (UTC)")
    rm = sub.add_parser("remove", help="delete a team, its documents and its files")
    rm.add_argument("team", type=int)
    a = p.parse_args(argv)
    try:
        with connect_admin() as conn:
            apply_schema(conn)  # a new server's first command runs before any app has started (digest-checked: cheap)
            if a.command == "invite":
                print(invite_link(invite(conn, a.name, a.email, admin=a.admin, team=a.team)))
            elif a.command == "reinvite":
                print(invite_link(reinvite(conn, a.email)))
            elif a.command == "list":
                rows = list_accounts(conn)
                print(f"{'team':>4}  {'name':<24}  {'email':<32}  {'admin':<5}  {'state':<14}  {'plan':<12}  documents")
                for r in rows:
                    tag = r["plan"] if r["plan_source"] == "free" else f"{r['plan']}({r['plan_source']})"
                    print(f"{r['team']:>4}  {(r['name'] or r['team_name']):<24}  {(r['email'] or ''):<32}  "
                          f"{'yes' if r['is_admin'] else '':<5}  {r['state']:<14}  {tag:<12}  {r['documents']}")
            elif a.command == "plan":
                until = None
                if a.days is not None:
                    if a.plan == "auto":
                        raise AccountError("Cannot combine 'auto' with --days.")
                    if a.days <= 0:
                        raise AccountError("--days must be positive.")
                    until = datetime.now(UTC) + timedelta(days=a.days)
                elif a.until is not None:
                    if a.plan == "auto":
                        raise AccountError("Cannot combine 'auto' with --until.")
                    try:
                        day = datetime.strptime(a.until.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=UTC)
                    except ValueError as e:
                        raise AccountError("--until must be in YYYY-MM-DD format.") from e
                    until = day
                updated = set_plan_override(conn, a.team, None if a.plan == "auto" else a.plan, until=until)
                if updated["plan_override"] is None:
                    print(f"Team {updated['id']} ({updated['name']}): plan override cleared (follows Polar).")
                elif updated["plan_override_until"] is not None:
                    print(f"Team {updated['id']} ({updated['name']}): plan override set to {updated['plan_override']} "
                          f"until {updated['plan_override_until'].date().isoformat()}.")
                else:
                    print(f"Team {updated['id']} ({updated['name']}): plan override set to {updated['plan_override']}.")
            elif a.command == "remove":
                row = conn.execute("select name from teams where id = %s", [a.team]).fetchone()
                if row is None:
                    raise AccountError(f"There is no team {a.team}.")
                typed = ask(f"This deletes team {a.team} ({row['name']}), its documents and its files, for good.\n"
                            "Type the team's name to go on: ")
                done = remove(conn, a.team, typed_name=typed)
                print(f"Removed team {done['team']} ({done['name']}): {done['documents']} document(s), "
                      f"{done['files_deleted']} stored file(s) deleted.")
    except AccountError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
