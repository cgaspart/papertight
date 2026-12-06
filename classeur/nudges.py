"""Nudge emails that bring stalled sign-ups back to their first answer: which one, if any, is due to a person now.

Read on the superuser connection, so every query filters on the person's team itself (no row rules there)."""
from datetime import UTC, date, datetime, timedelta
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

import argparse
import os
import re
import sys
from pathlib import Path
from html import escape
from urllib.parse import quote

from psycopg import Connection

from classeur import accounts, emails, telemetry, weekly, weekly_actions
from classeur.db import connect_admin
from classeur.nudge_copy import COPY
from classeur.readers.mail import mail_in_domain

PARIS = ZoneInfo("Europe/Paris")

# Dates someone could miss. Any other `*_deadline` counts too; no payment_* ever does (invoice-only teams get nothing).
DEADLINES = ("notice_deadline", "contract_ends", "return_deadline", "refund_deadline", "warranty_ends")
ONBOARDING = ("1a", "1b", "1c", "2a")  # at most 4 sent, and none once the team has asked a question
SPACED = (*ONBOARDING, "4a")  # at most one of these every 3 days
# Situation 1: each email, the one it follows, and how long after sign-up at the earliest.
SERIES = (("1a", None, timedelta(hours=20)), ("1b", "1a", timedelta(days=4)), ("1c", "1b", timedelta(days=10)))


class Due(TypedDict):
    email: str
    dedupe_key: str
    fact: dict | None  # the current_facts row plus document_id, filename and page
    document: dict | None  # filed: id, filename and the filenames of every attachment of that reply
    remind_on: date | None


def is_deadline(predicate: str) -> bool:
    return predicate in DEADLINES or (predicate.endswith("_deadline") and not predicate.startswith("payment"))


# The team's facts with a stable key that nobody marked done, with the document and page they come from.
_FACTS = """select f.*, r.document_id, d.filename, e.page
            from current_facts f join records r on r.id = f.record_id join documents d on d.id = r.document_id
                 join elements e on e.id = f.source
            where r.team_id = %(team)s and f.stable_key is not null
              and not exists (select 1 from dismissals x where x.team_id = %(team)s and x.kind = 'done'
                              and x.fact_key = f.stable_key)"""


def _deadline_fact(admin: Connection, user: dict, today: date) -> dict | None:
    """The earliest deadline at least 7 days ahead that this person hasn't had a 2a or 4a about."""
    # ponytail: current_facts is worked out over every team on this connection; filter facts by team first if it slows.
    return admin.execute(
        _FACTS + """ and (f.predicate = any(%(deadlines)s) or (f.predicate ~ '_deadline$' and f.predicate !~ '^payment'))
                     and (f.happens_at at time zone 'UTC')::date >= %(from)s
                     and not exists (select 1 from nudge_emails n where n.user_id = %(user)s
                                     and n.dedupe_key in ('2a:' || f.stable_key, '4a:' || f.stable_key))
                   order by f.happens_at, f.id limit 1""",
        {"team": user["team_id"], "user": user["id"], "deadlines": list(DEADLINES), "from": today + timedelta(days=7)},
    ).fetchone()


def _remind_on(happens: date, today: date) -> date | None:
    """30 days before, or 7 days before when it's 15–30 days away; no reminder at 14 days or fewer."""
    days = (happens - today).days
    return happens - timedelta(days=30 if days > 30 else 7) if days >= 15 else None


def _about(email: str, fact: dict, today: date) -> Due:
    return Due(email=email, dedupe_key=f"{email}:{fact['stable_key']}", fact=fact, document=None,
               remind_on=_remind_on(fact["happens_at"].astimezone(UTC).date(), today))


def _newest_document(admin: Connection, team_id: int) -> dict | None:
    """The team's newest upload (id, filename), or None when it has none."""
    return admin.execute("""select id, filename from documents where team_id = %s and parent_id is null
                            order by created_at desc, id desc limit 1""", [team_id]).fetchone()


def _quiet(admin: Connection, team_id: int, now: datetime) -> bool:
    """Nobody on the team has used the app or asked a question for 7 days."""
    return admin.execute(
        """select not exists (select 1 from users u where u.team_id = %(team)s
                              and coalesce(u.last_seen_at, u.created_at) > %(since)s)
                  and not exists (select 1 from questions q where q.team_id = %(team)s and q.asked_at > %(since)s)
                  as quiet""",
        {"team": team_id, "since": now - timedelta(days=7)}).fetchone()["quiet"]


def next_for(admin: Connection, user: dict, now: datetime) -> Due | None:
    """The one nudge email due to this person now, or None. The rules are checked in order; the first match wins."""
    today = now.astimezone(PARIS).date()
    me = admin.execute("""select last_seen_at, exists (select 1 from questions q where q.team_id = %s) as won
                          from users where id = %s""", [user["team_id"], user["id"]]).fetchone()
    if me["last_seen_at"] is not None and me["last_seen_at"] > now - timedelta(hours=2):
        return None  # using the app right now
    rows = admin.execute("""select email, dedupe_key, status, sent_at from nudge_emails
                            where user_id = %s and email = any(%s)""", [user["id"], list(SPACED)]).fetchall()
    claimed = {r["dedupe_key"] for r in rows}  # sending, failed or limited too: the send loop retries those itself
    sent = [r for r in rows if r["status"] == "sent"]
    if any(r["sent_at"] > now - timedelta(days=3) for r in sent):
        return None

    if me["won"]:  # 4a: the whole team quiet for 7 days, and a date ahead they haven't heard about
        if any(r["email"] == "4a" and r["sent_at"] > now - timedelta(days=14) for r in sent):
            return None
        fact = _quiet(admin, user["team_id"], now) and _deadline_fact(admin, user, today)
        return _about("4a", fact, today) if fact else None

    if sum(r["email"] in ONBOARDING for r in sent) >= 4:
        return None
    if fact := _deadline_fact(admin, user, today):
        return _about("2a", fact, today)
    if _newest_document(admin, user["team_id"]):
        return None  # 1a–1c are for teams with nothing uploaded yet

    sent_at = {r["email"]: r["sent_at"] for r in sent}
    for email, after, wait in SERIES:
        if email in claimed:
            continue
        if after and after not in sent_at:
            return None  # the one before hasn't gone out yet
        start = user["created_at"] + wait
        if after:
            start = max(start, sent_at[after] + timedelta(days=3))
        return Due(email=email, dedupe_key=email, fact=None, document=None, remind_on=None) if now >= start else None
    return None


def reminders_due(admin: Connection, user: dict, today: date) -> list[Due]:
    """2b: the reminder each sent 2a or 4a promised, from its day on, while the date is ahead and not marked done.
    It goes even after the win, because the email promised it."""
    rows = admin.execute(
        _FACTS + """ and f.stable_key in (select substr(n.dedupe_key, 4) from nudge_emails n
                                          where n.user_id = %(user)s and n.email in ('2a', '4a') and n.status = 'sent'
                                            and n.remind_on <= %(today)s)
                     and not exists (select 1 from nudge_emails b where b.user_id = %(user)s
                                     and b.dedupe_key = '2b:' || f.stable_key)
                     and (f.happens_at at time zone 'UTC')::date >= %(today)s
                   order by f.happens_at, f.id""",
        {"team": user["team_id"], "user": user["id"], "today": today},
    ).fetchall()
    return [Due(email="2b", dedupe_key=f"2b:{f['stable_key']}", fact=f, document=None, remind_on=None) for f in rows]


# --- The emails: fixed copy plus the person's stored data; no model call. ---

def ask_link(question: str, filename: str) -> str:
    return accounts.public_url("/chat?q=" + quote(f"{question} ({filename})"))


def _localize(fact: dict, lang: str) -> tuple[str, str]:
    """(title, value) in the person's language, from the translations extraction already stored (no model call, so
    no connection needed); the stored English otherwise."""
    fr = (fact.get("translations") or {}).get("fr") or {}
    if lang == "fr" and (fr.get("title") or "").strip():
        return fr["title"].strip(), (fr.get("description") or "").strip() or fr["title"].strip()
    return fact["title"], fact.get("value") or fact["title"]


def _question(predicate: str, lang: str) -> str:
    qs = COPY[lang]["questions"]
    return qs.get(predicate) or qs["_deadline"]


def _fill(tpl: str, **data: str) -> tuple[str, str]:
    """(html, text) of a copy line: data escaped for html, <b> and <i> from the copy kept, dropped in the text."""
    return tpl.format(**{k: escape(str(v)) for k, v in data.items()}), re.sub(r"</?[bi]>", "", tpl.format(**data))


class _Mail:
    """One email's card (html) and plain-text blocks, built block by block."""

    def __init__(self):
        self.html: list[str] = []
        self.text: list[str] = []
        self.colon = ":"

    def p(self, tpl: str, **data):
        h, t = _fill(tpl, **data)
        self.html.append(emails._p(h))
        self.text.append(t)

    def bullets(self, items: list[tuple[str, str]]):
        """One list from (html, text) pairs, as _fill makes them."""
        lis = "".join(f'<li style="margin:0 0 6px">{h}</li>' for h, _ in items)
        self.html.append(f'<ul class="pt-ink" style="margin:0 0 16px;padding:0 0 0 20px;font-family:{emails._FONT};'
                         f'font-size:16px;line-height:25px;color:#0f172a">{lis}</ul>')
        self.text.append("\n".join(f"- {t}" for _, t in items))

    def big(self, value: str):
        self.html.append(emails._p(f"<strong>{escape(value)}</strong>", size=18))
        self.text.append(value)

    def link(self, label: str, href: str):
        self.html.append(emails._p(
            f'<a class="pt-ink" href="{escape(href)}" style="color:#0f172a;font-weight:600;text-decoration:underline">'
            f'{escape(label)}</a>', size=15))
        self.text.append(f"{label}{self.colon} {href}")

    def button(self, label: str, href: str):
        self.html.append(emails.button(href, label))
        self.text.append(f"{label}{self.colon} {href}")


def render(due: Due, user: dict, links: dict[str, str], *, today: date | None = None) -> tuple[str, str, str]:
    """(subject, text, html) for one nudge email."""
    lang = "fr" if user.get("lang") == "fr" else "en"
    c, kind = COPY[lang], due["email"]
    k = c[kind]
    m, fact, doc = _Mail(), due["fact"], due["document"]
    colon = "\u00a0:" if lang == "fr" else ":"
    m.colon = colon
    long = lambda d: weekly.format_long_date(str(d), lang)  # noqa: E731
    upload = links.get("upload", "")

    def finish(subject: str, title: str, preheader: str) -> tuple[str, str, str]:
        footer, privacy = emails.privacy_footer(lang)
        blocks = [f"{title}\n\n" + "\n\n".join(m.text), privacy]
        if kind != "filed":
            footer.append(escape(c["unsub_why"]) + f' <a class="pt-soft" href="{escape(links["unsubscribe"])}" '
                          f'style="color:#50607a;text-decoration:underline">{escape(c["unsub"])}</a>')
            blocks.append(f'{c["unsub_why"]}\n{c["unsub"]}{colon} {links["unsubscribe"]}')
        card = emails._h1(escape(title)) + "".join(m.html)
        return subject, "\n\n".join(blocks), emails.shell(lang, subject, preheader, card, footer)

    if kind in ("1a", "1b", "1c"):
        for line in k["intro"]:
            m.p(line, date=long(links.get("signed_up") or user["created_at"].date()))
        if k.get("example"):
            m.p(k["example"])
        if k.get("bullets"):
            m.bullets([_fill(item) for item in k["bullets"]])
        m.button(c["upload"], upload)
        for line in k["outro"]:
            m.p(line)
        return finish(k["subject"], k["title"], k["pre"])

    if kind == "filed" and len(names := doc.get("filenames") or ()) > 1:  # one reply, several attachments
        m.p(k["body_n"], n=len(names))
        m.bullets([_fill("<i>{filename}</i>", filename=name) for name in names])
        m.button(k["open_n"], links["document"])
        return finish(k["subject_n"].format(n=len(names)), k["title"], _fill(k["body_n"], n=len(names))[1])

    if kind == "filed":
        ask = links.get("ask") or ask_link(c["whats_in"], doc["filename"])
        m.p(k["body"], filename=doc["filename"])
        m.button(c["open_it"], links["document"])
        m.link(c["whats_in"], ask)
        return finish(k["subject"].format(filename=doc["filename"]), k["title"], _fill(k["body"], filename=doc["filename"])[1])

    # 2a, 4a, 2b: one date from the person's own document
    title, value = _localize(fact, lang)
    happens = fact["happens_at"].astimezone(UTC).date()
    ask = links.get("ask") or ask_link(_question(fact["predicate"], lang), fact["filename"])
    page = fact.get("page")
    if kind == "2b":
        n = (happens - (today or datetime.now(UTC).date())).days
        heading = (k["title_0"] if n == 0 else k["title_1"] if n == 1 else k["title"]).format(title=title, n=n)
        m.big(value)
        m.p(k["from"] if page else k["from_nopage"], filename=fact["filename"], page=page)
        first = _fill(k["from"] if page else k["from_nopage"], filename=fact["filename"], page=page)[1]
    else:
        heading = k["title"].format(title=title)
        m.p(k["read"], filename=fact["filename"])
        m.big(value)
        if page:
            m.p(c["page"], page=page)
        if due["remind_on"]:
            m.p(c["remind"], date=long(due["remind_on"]))
        first = _fill(k["read"], filename=fact["filename"])[1]
    m.link(_question(fact["predicate"], lang), ask)
    m.button(c["open_doc"], links["document"])
    return finish(k["subject"].format(title=title, date=long(happens)), heading, first)


# --- Sending: a loop every 10 minutes (weekly.run_forever) claims each row before its email goes. ---

WINDOW = (15, 18)  # Paris hours: every email but `filed` goes from 15:00 to 17:59
_USERS = "select u.id, u.team_id, u.email, u.lang, u.name, u.created_at, u.mail_in from users u"
# Rows worth another try: failed (4 tries in all), limited (on a later Paris day, once), or sending for 15 minutes
# (a dead loop; after 24 h it's given up at the start of a run, as Resend's idempotency key no longer guards a resend).
_RETRY = """((n.status = 'failed' and n.attempts < 4)
             or (n.status = 'limited' and (n.last_attempt_at is null or (n.last_attempt_at at time zone 'Europe/Paris')::date
                                                                        < (%(now)s at time zone 'Europe/Paris')::date))
             or (n.status = 'sending' and n.attempts < 4 and n.last_attempt_at < %(now)s - interval '15 minutes'))"""
# A nudge waits while another went out in the last 3 days; _again checks next_for's other rules once it's claimed.
_STILL_DUE = """n.user_id = %(user)s and n.email = any(%(spaced)s)
                and not exists (select 1 from nudge_emails s where s.user_id = n.user_id and s.email = any(%(spaced)s)
                                and s.status = 'sent' and s.sent_at > %(now)s - interval '3 days')"""


def teams_enabled() -> list[int] | Literal["all"]:
    """NUDGE_EMAIL_TEAMS: empty is off, "all" is every team, otherwise comma/space-separated team ids."""
    raw = (os.environ.get("NUDGE_EMAIL_TEAMS") or "").strip()
    return "all" if raw.lower() == "all" else [int(p) for p in raw.replace(",", " ").split() if p.isdigit()]


def reply_address(mail_in: str, nudge_id: int) -> str:
    return f"{mail_in}+n{nudge_id}@{mail_in_domain()}"


def _doc_id(due: Due) -> int | None:
    return due["fact"]["document_id"] if due["fact"] else (due["document"] or {}).get("id")


def _claim(admin: Connection, user: dict, due: Due, now: datetime) -> dict | None:
    """The new row for `due`, or None when another loop (or an earlier run) already has one."""
    return admin.execute(
        """insert into nudge_emails (team_id, user_id, email, dedupe_key, fact_key, document_id, remind_on, status,
                                     attempts, last_attempt_at)
           values (%s, %s, %s, %s, %s, %s, %s, 'sending', 1, %s)
           on conflict (user_id, dedupe_key) do nothing returning *""",
        [user["team_id"], user["id"], due["email"], due["dedupe_key"], due["fact"] and due["fact"]["stable_key"],
         _doc_id(due), due["remind_on"], now]).fetchone()


def _retry(admin: Connection, where: str, params: dict, now: datetime, limit: str = "") -> list[dict]:
    """Claims the queued rows and the ones worth another try that `where` picks, for this loop alone."""
    return admin.execute(
        f"""update nudge_emails r set status = 'sending', attempts = r.attempts + 1, last_attempt_at = %(now)s
            from (select n.id, n.status from nudge_emails n where {where} and (n.status = 'queued' or {_RETRY})
                  order by n.id {limit} for update skip locked) o
            where r.id = o.id
            returning r.*, o.status as was""", {**params, "now": now}).fetchall()


def _pending(admin: Connection, user_id: int) -> bool:
    """A nudge of this person's is still on its way (sending, limited, or failed with tries left): next_for waits."""
    return admin.execute("""select exists (select 1 from nudge_emails where user_id = %s and email = any(%s)
                                           and (status in ('sending', 'limited') or (status = 'failed' and attempts < 4)))
                            as pending""", [user_id, list(SPACED)]).fetchone()["pending"]


def _give_up(admin: Connection, where: str, params: list) -> None:
    admin.execute(f"update nudge_emails set status = 'failed', attempts = greatest(attempts, 4) where {where}", params)


def _again(admin: Connection, row: dict, user: dict, now: datetime) -> Due | None:
    """The Due of a claimed row from today's data, or None when next_for wouldn't offer it any more (the win, 4 sent,
    a document since 1a–1c, the team active since 4a, the fact done or too close…)."""
    email, today, team = row["email"], now.astimezone(PARIS).date(), user["team_id"]
    if email == "filed":
        doc = admin.execute("select id, filename from documents where id = %s", [row["document_id"]]).fetchone()
        return Due(email=email, dedupe_key=row["dedupe_key"], fact=None, document=doc, remind_on=None) if doc else None
    if email in ONBOARDING and admin.execute(
            """select exists (select 1 from questions q where q.team_id = %s)
                      or (select count(*) from nudge_emails s where s.user_id = %s and s.email = any(%s)
                          and s.status = 'sent') >= 4 as held""", [team, user["id"], list(ONBOARDING)]).fetchone()["held"]:
        return None
    if email in ("1a", "1b", "1c"):
        return None if _newest_document(admin, team) else Due(email=email, dedupe_key=email, fact=None, document=None,
                                                              remind_on=None)
    if email == "4a" and not _quiet(admin, team, now):
        return None
    fact = admin.execute(_FACTS + " and f.stable_key = %(key)s order by f.id limit 1",
                         {"team": team, "key": row["fact_key"]}).fetchone()
    if fact is None or fact["happens_at"].astimezone(UTC).date() < today + timedelta(days=0 if email == "2b" else 7):
        return None
    if email == "2b":
        return Due(email=email, dedupe_key=row["dedupe_key"], fact=fact, document=None, remind_on=None)
    return _about(email, fact, today)  # the reminder date worked out again from today


def _prepare(admin: Connection, due: Due, user: dict, n: int, now: datetime) -> tuple:
    """(subject, text, html, send arguments, Message-ID, document id) of one nudge: the loop and `preview` both use it."""
    tok = weekly_actions.new_action(admin, user["id"], {"do": "unsubscribe_nudges"},
                                    days=weekly_actions.UNSUBSCRIBE_TOKEN_DAYS)
    doc_id = _doc_id(due)
    links = {"upload": accounts.public_url("/home"), "unsubscribe": weekly_actions.action_link(tok),
             "signed_up": user["created_at"].astimezone(PARIS).date().isoformat()}
    if doc_id is not None:  # 0 is preview's sample
        several = len((due["document"] or {}).get("filenames") or ()) > 1  # a confirmation of several: the list
        links["document"] = accounts.public_url("/documents" if several else f"/documents/{doc_id}")
    subject, text, html = render(due, user, links, today=now.astimezone(PARIS).date())
    message_id = f"<nudge-{n}@{emails.message_id_host()}>"
    extra: dict = {
        "headers": {"Message-ID": message_id,
                    "List-Unsubscribe": f"<{weekly_actions.unsubscribe_url(tok)}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        "idempotency_key": f"nudge-{n}",
    }
    if due["email"] != "filed" and mail_in_domain():  # `filed` replies go to support@
        extra["reply_to"] = reply_address(user["mail_in"], n)
    return subject, text, html, extra, message_id, doc_id


def _deliver(admin: Connection, row: dict, due: Due | None, user: dict, now: datetime, counts: dict,
             ids: list[int] | None = None) -> None:
    """Sends `row`'s email; `ids` are every row it answers for (one reply's confirmations), marked alike."""
    n, sent, ids = row["id"], False, ids or [row["id"]]
    with telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]}):
        try:
            subject, text, html, extra, message_id, doc_id = _prepare(admin, due, user, n, now)
            status, resend_id = emails.send_logged_with_id("nudge", user["email"], subject, text, html, **extra)
            status = status if status in ("sent", "limited") else "failed"
            sent = status == "sent"
            last = status == "limited" and row.get("was") == "limited"  # its one try on a later day: no more
            admin.execute("""update nudge_emails set status = %s, attempts = case when %s then 4 else attempts end,
                                    sent_at = %s, resend_id = %s, message_id = %s, subject = %s,
                                    document_id = coalesce(%s, document_id), remind_on = %s where id = any(%s)""",
                          ["failed" if last else status, last, now if sent else None, resend_id, message_id, subject,
                           doc_id if len(ids) == 1 else None, due["remind_on"], ids])
            if sent:
                telemetry.record("nudge.sent", nudge=due["email"])
            counts[status] += 1
        except Exception as exc:
            if not sent:
                try:
                    admin.execute("update nudge_emails set status = 'failed' where id = any(%s)", [ids])
                except Exception:
                    pass
            telemetry.record("nudges.send_error", level="error", error_type=type(exc).__name__)
            counts["failed"] += 1


def _claim_for(admin: Connection, user: dict, now: datetime) -> list[tuple[dict, Due]]:
    """Claims what this person is due now: at most one nudge (a retry first, else next_for), plus their reminders.
    A claimed row that no longer applies is given up at once."""
    mine = {"user": user["id"], "spaced": list(SPACED)}
    rows = [(r, _again(admin, r, user, now)) for r in _retry(admin, _STILL_DUE, mine, now, "limit 1")]
    rows += [(r, _again(admin, r, user, now)) for r in _retry(admin, "n.user_id = %(user)s and n.email = '2b'", mine, now)]
    for row, due in rows:
        if due is None:
            _give_up(admin, "id = %s", [row["id"]])
    claims = [(row, due) for row, due in rows if due]
    if not _pending(admin, user["id"]) and (due := next_for(admin, user, now)):
        claims.append((_claim(admin, user, due, now), due))
    claims += [(_claim(admin, user, due, now), due) for due in reminders_due(admin, user, now.astimezone(PARIS).date())]
    return [(row, due) for row, due in claims if row is not None]


def _failed(admin: Connection, user: dict, now: datetime, exc: Exception, counts: dict) -> None:
    """One person's error: the rows this run claimed for them go back to failed, and the run goes on."""
    try:
        admin.execute("update nudge_emails set status = 'failed' where user_id = %s and status = 'sending' "
                      "and last_attempt_at = %s", [user["id"], now])
    except Exception:
        pass
    with telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]}):
        telemetry.record("nudges.send_error", level="error", error_type=type(exc).__name__)
    counts["failed"] += 1


def send_due(now: datetime) -> dict[str, int]:
    """Sends what's due: `filed` confirmations at any hour; from 15:00 to 18:00 Paris, each person's one nudge
    (a retry first, else next_for) plus the reminders (2b) they were promised."""
    counts = {"sent": 0, "limited": 0, "failed": 0}
    teams = teams_enabled()
    if not teams:
        return counts
    scope = {"all": teams == "all", "teams": [] if teams == "all" else teams}
    with connect_admin() as admin:
        _give_up(admin, "status = 'sending' and last_attempt_at < %s", [now - timedelta(hours=24)])
        replies: dict[tuple, list[dict]] = {}  # one confirmation per reply, however many attachments it filed
        for row in sorted(_retry(admin, "n.email = 'filed' and (%(all)s or n.team_id = any(%(teams)s))", scope, now),
                          key=lambda r: r["id"]):
            replies.setdefault((row["user_id"], row["reply_to_id"]), []).append(row)
        for rows in replies.values():
            user = {"id": rows[0]["user_id"], "team_id": rows[0]["team_id"]}
            try:
                user = admin.execute(_USERS + " where u.id = %s", [user["id"]]).fetchone()
                found = []
                for row in rows:
                    if (due := _again(admin, row, user, now)) is None:
                        _give_up(admin, "id = %s", [row["id"]])
                    else:
                        found.append((row, due))
                if not found:
                    continue
            except Exception as exc:
                _failed(admin, user, now, exc, counts)
                continue
            (row, due), names = found[0], [d["document"]["filename"] for _, d in found]
            due = Due(**{**due, "document": {**due["document"], "filenames": names}})
            _deliver(admin, row, due, user, now, counts, ids=[r["id"] for r, _ in found])
        if not WINDOW[0] <= now.astimezone(PARIS).hour < WINDOW[1]:
            return counts
        recipients = admin.execute(
            _USERS + """ where (%(all)s or u.team_id = any(%(teams)s)) and u.nudge_email
                           and (u.password_hash is not null or u.google_sub is not null)
                           and coalesce(u.last_seen_at, 'epoch') <= %(now)s - interval '2 hours'
                         order by u.team_id, u.id""", {**scope, "now": now}).fetchall()
        for user in recipients:
            try:
                claims = _claim_for(admin, user, now)
            except Exception as exc:
                _failed(admin, user, now, exc, counts)
                continue
            for row, due in claims:
                _deliver(admin, row, due, user, now, counts)
    return counts


# --- `python -m classeur.nudges preview <email> --user <id>`: one email filled with the owner's own data. ---

EMAILS = ("1a", "1b", "1c", "2a", "2b", "4a", "filed")
_SAMPLE = {"id": 0, "predicate": "notice_deadline", "title": "Example: lease notice", "value": "Example: notice by letter",
           "translations": None, "stable_key": "example", "document_id": 0, "filename": "example.pdf", "page": 1}


def _preview_due(admin: Connection, email: str, user: dict, now: datetime) -> Due:
    """The Due for `email` from this person's data when it applies, else a sample that says "Example"."""
    today = now.astimezone(PARIS).date()
    fact = document = None
    if email in ("2a", "2b", "4a"):
        fact = _deadline_fact(admin, user, today) or {
            **_SAMPLE, "happens_at": datetime.combine(today + timedelta(days=45), datetime.min.time(), UTC)}
    elif email == "filed":
        document = _newest_document(admin, user["team_id"]) or {"id": 0, "filename": "example.pdf"}
    remind = _remind_on(fact["happens_at"].astimezone(UTC).date(), today) if fact and email != "2b" else None
    return Due(email=email, dedupe_key=email, fact=fact, document=document, remind_on=remind)


def preview(email: str, user_id: int, out: str | None, send: bool) -> int:
    with connect_admin() as admin:
        user = admin.execute(_USERS + " where u.id = %s", [user_id]).fetchone()
        if user is None:
            print(f"no user {user_id}", file=sys.stderr)
            return 2
        if user["team_id"] not in telemetry.full_teams():
            print("preview is for the owner's team only", file=sys.stderr)
            return 2
        now = datetime.now(UTC)
        due = _preview_due(admin, email, user, now)
        if send:
            # A real row, so the preview carries its own Message-ID, idempotency key and +n reply address, and a reply
            # to it files like a reply to the loop's email. It starts given up (failed, 4 tries) so the loop never
            # retries it, and turns sent once Resend has it.
            n = admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, status, attempts,
                                                           last_attempt_at)
                                 values (%s, %s, %s, %s, 'failed', 4, %s) returning id""",
                              [user["team_id"], user["id"], email, f"preview:{now.timestamp()}", now]).fetchone()["id"]
            subject, text, html, extra, message_id, _ = _prepare(admin, due, user, n, now)
            status, resend_id = emails.send_logged_with_id("nudge", user["email"], subject, text, html, **extra)
            if status == "sent":
                admin.execute("""update nudge_emails set status = 'sent', sent_at = %s, resend_id = %s, message_id = %s,
                                 subject = %s where id = %s""", [now, resend_id, message_id, subject, n])
            print(f"{status}: {subject}")
            return 0 if status == "sent" else 1
        subject, text, html, _, _, _ = _prepare(admin, due, user, 0, now)
    if out:
        Path(out).write_text(html, encoding="utf-8")
        Path(out).with_suffix(".txt").write_text(f"{subject}\n\n{text}", encoding="utf-8")
    else:
        print(f"{subject}\n\n{text}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m classeur.nudges")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preview", help="render one nudge from a person's data (owner's team only)")
    p.add_argument("email", choices=EMAILS)
    p.add_argument("--user", type=int, required=True)
    p.add_argument("--out", help="write HTML here, and the text next to it as .txt")
    p.add_argument("--send", action="store_true", help="email it to that same person, as a real nudge a reply can "
                   "answer (3 an hour per address at most)")
    args = ap.parse_args(argv)
    return preview(args.email, args.user, args.out, args.send)


if __name__ == "__main__":
    raise SystemExit(main())
