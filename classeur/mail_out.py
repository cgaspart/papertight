"""Outbound email over Resend or standard SMTP.

    python -m classeur.mail_out you@example.com     # sends a test message

Configure either standard SMTP (SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_TLS)
or Resend (RESEND_API_KEY). Without either, configured() is False and send() returns None.
Set MAIL_FROM (e.g. "papertight <hello@example.com>") and optionally MAIL_REPLY_TO.
"""
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from uuid import uuid4

from classeur.http import open_url, read_bounded

DEFAULT_FROM = "papertight <hello@localhost>"
_CTRL_HEADER = re.compile(r"[\r\n\x00-\x1f\x7f]+")
_RESERVED_HEADERS = frozenset(("from", "to", "subject", "reply-to", "cc", "bcc"))


def _clean_header(value: str) -> str:
    return _CTRL_HEADER.sub(" ", str(value or "")).strip()


def _safe_headers(headers: dict[str, str] | None) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in (headers or {}).items():
        ck = _clean_header(k)
        if ck and ck.lower() not in _RESERVED_HEADERS:
            clean[ck] = _clean_header(v)
    return clean


def mail_from() -> str:
    return _clean_header(os.environ.get("MAIL_FROM", "").strip() or DEFAULT_FROM)


def mail_reply_to() -> str:
    return _clean_header((os.environ.get("MAIL_REPLY_TO") or os.environ.get("SUPPORT_EMAIL") or "").strip())


def smtp_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST", "").strip())


def resend_configured() -> bool:
    return bool(os.environ.get("RESEND_API_KEY", "").strip())


def configured() -> bool:
    return smtp_configured() or resend_configured()


def _send_smtp(to: str, subject: str, text: str, html: str | None, *,
               reply_to: str | None, headers: dict[str, str] | None) -> str:
    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    use_tls = os.environ.get("SMTP_TLS", "on").strip().lower() not in ("0", "false", "off", "no")

    msg = EmailMessage()
    msg["From"] = mail_from()
    msg["To"] = _clean_header(to)
    msg["Subject"] = _clean_header(subject)
    rt = _clean_header(reply_to) if reply_to is not None else mail_reply_to()
    if rt:
        msg["Reply-To"] = rt
    for k, v in _safe_headers(headers).items():
        msg[k] = v
    # Relays often leave these to the client: without them Gmail and others spam-file or reject the message.
    if "Date" not in msg:
        msg["Date"] = formatdate(localtime=False, usegmt=True)
    if "Message-ID" not in msg:
        from classeur.emails import message_id_host  # emails imports this module
        msg["Message-ID"] = make_msgid(domain=message_id_host())
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    ctx = ssl.create_default_context()
    if port == 465 and use_tls:
        with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as client:
            if user:
                client.login(user, password)
            client.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as client:
            client.ehlo()
            if use_tls:
                client.starttls(context=ctx)
                client.ehlo()
            if user:
                client.login(user, password)
            client.send_message(msg)
    return msg.get("Message-ID") or f"smtp-{uuid4().hex}"


def send(to: str, subject: str, text: str, html: str | None = None, *,
         reply_to: str | None = None, headers: dict[str, str] | None = None,
         idempotency_key: str | None = None) -> str | None:
    """Sends one message via SMTP or Resend and returns a delivery id, or None when unconfigured."""
    if smtp_configured():
        return _send_smtp(to, subject, text, html, reply_to=reply_to, headers=headers)
    key = os.environ.get("RESEND_API_KEY", "").strip()
    if not key:
        return None
    body: dict = {"from": mail_from(), "to": [_clean_header(to)], "subject": _clean_header(subject), "text": text}
    if html:
        body["html"] = html
    rt = _clean_header(reply_to) if reply_to is not None else mail_reply_to()
    if rt:
        body["reply_to"] = rt
    safe_hdrs = _safe_headers(headers)
    if safe_hdrs:
        body["headers"] = safe_hdrs
    req_headers = {
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "User-Agent": "papertight",
    }
    if idempotency_key:
        req_headers["Idempotency-Key"] = _clean_header(idempotency_key)
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(body).encode(), headers=req_headers)
    try:
        with open_url(req, timeout=10) as r:
            return json.loads(read_bounded(r))["id"]
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise
        try:
            wait = min(2.0, max(0.5, float(e.headers.get("Retry-After") or 1)))
        except ValueError:
            wait = 1.0
        time.sleep(wait)
    with open_url(req, timeout=10) as r:
        return json.loads(read_bounded(r))["id"]


if __name__ == "__main__":
    print(send(sys.argv[1], "papertight test", "If you can read this, papertight can send mail.")
          or "No mail transport configured (set SMTP_HOST or RESEND_API_KEY)")
