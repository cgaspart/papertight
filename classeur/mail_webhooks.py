"""Verified Resend webhooks (Svix HMAC-SHA256) for delivery, opens, clicks, bounces and complaints.

Stores timestamps and counts only (never recipient addresses, subjects, or clicked URLs).
"""
import base64
import binascii
from datetime import UTC, datetime
import hashlib
import hmac
import json
import os
import time
from typing import Any

from psycopg import Connection

from classeur import telemetry

MAX_WEBHOOK_BYTES = 256 * 1024
TOLERANCE_SECONDS = 300

_MAIL_LOG_UPDATES: dict[str, str] = {
    "email.delivered": "update mail_log set delivered_at = coalesce(delivered_at, %s) where resend_id = %s returning kind",
    "email.opened": "update mail_log set opened_at = coalesce(opened_at, %s) where resend_id = %s returning kind",
    "email.clicked": "update mail_log set clicked_at = coalesce(clicked_at, %s) where resend_id = %s returning kind",
    "email.bounced": "update mail_log set bounced_at = coalesce(bounced_at, %s) where resend_id = %s returning kind",
    "email.complained": "update mail_log set complained_at = coalesce(complained_at, %s) where resend_id = %s returning kind",
}

_WEEKLY_UPDATES: dict[str, str] = {
    "email.delivered": (
        "update weekly_emails set delivered_at = coalesce(delivered_at, %s) "
        "where resend_id = %s returning id, team_id, user_id"
    ),
    "email.opened": (
        "update weekly_emails set opened_at = coalesce(opened_at, %s), open_count = open_count + 1 "
        "where resend_id = %s returning id, team_id, user_id"
    ),
    "email.clicked": (
        "update weekly_emails set clicked_at = coalesce(clicked_at, %s), click_count = click_count + 1 "
        "where resend_id = %s returning id, team_id, user_id"
    ),
    "email.bounced": (
        "update weekly_emails set bounced_at = coalesce(bounced_at, %s) "
        "where resend_id = %s returning id, team_id, user_id"
    ),
    "email.complained": (
        "update weekly_emails set complained_at = coalesce(complained_at, %s) "
        "where resend_id = %s returning id, team_id, user_id"
    ),
}


_NUDGE_UPDATES: dict[str, str] = {
    event: sql.replace("weekly_emails", "nudge_emails").replace(", open_count = open_count + 1", "")
    .replace(", click_count = click_count + 1", "").replace("returning id, team_id, user_id",
             "returning id, user_id, (select team_id from users where id = user_id) as team_id")
    for event, sql in _WEEKLY_UPDATES.items()
}


class MailWebhookError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class MailWebhookUnavailableError(MailWebhookError):
    def __init__(self, message: str = "Resend webhooks are not configured.") -> None:
        super().__init__(503, message)


class MailWebhookSignatureError(MailWebhookError):
    def __init__(self, message: str = "Invalid webhook signature.") -> None:
        super().__init__(403, message)


def webhook_secret() -> str:
    return os.environ.get("RESEND_WEBHOOK_SECRET", "").strip()


def _decode_secret(secret: str) -> bytes:
    raw = secret.removeprefix("whsec_").strip()
    if not raw:
        raise MailWebhookSignatureError("Invalid webhook signing secret.")
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MailWebhookSignatureError("Invalid webhook signing secret.") from exc
    if not key:
        raise MailWebhookSignatureError("Invalid webhook signing secret.")
    return key


def verify_signature(
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    *,
    now: float | None = None,
) -> tuple[str, int]:
    """Verifies Svix / Standard Webhooks HMAC-SHA256 headers and replay window. Returns (webhook_id, timestamp)."""
    norm = {k.lower(): v for k, v in headers.items()}
    msg_id = (norm.get("svix-id") or norm.get("webhook-id") or "").strip()
    ts_str = (norm.get("svix-timestamp") or norm.get("webhook-timestamp") or "").strip()
    sig_header = (norm.get("svix-signature") or norm.get("webhook-signature") or "").strip()
    if not msg_id or not ts_str or not sig_header:
        raise MailWebhookSignatureError("Missing webhook signature headers.")
    try:
        ts = int(ts_str)
    except ValueError as exc:
        raise MailWebhookSignatureError("Invalid webhook timestamp.") from exc
    current = time.time() if now is None else now
    if abs(current - ts) > TOLERANCE_SECONDS:
        raise MailWebhookSignatureError("Webhook timestamp outside tolerance.")

    key = _decode_secret(secret)
    signed = f"{msg_id}.{ts_str}.".encode("utf-8") + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")

    for entry in sig_header.split():
        version, sep, candidate = entry.partition(",")
        if sep and version == "v1" and candidate and hmac.compare_digest(candidate, expected):
            return msg_id, ts
    raise MailWebhookSignatureError("Invalid webhook signature.")


def _parse_timestamp(value: Any, fallback_epoch: int) -> datetime:
    if isinstance(value, str) and value.strip():
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.fromtimestamp(fallback_epoch, tz=UTC)


def handle_webhook(
    admin_conn: Connection,
    raw_body: bytes,
    headers: dict[str, str],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Verifies a Resend webhook payload and updates mail_log and weekly_emails idempotently."""
    secret = webhook_secret()
    if not secret:
        raise MailWebhookUnavailableError()

    try:
        webhook_id, ts = verify_signature(raw_body, headers, secret, now=now)
    except MailWebhookSignatureError:
        telemetry.record("mail.webhook_rejected", level="warning", reason="invalid_signature")
        raise

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        telemetry.record("mail.webhook_rejected", level="warning", reason="invalid_payload")
        raise MailWebhookError(400, "Invalid webhook payload.") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("type"), str) or not payload["type"].strip():
        telemetry.record("mail.webhook_rejected", level="warning", reason="invalid_payload")
        raise MailWebhookError(400, "Invalid webhook payload.")

    event_type = payload["type"].strip()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    raw_email_id = data.get("email_id")
    resend_id = raw_email_id.strip() if isinstance(raw_email_id, str) and raw_email_id.strip() else None
    event_at = _parse_timestamp(payload.get("created_at") or data.get("created_at"), ts)

    with admin_conn.transaction():
        inserted = admin_conn.execute(
            """insert into resend_webhook_events (webhook_id, event_type, resend_id)
               values (%s, %s, %s)
               on conflict (webhook_id) do nothing
               returning webhook_id""",
            [webhook_id, event_type, resend_id],
        ).fetchone()
        if inserted is None:
            return {"status": "duplicate", "webhook_id": webhook_id}

        if event_type not in _MAIL_LOG_UPDATES or resend_id is None:
            return {"status": "ignored", "event_type": event_type}

        mail_row = admin_conn.execute(_MAIL_LOG_UPDATES[event_type], [event_at, resend_id]).fetchone()
        weekly_row = admin_conn.execute(_WEEKLY_UPDATES[event_type], [event_at, resend_id]).fetchone()
        nudge_row = admin_conn.execute(_NUDGE_UPDATES[event_type], [event_at, resend_id]).fetchone()

        bounce = data.get("bounce") if isinstance(data.get("bounce"), dict) else {}
        hard_bounce = event_type == "email.bounced" and str(bounce.get("type") or "").strip().lower() == "permanent"
        unsub_reason: str | None = None
        if weekly_row is not None and (event_type == "email.complained" or hard_bounce):
            admin_conn.execute("update users set weekly_email = false where id = %s", [weekly_row["user_id"]])
            unsub_reason = "complaint" if event_type == "email.complained" else "hard_bounce"
        nudge_unsub = nudge_row is not None and (event_type == "email.complained" or hard_bounce)
        if nudge_unsub:
            admin_conn.execute("update users set nudge_email = false where id = %s", [nudge_row["user_id"]])

    matched = mail_row is not None or weekly_row is not None or nudge_row is not None
    kind = mail_row["kind"] if mail_row is not None else ("weekly" if weekly_row is not None else "nudge" if nudge_row is not None else None)
    if weekly_row is not None:
        with telemetry.bind({"team_id": weekly_row["team_id"], "user_id": weekly_row["user_id"]}):
            telemetry.record("mail.webhook", event_type=event_type, kind=kind, matched=matched)
            if unsub_reason:
                telemetry.record("weekly.unsubscribed", reason=unsub_reason)
    elif nudge_row is not None:
        with telemetry.bind({"team_id": nudge_row["team_id"], "user_id": nudge_row["user_id"]}):
            telemetry.record("mail.webhook", event_type=event_type, kind=kind, matched=matched, nudge=nudge_row["id"])
            if nudge_unsub:
                telemetry.record("nudge.unsubscribed", reason="complaint" if event_type == "email.complained" else "hard_bounce")
    else:
        telemetry.record("mail.webhook", event_type=event_type, kind=kind, matched=matched)

    return {"status": "processed", "event_type": event_type, "matched": matched}


def prune_old_events(admin_conn: Connection) -> None:
    """Drops webhook idempotency rows older than 90 days."""
    admin_conn.execute("delete from resend_webhook_events where received_at < now() - interval '90 days'")
