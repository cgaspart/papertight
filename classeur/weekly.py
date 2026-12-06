"""The summary email (weekly, or monthly by default): content (This week, Missing, Waiting to be paid), rendering, and
the Monday send loop. A monthly email goes on the first Monday of the month."""
import asyncio
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from decimal import Decimal
from html import escape
import os
import re
import time
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import accounts, billing, emails, missing, telemetry
from classeur.db import connect, connect_admin
from classeur.readers.mail import mail_in_domain
from classeur.translate import localize_facts

PARIS = ZoneInfo("Europe/Paris")

_NBSP = "\u00a0"

_SENT_INVOICE = "r.type = 'invoice' and r.direction = 'sent' and r.amount_gross is not null and r.currency is not null"
_IN_12_MONTHS = """(r.occurred_at at time zone 'UTC')::date >= %(start)s
                   and (r.occurred_at at time zone 'UTC')::date < %(end)s"""

_WEEKDAYS = {
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "fr": ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."),
}
_MONTHS_SHORT = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "fr": ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."),
}
_MONTHS_LONG = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"),
    "fr": ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"),
}
_CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}
_FR_ELIDES = re.compile(r"^[aeiouyhàâäéèêëîïôöùûüœ]", re.IGNORECASE)
_FONT = emails._FONT


def last_12_months(today: date) -> tuple[int, date, date]:
    """The first month as a count of months (year * 12 + month - 1), its first day, and the day after the last."""
    first = today.year * 12 + today.month - 12
    return first, date(first // 12, first % 12 + 1, 1), date((first + 12) // 12, (first + 12) % 12 + 1, 1)


def dedupe_upcoming(rows: list[dict]) -> list[dict]:
    """Collapses duplicate upcoming entries for the same date, party, and headline/text."""
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for row in rows:
        when = row.get("happens_at")
        day_str = when.date().isoformat() if hasattr(when, "date") else (str(when)[:10] if when else "")
        party = " ".join((row.get("who_name") or row.get("subject_name") or "").split()).lower()
        text = " ".join((row.get("title") or row.get("value") or "").split()).lower()
        key = (day_str, party, text)
        if text and key in seen:
            continue
        if text:
            seen.add(key)
        unique.append(row)
    return unique


def sent_invoices(conn: Connection, today: date) -> list[dict]:
    """Invoices sent by this team in the last 12 months (oldest first), excluding internal invoices."""
    _, start, end = last_12_months(today)
    return conn.execute(
        f"""select r.id, r.document_id, r.occurred_at, r.amount_gross, r.currency, r.fields->>'number' as number,
                   r.counterparty, c.name as counterparty_name, p.paid_amount, p.remaining_amount,
                   to_char(r.occurred_at at time zone 'UTC', 'YYYY-MM') as month
            from records r join invoice_payments p on p.invoice_id = r.id left join entities c on c.id = r.counterparty
            where {_SENT_INVOICE} and not coalesce(c.is_me, false) and {_IN_12_MONTHS}
            order by r.occurred_at, r.id""",
        {"start": start, "end": end},
    ).fetchall()


def has_statements(conn: Connection) -> bool:
    return bool(conn.execute("select exists (select 1 from records where type = 'bank_line') as any").fetchone()["any"])


def waiting(conn: Connection, today: date) -> list[dict]:
    """Unpaid sent invoices from the last 12 months, oldest first (up to 500)."""
    return [r for r in sent_invoices(conn, today) if (r["remaining_amount"] or 0) > 0][:500]


def coming_up(conn: Connection, today: date, days: int | None = None, lang: str | None = None) -> list[dict]:
    """Upcoming dated facts from today onward (or within `days` days), excluding paid payment_due and done facts."""
    params: dict = {"today": today}
    window = ""
    if days is not None:
        window = "and (f.happens_at at time zone 'UTC')::date <= %(until)s::date"
        params["until"] = today + timedelta(days=days)
    rows = conn.execute(
        f"""select f.id, f.predicate, f.title,
                   case when f.title is not null and nullif(btrim(f.value), '') is not null
                             and lower(btrim(f.value)) <> lower(btrim(f.title))
                        then f.value end as description,
                   f.value, f.translations, f.happens_at, f.source, f.stable_key, r.document_id,
                   case when s.is_me then o.id else s.id end as who,
                   case when s.is_me then o.name else s.name end as who_name
            from current_facts f join entities s on s.id = f.subject left join entities o on o.id = f.object
            left join records r on r.id = f.record_id
            where (f.happens_at at time zone 'UTC')::date >= %(today)s::date
              {window}
              and not (f.predicate = 'payment_due' and exists (
                  select 1 from invoice_payments p where p.invoice_id = f.record_id and p.payment_status = 'paid'))
              and (f.stable_key is null or not exists (
                  select 1 from dismissals d where d.kind = 'done' and d.fact_key = f.stable_key))
            order by f.happens_at, (f.title is null), (f.source is null), f.id limit 24""",
        params,
    ).fetchall()
    rows = dedupe_upcoming(rows)[:10]
    rows = dedupe_upcoming(localize_facts(conn, rows, lang))
    return rows[:6] if days is None else rows[:10]


def _fact_label(row: dict) -> str:
    title = " ".join((row.get("title") or "").split())
    value = " ".join((row.get("value") or "").split())
    pred = (row.get("predicate") or "").replace("_", " ").strip().capitalize()
    return title or value or pred


def _iso_day(val) -> str:
    if isinstance(val, datetime):
        return val.astimezone(UTC).date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val)[:10] if val else ""


def content_for(conn: Connection, user_id: int, today: date, lang: str, days: int = 7) -> dict:
    """Builds the structured email content for one user inside their team connection: the dates in the next `days`
    days (stored as this_week, whatever the rhythm), the missing documents, the unpaid invoices."""
    lang = "fr" if lang == "fr" else "en"
    line_num = 0

    this_week: list[dict] = []
    for row in coming_up(conn, today, days=days, lang=lang):
        line_num += 1
        this_week.append({
            "line": line_num,
            "key": row.get("stable_key"),
            "day": _iso_day(row.get("happens_at")),
            "title": _fact_label(row),
            "who": row.get("who_name"),
            "document_id": row.get("document_id"),
        })

    # Count how many sent weekly emails already mentioned each (series, month) for this person.
    sel_cache: dict[str, int | None] = {}
    asked: Counter[tuple] = Counter()
    earlier_rows = conn.execute(
        "select content from weekly_emails where user_id = %s and status = 'sent'",
        [user_id],
    ).fetchall()
    for er in earlier_rows:
        prev = er["content"] or {}
        for item in prev.get("missing") or []:
            key = missing._series_key(conn, item.get("series"), cache=sel_cache)
            if key is None:
                continue
            for m in item.get("months") or []:
                asked[(key, m)] += 1

    filtered_missing: list[dict] = []
    for gap in missing.find_missing(conn, today):
        key = missing._series_key(conn, gap["series"], cache=sel_cache)
        months_left = [m for m in gap["months"] if asked[(key, m)] < 2]
        if months_left:
            filtered_missing.append({"series": gap["series"], "name": gap["name"], "months": months_left})

    missing_items: list[dict] = []
    for gap in filtered_missing[:5]:
        line_num += 1
        missing_items.append({
            "line": line_num,
            "series": gap["series"],
            "name": gap["name"],
            "months": gap["months"],
        })
    missing_more = max(0, len(filtered_missing) - 5)

    waiting_items: list[dict] = []
    waiting_more = 0
    if has_statements(conn):
        all_waiting = waiting(conn, today)
        for inv in all_waiting[:3]:
            amt = inv["remaining_amount"]
            amt_str = f"{Decimal(amt):.2f}" if amt is not None else "0.00"
            waiting_items.append({
                "record_id": inv["id"],
                "document_id": inv["document_id"],
                "name": inv["counterparty_name"] or inv["number"] or "",
                "amount": amt_str,
                "currency": (inv["currency"] or "").strip(),
                "day": _iso_day(inv.get("occurred_at")),
            })
        waiting_more = max(0, len(all_waiting) - 3)

    return {
        "this_week": this_week,
        "missing": missing_items,
        "missing_more": missing_more,
        "waiting": waiting_items,
        "waiting_more": waiting_more,
    }


def is_empty(content: dict) -> bool:
    return not (content.get("this_week") or content.get("missing") or content.get("waiting"))


def format_weekday_day(iso_day: str, lang: str) -> str:
    d = date.fromisoformat(iso_day[:10])
    return f"{_WEEKDAYS[lang][d.weekday()]} {d.day} {_MONTHS_SHORT[lang][d.month - 1]}"


def format_long_date(iso_day: str, lang: str) -> str:
    d = date.fromisoformat(iso_day[:10])
    day = "1er" if lang == "fr" and d.day == 1 else d.day
    return f"{day} {_MONTHS_LONG[lang][d.month - 1]} {d.year}"


def format_day_month(iso_day: str, lang: str) -> str:
    d = date.fromisoformat(iso_day[:10])
    return f"{d.day} {_MONTHS_SHORT[lang][d.month - 1]}"


def format_months(months: list[str], lang: str) -> str:
    """Formats sorted YYYY-MM months as 'June and July' / 'May to July' (FR: 'juin et juillet' / 'mai à juillet')."""
    parsed = []
    for raw in months:
        y, mo = raw.split("-")
        yi, mi = int(y), int(mo)
        parsed.append((yi * 12 + (mi - 1), _MONTHS_LONG[lang][mi - 1]))
    parsed.sort(key=lambda item: item[0])

    runs: list[list[tuple[int, str]]] = []
    for item in parsed:
        if runs and item[0] == runs[-1][-1][0] + 1:
            runs[-1].append(item)
        else:
            runs.append([item])

    join_to = "à" if lang == "fr" else "to"
    join_and = "et" if lang == "fr" else "and"
    parts: list[str] = []
    for run in runs:
        if len(run) == 1:
            parts.append(run[0][1])
        elif len(run) == 2:
            parts.extend([run[0][1], run[1][1]])
        else:
            parts.append(f"{run[0][1]} {join_to} {run[-1][1]}")
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} {join_and} {parts[1]}"
    return f"{', '.join(parts[:-1])} {join_and} {parts[-1]}"


def _fr_de(phrase: str) -> str:
    return f"d’{phrase}" if _FR_ELIDES.match(phrase) else f"de {phrase}"


def format_money(amount: str | Decimal, currency: str, lang: str) -> str:
    val = Decimal(str(amount))
    whole = val == val.to_integral_value()
    if lang == "fr":
        num = f"{int(val):,}".replace(",", _NBSP) if whole else f"{val:,.2f}".replace(",", _NBSP).replace(".", ",")
        sym = _CURRENCY_SYMBOLS.get(currency.upper(), currency.upper())
        return f"{num}{_NBSP}{sym}".strip()
    num = f"{int(val):,}" if whole else f"{val:,.2f}"
    sym = _CURRENCY_SYMBOLS.get(currency.upper())
    return f"{sym}{num}" if sym else f"{num} {currency.upper()}".strip()


def _missing_phrase(series: dict, months: list[str], lang: str) -> str:
    m = format_months(months, lang)
    single = len(months) == 1
    if series.get("kind") == "statement":
        if lang == "fr":
            return f"Relevé {_fr_de(m)}" if single else f"Relevés {_fr_de(m)}"
        return f"{m} statement" if single else f"{m} statements"
    if lang == "fr":
        return f"Facture {_fr_de(m)}" if single else f"Factures {_fr_de(m)}"
    return f"{m} invoice" if single else f"{m} invoices"


def _counts(content: dict, lang: str) -> list[str]:
    """What the week holds, as short counts: the subject lists them and so does the line under the title."""
    parts: list[str] = []
    n_week = len(content.get("this_week") or [])
    if n_week:
        if lang == "fr":
            parts.append("1 échéance" if n_week == 1 else f"{n_week} échéances")
        else:
            parts.append("1 deadline" if n_week == 1 else f"{n_week} deadlines")

    missing_list = content.get("missing") or []
    inv_n = sum(len(m.get("months") or []) for m in missing_list if (m.get("series") or {}).get("kind") == "invoice")
    stmt_n = sum(len(m.get("months") or []) for m in missing_list if (m.get("series") or {}).get("kind") == "statement")
    if inv_n:
        if lang == "fr":
            parts.append("1 facture manquante" if inv_n == 1 else f"{inv_n} factures manquantes")
        else:
            parts.append("1 missing invoice" if inv_n == 1 else f"{inv_n} missing invoices")
    if stmt_n:
        if lang == "fr":
            parts.append("1 relevé manquant" if stmt_n == 1 else f"{stmt_n} relevés manquants")
        else:
            parts.append("1 missing statement" if stmt_n == 1 else f"{stmt_n} missing statements")

    n_wait = len(content.get("waiting") or []) + int(content.get("waiting_more") or 0)
    if n_wait:
        if lang == "fr":
            parts.append("1 facture en attente" if n_wait == 1 else f"{n_wait} factures en attente")
        else:
            parts.append("1 invoice waiting" if n_wait == 1 else f"{n_wait} invoices waiting")

    return parts


def _subject(content: dict, lang: str, monthly: bool = False) -> str:
    parts = _counts(content, lang)
    if lang == "fr":
        head = "Votre mois" if monthly else "Votre semaine"
        return f"{head}{_NBSP}: {', '.join(parts)}" if parts else head
    head = "Your month" if monthly else "Your week"
    return f"{head}: {', '.join(parts)}" if parts else head


_CELL = f"font-family:{_FONT};font-size:15px;line-height:22px;color:#0f172a"
_SOFT = 'class="pt-soft" style="font-size:14px;line-height:21px;color:#50607a"'
_PILL_GAP = "<!--[if mso]>&nbsp;&nbsp;&nbsp;<![endif]-->"  # Outlook draws the pills as plain links: keep them apart


def _pill(href: str, label: str, margin: str = "6px 8px 0 0") -> str:
    """A quick action, 38 high so a thumb finds it. Under a line's text it keeps its margin, to sit beside another."""
    return (
        f'<a href="{escape(href)}" class="pt-box pt-ink" style="display:inline-block;margin:{margin};'
        f'padding:9px 14px;border:1px solid #d5e2f2;border-radius:999px;background:#f5f9fe;font-family:{_FONT};'
        f'font-size:13px;line-height:18px;font-weight:600;color:#0f172a;text-decoration:none">{escape(label)}</a>'
    )


_MID = "vertical-align:middle"  # for the text of a line that ends with a quick action: both sit level


def _action(href: str | None, label: str) -> tuple[str, str]:
    """The last cell of a line that has one quick action: the pill at the right end, level with the text."""
    return (_pill(href, label, "0") if href else "",
            f"width:1%;white-space:nowrap;text-align:right;{_MID};padding-left:12px")


def _section_head(label: str) -> str:
    return (
        f'<p class="pt-soft" style="margin:26px 0 8px;font-family:{_FONT};font-size:11px;line-height:16px;'
        f'font-weight:700;letter-spacing:0.9px;text-transform:uppercase;color:#50607a">{escape(label)}</p>'
    )


def _row(cells: list[tuple[str, str]], below: str = "") -> str:
    """One line of a section: its cells as (html, extra style) under a rule; an empty last cell (no quick action for
    this line) gives its room to the text. below holds quick actions that do not fit at the end of the line (two of
    them, or a long one): they go under the text, flush with it, one per line on a phone."""
    span = len(cells)
    if span > 1 and not cells[-1][0]:
        cells = cells[:-1]
    pad = "padding:12px 0 " + ("2px" if below else "12px")
    tds = "".join(
        f'<td class="pt-ink pt-rule" valign="top"{f' colspan="{span - i}"' if span > len(cells) == i + 1 else ""} '
        f'style="border-top:1px solid #e3ecf7;{pad};{_CELL};{extra}">{html}</td>'
        for i, (html, extra) in enumerate(cells)
    )
    if below:
        tds += f'</tr><tr><td class="pt-acts" colspan="{span}" style="padding:0 0 12px">{below}</td>'
    return f"<tr>{tds}</tr>"


def _rows(rows: list[str], top: int = 0) -> str:
    """The lines of one section as a table: columns stay aligned and the rules and paddings hold in Outlook."""
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin-top:{top}px">{"".join(rows)}</table>'
    )


def _more(text: str, href: str) -> str:
    """The line that closes a section when the app holds more than the email lists."""
    inner = (
        f'<a class="pt-soft" href="{escape(href)}" style="color:#50607a;text-decoration:underline">{escape(text)}</a>'
        if href else escape(text)
    )
    return (
        f'<p class="pt-soft pt-rule" style="margin:0;padding:10px 0 0;border-top:1px solid #e3ecf7;'
        f'font-family:{_FONT};font-size:13px;line-height:19px;color:#50607a">{inner}</p>'
    )


def render(content: dict, lang: str, *, name: str, paid: bool, links: dict[str, str],
           monthly: bool = False) -> tuple[str, str, str]:
    """Renders (subject, text, html) for one weekly or monthly email."""
    lang = "fr" if lang == "fr" else "en"
    subject = _subject(content, lang, monthly)
    first = name.strip().split()[0] if name and name.strip() else ""
    hello = (f"Bonjour {first}," if first else "Bonjour,") if lang == "fr" else (f"Hello {first}," if first else "Hello,")

    labels = {
        "en": {
            "title": "Your week",
            "why": "Your weekly email from papertight.",
            "this_week": "THIS WEEK",
            "missing": "MISSING",
            "waiting": "WAITING TO BE PAID",
            "done": "Done",
            "wasnt": "There wasn't one",
            "ended_supplier": "No longer a supplier",
            "ended_client": "No longer a client",
            "more": lambda n: f"and {n} more in papertight",
            "sent": lambda d: f"sent {d}",
            "paid_footer": "Reply with the files, or just tell us what changed (“We lost Acme as a client”).",
            "upload_btn": "Upload them",
            "free_line": "On Essential, just reply to this email with the files and they are filed for you.",
            "unlock": "Unlock",
            "unsubscribe": "Unsubscribe",
        },
        "fr": {
            "title": "Votre semaine",
            "why": "Votre e-mail hebdomadaire de papertight.",
            "this_week": "CETTE SEMAINE",
            "missing": "MANQUANTS",
            "waiting": "EN ATTENTE DE PAIEMENT",
            "done": "Fait",
            "wasnt": "Il n’y en avait pas",
            "ended_supplier": "N’est plus fournisseur",
            "ended_client": "N’est plus client",
            "more": lambda n: f"et {n} de plus dans papertight",
            "sent": lambda d: f"envoyée le {d}",
            "paid_footer": f"Répondez avec les fichiers, ou dites-nous simplement ce qui a changé («{_NBSP}Nous avons perdu Acme comme client{_NBSP}»).",
            "upload_btn": "Les ajouter",
            "free_line": "Avec Essentiel, répondez simplement à cet e-mail avec les fichiers et papertight les classe.",
            "unlock": "Débloquer",
            "unsubscribe": "Se désabonner",
        },
    }[lang]
    if monthly:
        labels.update({
            "en": {"title": "Your month", "why": "Your monthly email from papertight.", "this_week": "COMING UP"},
            "fr": {"title": "Votre mois", "why": "Votre e-mail mensuel de papertight.", "this_week": "À VENIR"},
        }[lang])

    text_blocks: list[str] = [hello]
    counts = _counts(content, lang)
    card: list[str] = [
        emails._p(escape(hello), "pt-soft", 15, "#50607a", "margin-bottom:4px;"),
        emails._h1(escape(labels["title"]), 6),
    ]
    if counts:
        card.append(emails._p(
            " &middot; ".join(f'<span style="white-space:nowrap">{escape(c)}</span>' for c in counts),
            "pt-soft", 15, "#50607a", "margin-bottom:0;",
        ))

    # THIS WEEK
    if content.get("this_week"):
        sec_lines = [labels["this_week"]]
        rows: list[str] = []
        for item in content["this_week"]:
            when = format_weekday_day(item["day"], lang) if item.get("day") else ""
            title = item.get("title") or ""
            who = item.get("who") or ""
            desc = f"{title}, {who}" if who and who.lower() not in title.lower() else title
            sec_lines.append(f"  {when}   {desc}".rstrip())
            done_href = links.get(f"done:{item['line']}")
            rows.append(_row([
                (f'<strong style="font-weight:600">{escape(when)}</strong><br>{escape(desc)}', _MID),
                _action(done_href, labels["done"]),
            ]))
        card += [_section_head(labels["this_week"]), _rows(rows)]
        text_blocks.append("\n".join(sec_lines))

    # MISSING
    if content.get("missing"):
        sec_lines = [labels["missing"]]
        rows = []
        for item in content["missing"]:
            series = item.get("series") or {}
            phrase = _missing_phrase(series, item.get("months") or [], lang)
            sec_lines.append(f"  {item['name']}   {phrase}")
            pills: list[str] = []
            if wasnt_href := links.get(f"wasnt:{item['line']}"):
                pills.append(_pill(wasnt_href, labels["wasnt"]))
            if series.get("kind") == "invoice":
                if ended_href := links.get(f"ended:{item['line']}"):
                    ended_label = labels["ended_client"] if series.get("direction") == "sent" else labels["ended_supplier"]
                    pills.append(_pill(ended_href, ended_label))
            rows.append(_row(
                [(f'<strong style="font-weight:600">{escape(item["name"])}</strong><br><span {_SOFT}>{escape(phrase)}</span>', "")],
                _PILL_GAP.join(pills),
            ))
        card += [_section_head(labels["missing"]), _rows(rows)]
        if content.get("missing_more"):
            more_text = labels["more"](content["missing_more"])
            sec_lines.append(f"  {more_text}")
            card.append(_more(more_text, links.get("app", "")))
        text_blocks.append("\n".join(sec_lines))

    # WAITING TO BE PAID
    if content.get("waiting"):
        sec_lines = [labels["waiting"]]
        rows = []
        for item in content["waiting"]:
            amt = format_money(item["amount"], item.get("currency") or "", lang)
            sent_text = labels["sent"](format_day_month(item["day"], lang)) if item.get("day") else ""
            sec_lines.append(f"  {item['name']}   {amt}   {sent_text}".rstrip())
            name_html = f'<strong style="font-weight:600">{escape(item["name"])}</strong>'
            if sent_text:
                name_html += f'<br><span {_SOFT}>{escape(sent_text)}</span>'
            rows.append(_row([
                (name_html, ""),
                (escape(amt), "white-space:nowrap;text-align:right;padding-left:14px;font-weight:600"),
            ]))
        card += [_section_head(labels["waiting"]), _rows(rows)]
        if content.get("waiting_more"):
            more_text = labels["more"](content["waiting_more"])
            sec_lines.append(f"  {more_text}")
            card.append(_more(more_text, links.get("app", "")))
        text_blocks.append("\n".join(sec_lines))

    # What to do with it, in the card: reply with the files (mail-in) or upload them (Free).
    if paid:
        text_blocks.append(labels["paid_footer"])
        card.append(_rows([_row([(f'<span {_SOFT}>{escape(labels["paid_footer"])}</span>', "padding-bottom:0")])], 24))
    else:
        upload_href = links.get("upload") or links.get("app", "")
        unlock_href = links.get("unlock", "")
        free_text = f"{labels['free_line']} {unlock_href}".strip()
        if upload_href:
            text_blocks.append(f"{labels['upload_btn']}: {upload_href}\n{free_text}")
        else:
            text_blocks.append(free_text)
        unlock_html = (
            f' <a class="pt-ink" href="{escape(unlock_href)}" style="color:#0f172a;font-weight:600;'
            f'text-decoration:underline">{escape(labels["unlock"])}</a>'
            if unlock_href else ""
        )
        card.append(_rows([_row([(
            f'{emails.button(upload_href, labels["upload_btn"]) if upload_href else ""}'
            f'<span {_SOFT}>{escape(labels["free_line"])}{unlock_html}</span>',
            "padding:14px 0 0",
        )])], 24))

    footer, privacy_text = emails.privacy_footer(lang)
    footer.append(escape(labels["why"]))
    text_blocks.append(privacy_text)
    unsub_href = links.get("unsubscribe", "")
    if unsub_href:
        text_blocks.append(f"{labels['unsubscribe']}: {unsub_href}\npapertight")
        footer[-1] += (f' <a class="pt-soft" href="{escape(unsub_href)}" style="color:#50607a;'
                      f'text-decoration:underline">{escape(labels["unsubscribe"])}</a>')
    else:
        text_blocks.append("papertight")

    text = "\n\n".join(text_blocks)
    # The inbox shows the subject (the counts), then this: the first lines of the week itself.
    first = text_blocks[1].splitlines()[1:3] if counts else []
    preheader = " · ".join(" ".join(line.split()) for line in first) or subject
    html = emails.shell(lang, subject, preheader, "".join(card), footer)
    return subject, text, html


def first_monday_after(week: date) -> date:
    """The first Monday of the month after `week`'s: when the next monthly email goes."""
    first = date(week.year + week.month // 12, week.month % 12 + 1, 1)
    return first + timedelta(days=-first.weekday() % 7)


def week_of(now: datetime) -> date | None:
    """The Monday of the active send window (Mon 07:00 through Thu 23:59 Europe/Paris), or None outside it."""
    local = now.astimezone(PARIS) if now.tzinfo is not None else now.replace(tzinfo=PARIS)
    wd = local.weekday()
    if wd == 0 and local.hour < 7:
        return None
    if wd > 3:
        return None
    return local.date() - timedelta(days=wd)


def weekly_email_teams() -> list[int] | Literal["all"]:
    """WEEKLY_EMAIL_TEAMS: empty is nobody, "all" is every team, otherwise comma/space-separated team ids."""
    raw = (os.environ.get("WEEKLY_EMAIL_TEAMS") or "").strip()
    return "all" if raw.lower() == "all" else [int(p) for p in raw.replace(",", " ").split() if p.isdigit()]


def reply_address(mail_in: str, weekly_id: int) -> str:
    return f"{mail_in}+w{weekly_id}@{mail_in_domain()}"


def send_due(now: datetime) -> dict[str, int]:
    """Sends one email per eligible user for the active week: every week to those who chose weekly, and on the
    month's first Monday to the others (monthly, the default). The row is keyed by that Monday either way.
    Retries failed rows up to 4 attempts, and limited (per-address cap) rows once per Paris day until Thursday."""
    counts = {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    week = week_of(now)
    team_ids = weekly_email_teams()
    if week is None or not team_ids:
        return counts

    from classeur import mail_webhooks, weekly_actions

    now_utc = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=PARIS).astimezone(UTC)
    local_today = now_utc.astimezone(PARIS).date()

    with connect_admin() as admin:
        weekly_actions.prune_expired_tokens(admin)
        mail_webhooks.prune_old_events(admin)
        recipients = admin.execute(
            """select u.id, u.team_id, u.name, u.email, u.lang, u.mail_in, u.digest_every
               from users u
               where (%s or u.team_id = any(%s))
                 and u.weekly_email = true
                 and (u.digest_every = 'week' or %s)
                 and (u.password_hash is not null or u.google_sub is not null)
                 and exists (select 1 from documents d where d.team_id = u.team_id)
               order by u.team_id, u.id""",
            [team_ids == "all", [] if team_ids == "all" else team_ids, week.day <= 7],  # a Monday in the first 7 days is the month's first
        ).fetchall()

        for user in recipients:
            claimed = admin.execute(
                """insert into weekly_emails (team_id, user_id, week, status, attempts, last_attempt_at)
                   values (%s, %s, %s, 'sending', 1, %s)
                   on conflict (user_id, week) do nothing
                   returning id""",
                [user["team_id"], user["id"], week, now_utc],
            ).fetchone()
            if claimed is None:
                claimed = admin.execute(
                    """update weekly_emails
                       set status = 'sending', attempts = attempts + 1, last_attempt_at = %(now)s
                       where user_id = %(uid)s and week = %(week)s
                         and (
                           (status = 'failed' and attempts < 4)
                           or (status = 'limited'
                               and (last_attempt_at is null
                                    or (last_attempt_at at time zone 'Europe/Paris')::date < (%(now)s at time zone 'Europe/Paris')::date))
                           or (status = 'sending' and attempts < 4
                               and last_attempt_at is not null
                               and last_attempt_at < %(now)s - interval '15 minutes')
                         )
                       returning id""",
                    {"uid": user["id"], "week": week, "now": now_utc},
                ).fetchone()
            if claimed is None:
                continue
            weekly_id = claimed["id"]
            sent_confirmed = False
            monthly = user["digest_every"] == "month"
            days = (first_monday_after(week) - local_today).days if monthly else 7

            try:
                with connect(team=user["team_id"]) as conn:
                    content = content_for(conn, user["id"], local_today, user["lang"], days)
                    if is_empty(content):
                        admin.execute(
                            "update weekly_emails set status = 'empty', content = %s where id = %s",
                            [Jsonb(content), weekly_id],
                        )
                        counts["empty"] += 1
                        continue
                    has_mail_in = billing.team_has_mail_in_conn(conn, user["team_id"])
                    plan = billing.team_plan(conn, user["team_id"])

                ttl = 35 if monthly else None  # a monthly email's buttons work until the next one comes
                links: dict[str, str] = {
                    "app": accounts.public_url("/home"),
                    "upload": accounts.public_url("/home"),
                    "unlock": accounts.public_url("/account?source=weekly_email"),
                }
                for item in content["this_week"]:
                    if item.get("key"):
                        tok = weekly_actions.new_action(
                            admin, user["id"], {"do": "done", "fact_key": item["key"], "title": item["title"]}, days=ttl,
                        )
                        links[f"done:{item['line']}"] = weekly_actions.action_link(tok)
                for item in content["missing"]:
                    wasnt_tok = weekly_actions.new_action(
                        admin, user["id"],
                        {"do": "dismiss", "series": item["series"], "months": item["months"], "name": item["name"]},
                        days=ttl,
                    )
                    links[f"wasnt:{item['line']}"] = weekly_actions.action_link(wasnt_tok)
                    if (item.get("series") or {}).get("kind") == "invoice":
                        ended_tok = weekly_actions.new_action(
                            admin, user["id"], {"do": "ended", "series": item["series"], "name": item["name"]}, days=ttl,
                        )
                        links[f"ended:{item['line']}"] = weekly_actions.action_link(ended_tok)

                unsub_tok = weekly_actions.new_action(
                    admin, user["id"], {"do": "unsubscribe"}, days=weekly_actions.UNSUBSCRIBE_TOKEN_DAYS,
                )
                links["unsubscribe"] = weekly_actions.action_link(unsub_tok)
                unsub_one_click = weekly_actions.unsubscribe_url(unsub_tok)

                subject, text, html = render(content, user["lang"], name=user["name"], paid=has_mail_in, links=links,
                                             monthly=monthly)
                message_id = f"<weekly-{weekly_id}@{emails.message_id_host()}>"
                extra: dict = {
                    "headers": {
                        "Message-ID": message_id,
                        "List-Unsubscribe": f"<{unsub_one_click}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                    },
                    "idempotency_key": f"weekly-{weekly_id}",
                }
                if has_mail_in:
                    extra["reply_to"] = reply_address(user["mail_in"], weekly_id)

                result, resend_id = emails.send_logged_with_id("weekly", user["email"], subject, text, html, **extra)
                db_status = result if result in ("sent", "limited", "failed") else "failed"
                sent_confirmed = db_status == "sent"

                admin.execute(
                    """update weekly_emails
                       set status = %s,
                           sent_at = case when %s = 'sent' then now() else sent_at end,
                           resend_id = %s,
                           message_id = %s,
                           subject = %s,
                           content = %s
                       where id = %s""",
                    [db_status, db_status, resend_id, message_id, subject, Jsonb(content), weekly_id],
                )
                with telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]}):
                    if db_status == "sent":
                        telemetry.record(
                            "weekly.sent",
                            this_week=len(content["this_week"]),
                            missing=len(content["missing"]),
                            waiting=len(content["waiting"]),
                            plan=plan,
                        )
                    elif db_status == "limited":
                        telemetry.record("weekly.limited", plan=plan)
                counts[db_status] += 1
            except Exception as exc:
                if not sent_confirmed:
                    try:
                        admin.execute("update weekly_emails set status = 'failed' where id = %s", [weekly_id])
                    except Exception:
                        pass
                with telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]}):
                    telemetry.record("weekly.send_error", level="error", error_type=type(exc).__name__)
                counts["failed"] += 1

    return counts


async def run_forever() -> None:
    """Sends due weekly and nudge emails every 10 minutes and processes incoming weekly replies every 10 seconds."""
    from classeur import nudges, weekly_reply  # both import this module

    last_send = 0.0
    while True:
        now = datetime.now(UTC)
        mono = time.monotonic()
        if mono - last_send >= 600:
            last_send = mono
            try:
                await asyncio.to_thread(send_due, now)
            except Exception as exc:
                await telemetry.record_exception_async("weekly.loop_error", exc)
            try:
                await asyncio.to_thread(nudges.send_due, now)
            except Exception as exc:
                await telemetry.record_exception_async("nudges.loop_error", exc)
        try:
            await weekly_reply.process_waiting(now)
        except Exception as exc:
            await telemetry.record_exception_async("weekly.reply_loop_error", exc)
        await asyncio.sleep(10)
