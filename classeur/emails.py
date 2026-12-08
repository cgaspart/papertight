"""The words of the emails papertight sends, in English and French, render() to turn them into a message, and
can_send() and deliver() to cap and send them (per address and kind).

A message is a list of paragraphs: the greeting, a title, the body with the link on a line of its own, the support
line and the name. The text part joins them with blank lines. The HTML part shows the same paragraphs in papertight's
look (a white card on pale blue, a lime pill for the link, the link in full at the foot of the card); only the pill's
label and the line above that printed link are not in the text part. French lines carry their no-break spaces.

The layout is tables with inline styles, so it holds in Gmail, Apple Mail, Outlook and their phone apps: one column,
560 wide at most, nothing that needs a web font or a script. The <style> block only adds what clients may drop (the
narrow-screen paddings, the dark colours). The mark is a hosted PNG (web/public/email-logo.png: mail clients do not show
SVG and Gmail drops data: images) inside a lime cell with an ink p, which is what shows while images are off.
"""
import hashlib
import http.client
import os
import urllib.error
from html import escape
from urllib.parse import urlsplit

from classeur import mail_out, telemetry
from classeur.db import connect

SUPPORT = os.environ.get("SUPPORT_EMAIL", "").strip()
KINDS = ("access", "reset", "deleted", "signup_alert")

_NBSP, _NNBSP = " ", " "
_SUPPORT_LINE = {"en": "Questions? Reply to this email, a person reads it.",
                 "fr": f"Une question{_NNBSP}? Répondez à cet e-mail, une personne le lit."}
_HELLO = {"en": "Hello", "fr": "Bonjour"}
_PASTE = {"en": "If the button does not work, paste this link in your browser:",
          "fr": f"Si le bouton ne fonctionne pas, collez ce lien dans votre navigateur{_NBSP}:"}
_NOT_YOU = {"en": "If you did not ask for this, reply to this email right away.",
            "fr": "Si vous n’êtes pas à l’origine de cette suppression, répondez tout de suite à cet e-mail."}
_DELETED = {"en": "Your papertight account is deleted", "fr": "Votre compte papertight est supprimé"}
# (kind, lang) -> (subject, title, paragraphs after the title, button label). "{link}" and "{admin_url}" stand alone.
# The reset words hold for both links that email carries: one hour for someone with a password, 14 days without one.
_COPY = {
    ("access", "en"): ("Your papertight access link", "Your papertight space is ready.", [
        "Open this link to choose a password:", "{link}", "The link works once, for 14 days.",
        "If you did not ask for this, ignore this email. Without a password nobody can use the account."],
        "Choose a password"),
    ("access", "fr"): ("Votre lien d’accès à papertight", "Votre espace papertight est prêt.", [
        f"Ouvrez ce lien pour choisir un mot de passe{_NBSP}:", "{link}",
        "Le lien fonctionne une seule fois, pendant 14 jours.",
        "Si vous n’êtes pas à l’origine de cette demande, ignorez cet e-mail. Sans mot de passe, personne ne peut "
        "utiliser le compte."], "Choisir un mot de passe"),
    ("reset", "en"): ("Choose a new papertight password", "Choose a new password.", [
        "Someone asked for a new password for this address on papertight. Open this link to choose one:", "{link}",
        "The link works once. Use it within the hour.",
        "If you already have a password, it keeps working until you choose a new one.",
        "If you did not ask for this, ignore this email. Nothing changes."], "Choose a new password"),
    ("reset", "fr"): ("Choisissez un nouveau mot de passe papertight", "Choisissez un nouveau mot de passe.", [
        "Un nouveau mot de passe a été demandé pour cette adresse sur papertight. "
        f"Ouvrez ce lien pour le choisir{_NBSP}:", "{link}",
        "Le lien fonctionne une seule fois. Utilisez-le dans l’heure.",
        "Si vous avez déjà un mot de passe, il reste valable tant que vous n’en avez pas choisi un nouveau.",
        "Si vous n’êtes pas à l’origine de cette demande, ignorez cet e-mail. Rien ne change."],
        "Choisir un nouveau mot de passe"),
    ("deleted_team", "en"): (_DELETED["en"], _DELETED["en"] + ".", [
        "Your files and everything read from them are deleted too. "
        "Copies in our encrypted nightly backups are gone within about a week.", _NOT_YOU["en"]], ""),
    ("deleted_team", "fr"): (_DELETED["fr"], _DELETED["fr"] + ".", [
        "Vos fichiers et tout ce qui en avait été lu sont supprimés aussi. "
        "Les copies de nos sauvegardes chiffrées, faites chaque nuit, disparaissent sous une semaine environ.",
        _NOT_YOU["fr"]], ""),
    ("deleted_user", "en"): (_DELETED["en"], _DELETED["en"] + ".", [
        "Your login and sessions are deleted. Your team’s documents stay for its other members.",
        _NOT_YOU["en"]], ""),
    ("deleted_user", "fr"): (_DELETED["fr"], _DELETED["fr"] + ".", [
        "Votre identifiant et vos sessions sont supprimés. "
        "Les documents de votre équipe restent accessibles à ses autres membres.", _NOT_YOU["fr"]], ""),
    ("signup_alert", "en"): ("New sign-up: {email}", "{email} signed up.", [
        "{people} accounts in all. See them in the People tab:", "{admin_url}"], "Open the People tab"),
}

_FONT = "Hind,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def _site() -> str:
    url = os.environ.get("APP_URL", "").strip().rstrip("/")
    if url:
        return url
    hosts = [h.strip() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()]
    if hosts:
        return f"https://{hosts[0]}"
    return "http://localhost:8000"


def _logo() -> str:
    return f"{_site()}/email-logo.png"


def message_id_host() -> str:
    """Hostname used in outbound Message-ID headers for weekly emails and nudges."""
    mail_domain = os.environ.get("MAIL_IN_DOMAIN", "").strip().lower()
    if mail_domain:
        stripped = mail_domain.removeprefix("in.")
        return stripped if "." in stripped else mail_domain
    hosts = [h.strip().lower() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()]
    if hosts:
        return hosts[0]
    app_url = os.environ.get("APP_URL", "").strip()
    if app_url:
        host = (urlsplit(app_url).hostname or "").lower()
        if host:
            return host
    return "papertight.local"
PRIVACY = {"en": "Read automatically. No one at papertight sees your documents.",
           "fr": "Lu automatiquement. Personne chez papertight ne voit vos documents."}
_TAGLINE = {"en": "Drop in your paperwork. Ask it anything.", "fr": "Déposez votre paperasse. Posez-lui vos questions."}
# Only extras live here: clients that drop <style> (some Gmail views) still get the inline light design.
_STYLE = """:root{color-scheme:light dark;supported-color-schemes:light dark}
a[x-apple-data-detectors]{color:inherit!important;text-decoration:none!important}
@media (max-width:480px){.pt-pad{padding:22px 12px 32px!important}
.pt-card{padding:26px 20px 22px!important;border-radius:18px!important}
.pt-title{font-size:22px!important;line-height:28px!important}
.pt-acts a{display:table!important}.pt-btnw{width:100%!important}.pt-btn a{display:block!important;padding-left:12px!important;padding-right:12px!important}}
@media (prefers-color-scheme:dark){
.pt-page{background:#0b1220!important}.pt-card{background:#141d2f!important;border-color:#243049!important}
.pt-ink{color:#eef2f8!important}.pt-soft{color:#a6b4c9!important}.pt-rule{border-color:#243049!important}
.pt-box{background:#0e1626!important;border-color:#2c3a56!important}
.pt-mark,.pt-btn,.pt-btn a{color:#0f172a!important}}"""
# The pale sky of the site with its warm corner; clients without gradients keep the flat blue.
_SKY = "background-color:#eef5fd;background-image:radial-gradient(540px 340px at 100% 0,#fff7c2,rgba(255,247,194,0))"
_SHELL = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="format-detection" content="telephone=no,date=no,address=no,email=no,url=no">
<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">
<title>{subject}</title>
<!--[if mso]><style>table,td,p,a,h1,span{{font-family:'Segoe UI',Arial,sans-serif!important}}</style><![endif]-->
<style>{style}</style></head>
<body class="pt-page" style="margin:0;padding:0;background:#eef5fd;-webkit-text-size-adjust:100%;\
-ms-text-size-adjust:100%">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;font-size:1px;line-height:1px;color:#eef5fd;\
mso-hide:all">{preheader}{pad}</div>
<table role="presentation" class="pt-page" width="100%" cellpadding="0" cellspacing="0" border="0" \
bgcolor="#eef5fd" style="{sky}"><tr><td class="pt-pad" align="center" style="padding:36px 16px 44px">
<!--[if mso]><table role="presentation" width="560" align="center" cellpadding="0" cellspacing="0" border="0"><tr><td>\
<![endif]-->
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" \
style="max-width:560px;margin:0 auto;font-family:{font}">
<tr><td style="padding:0 6px 20px"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
<td class="pt-mark" width="32" height="32" align="center" valign="middle" bgcolor="#dcf26c" \
style="width:32px;height:32px;background:#dcf26c;border-radius:8px;font-family:{font};font-size:22px;\
line-height:28px;font-weight:700;color:#0f172a"><img src="{logo}" width="32" height="32" \
alt="p" style="display:block;width:32px;height:32px;border:0;border-radius:8px;color:#0f172a"></td>
<td class="pt-ink" style="padding-left:10px;font-family:{font};font-size:19px;line-height:32px;font-weight:600;\
letter-spacing:-0.2px;color:#0f172a">papertight</td></tr></table></td></tr>
<tr><td class="pt-card" bgcolor="#ffffff" style="background:#ffffff;border:1px solid #dfe9f5;border-radius:20px;\
padding:36px 36px 30px;box-shadow:0 14px 34px -22px rgba(0,20,60,0.35)">{card}</td></tr>
<tr><td class="pt-soft" style="padding:22px 6px 0;font-family:{font};font-size:13px;line-height:20px;\
color:#50607a">{footer}<p class="pt-soft" style="margin:0;font-size:13px;line-height:20px;color:#50607a">\
<a class="pt-ink" href="{site}" style="font-weight:600;color:#0f172a;text-decoration:none">papertight</a> \
&middot; {tagline}</p></td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table></body></html>"""


def _p(text: str, cls: str = "pt-ink", size: int = 16, color: str = "#0f172a", extra: str = "") -> str:
    return (f'<p class="{cls}" style="margin:0 0 16px;font-family:{_FONT};font-size:{size}px;'
            f'line-height:{size + 9}px;color:{color};{extra}">{text}</p>')


def _h1(text: str, below: int = 18) -> str:
    return (f'<h1 class="pt-ink pt-title" style="margin:0 0 {below}px;font-family:{_FONT};font-size:24px;'
            f'line-height:31px;font-weight:600;letter-spacing:-0.3px;color:#0f172a;overflow-wrap:anywhere">{text}</h1>')


def button(link: str, label: str) -> str:
    """The lime pill of the site: as wide as its label on a computer, as wide as the card on a phone. It holds as a
    flat lime block where gradients, shadows or round corners are not drawn (Outlook)."""
    return (f'<table role="presentation" class="pt-btnw" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:8px 0 20px"><tr>'
            f'<td class="pt-btn" align="center" bgcolor="#dcf26c" style="background-color:#dcf26c;'
            f'background-image:linear-gradient(#f6fcb4,#dcf26c 60%,#c9e554);border-radius:999px;'
            f'box-shadow:0 8px 18px -8px rgba(170,205,60,0.9);mso-padding-alt:14px 30px">'
            f'<a href="{escape(link)}" style="display:inline-block;padding:14px 30px;'
            f'font-family:{_FONT};font-size:16px;line-height:22px;font-weight:600;color:#1e293b;text-decoration:none;'
            f'border-radius:999px">{escape(label)}</a></td></tr></table>')


def _link_note(link: str, lang: str) -> str:
    """The link in full, at the foot of the card, for mail clients that hide where a button goes or do not draw it."""
    e = escape(link)
    return (f'<p class="pt-soft pt-rule" style="margin:22px 0 0;padding-top:16px;border-top:1px solid #e3ecf7;'
            f'font-family:{_FONT};font-size:13px;line-height:19px;color:#50607a">{escape(_PASTE[lang])}<br>'
            f'<a class="pt-soft" href="{e}" style="color:#50607a;text-decoration:underline;word-break:break-all;'
            f'overflow-wrap:anywhere">{e}</a></p>')


def privacy_footer(lang: str) -> tuple[list[str], str]:
    """The line every email carries: (HTML footer lines for shell, plain-text block)."""
    return [escape(PRIVACY[lang]), "- papertight"], f"{PRIVACY[lang]}\n- papertight"


def shell(lang: str, subject: str, preheader: str, card: str, footer: list[str]) -> str:
    """Wraps a card's HTML in papertight's email layout. footer is the lines (HTML) above the closing name line."""
    return _SHELL.format(
        lang=lang,
        subject=escape(subject),
        style=_STYLE,
        sky=_SKY,
        font=_FONT,
        logo=_logo(),
        site=_site(),
        tagline=escape(_TAGLINE[lang]),
        card=card,
        preheader=escape(preheader),
        pad="&#847;&zwnj;&nbsp;" * 60,
        footer="".join(f'<p class="pt-soft" style="margin:0 0 6px;font-size:13px;line-height:20px;color:#50607a">'
                       f"{line}</p>" for line in footer),
    )


def render(kind: str, lang: str, **values) -> tuple[str, str, str]:
    """Returns (subject, text, html) for one email. Unknown lang falls back to English; an unknown kind raises ValueError."""
    if kind not in KINDS:
        raise ValueError(f"unknown email kind: {kind}")
    lang = "fr" if lang == "fr" and kind != "signup_alert" else "en"
    key = f"deleted_{values['scope']}" if kind == "deleted" else kind
    subject, title, body, label = _COPY[(key, lang)]
    subject, title, body = subject.format(**values), title.format(**values), [p.format(**values) for p in body]
    link = values.get("link") or values.get("admin_url")
    person = kind != "signup_alert"  # the alert goes to the owner: no greeting, no support line
    name = values.get("name", "")
    hello = [f"{_HELLO[lang]} {name}," if name else f"{_HELLO[lang]},"] if person else []
    closing = ([_SUPPORT_LINE[lang]] if person else []) + ["papertight"]
    text = "\n\n".join(hello + [title] + body + closing)

    card = [_p(escape(h), "pt-soft", 15, "#50607a", "margin-bottom:6px;") for h in hello]
    card.append(_h1(escape(title)))
    after_link = False
    for p in body:
        if link and p == link:
            card.append(button(link, label))
            after_link = True
        elif after_link:  # what to know about the link, quieter than the ask
            card.append(_p(escape(p), "pt-soft", 14, "#50607a", "margin-bottom:8px;"))
        else:
            card.append(_p(escape(p)))
    if link:
        card.append(_link_note(link, lang))
    html = shell(lang, subject, f"{title} {body[0]}", "".join(card), [escape(c) for c in closing[:-1]])
    return subject, text, html


# Caps on mail_log, in rolling windows: one address gets at most PER_ADDRESS_HOUR of one kind in an hour and
# PER_ADDRESS_DAY in a day (per kind, so the owner's alerts cannot block the owner's own reset). No cap on all
# addresses together: the Resend plan's own limit is the only one.
PER_ADDRESS_HOUR = 3
PER_ADDRESS_DAY = 5


def address_hash(to: str) -> str:
    return hashlib.sha256(to.strip().lower().encode()).hexdigest()


def can_send(to: str, kind: str) -> bool:
    with connect() as conn:
        n = conn.execute("""
            select count(*) filter (where to_hash = %(to)s and kind = %(kind)s and sent_at > now() - interval '1 hour') as hour,
                   count(*) as address_day
            from mail_log where to_hash = %(to)s and kind = %(kind)s and sent_at > now() - interval '1 day'""",
            {"to": address_hash(to), "kind": kind}).fetchone()
    return n["hour"] < PER_ADDRESS_HOUR and n["address_day"] < PER_ADDRESS_DAY


MAIL_LOG_LOCK = 4249


def _mail_lock_key(to_hash: str, kind: str) -> int:
    digest = hashlib.sha256(f"{kind}:{to_hash}".encode()).hexdigest()
    return int(digest[:8], 16) - 2**31


def send_logged_with_id(kind: str, to: str, subject: str, text: str, html: str, **extra) -> tuple[str, str | None]:
    """Atomically reserves a mail_log slot under a per-(address, kind) lock, sends, and records the result."""
    to = to.strip().lower()
    if not mail_out.configured():
        return "off", None
    to_h = address_hash(to)
    with connect() as conn, conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, %s)", [MAIL_LOG_LOCK, _mail_lock_key(to_h, kind)])
        conn.execute("delete from mail_log where sent_at < now() - interval '30 days'")
        n = conn.execute("""
            select count(*) filter (where sent_at > now() - interval '1 hour') as hour,
                   count(*) as address_day
            from mail_log where to_hash = %s and kind = %s and sent_at > now() - interval '1 day'""",
            [to_h, kind]).fetchone()
        if n["hour"] >= PER_ADDRESS_HOUR or n["address_day"] >= PER_ADDRESS_DAY:
            telemetry.record("mail.limited", kind=kind)
            return "limited", None
        log_id = conn.execute(
            "insert into mail_log (kind, to_hash) values (%s, %s) returning id",
            [kind, to_h],
        ).fetchone()["id"]
    resend_id = error = status = None
    try:
        resend_id = mail_out.send(to, subject, text, html, **extra) if extra else mail_out.send(to, subject, text, html)
    except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:  # transport and response-parse failures
        error = str(exc)[:500]
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
    with connect() as conn:
        conn.execute("update mail_log set resend_id = %s, error = %s where id = %s", [resend_id, error, log_id])
    if error is None:
        telemetry.record("mail.sent", kind=kind)
        return "sent", resend_id
    telemetry.record("mail.failed", kind=kind, status=status)
    return "failed", None


def send_logged(kind: str, to: str, subject: str, text: str, html: str, **extra) -> str:
    """Caps, logs and sends a pre-rendered email. Returns 'sent', 'off', 'limited' or 'failed'."""
    return send_logged_with_id(kind, to, subject, text, html, **extra)[0]


def deliver(kind: str, to: str, lang: str = "en", **values) -> str:
    """Send one email and log it. Returns "sent", "off" (no mail transport configured), "limited" or "failed"; never raises
    for transport errors. A failed attempt counts toward the caps."""
    if not mail_out.configured():
        return "off"
    subject, text, html = render(kind, lang, **values)
    return send_logged(kind, to, subject, text, html)
