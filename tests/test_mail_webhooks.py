"""Resend webhooks: Svix HMAC verification, delivery/open/click/bounce/complaint tracking, idempotency, privacy."""
import base64
from datetime import date
import hashlib
import hmac
import json
import time

from classeur import mail_webhooks, telemetry_store

RAW_KEY = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(RAW_KEY).decode("ascii")
OLD_KEY = b"fedcba9876543210fedcba9876543210"
OLD_SECRET = "whsec_" + base64.b64encode(OLD_KEY).decode("ascii")


def _sign(body: bytes, *, msg_id: str, secret: str = SECRET, ts: int | None = None, extra_sigs: str = "") -> dict[str, str]:
    stamp = str(int(time.time()) if ts is None else ts)
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{stamp}.".encode("utf-8") + body, hashlib.sha256).digest()).decode("ascii")
    header = f"{extra_sigs} v1,{sig}".strip() if extra_sigs else f"v1,{sig}"
    return {
        "svix-id": msg_id,
        "svix-timestamp": stamp,
        "svix-signature": header,
        "content-type": "application/json",
    }


def _payload(event_type: str, email_id: str, *, created_at: str = "2026-11-30T08:15:00.000Z", extra: dict | None = None) -> bytes:
    data = {"email_id": email_id, "to": ["camille@example.com"], "subject": "Your week: 2 missing invoices"}
    if extra:
        data.update(extra)
    return json.dumps({"type": event_type, "created_at": created_at, "data": data}).encode("utf-8")


def _seed_weekly(admin, resend_id: str = "re_weekly_1") -> tuple[int, int]:
    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x') returning id"
    ).fetchone()["id"]
    wid = admin.execute(
        """insert into weekly_emails (team_id, user_id, week, status, sent_at, resend_id, subject)
           values (1, %s, %s, 'sent', now(), %s, 'Your week') returning id""",
        [user_id, date(2026, 11, 30), resend_id],
    ).fetchone()["id"]
    admin.execute(
        "insert into mail_log (kind, to_hash, resend_id) values ('weekly', 'hash_camille', %s)",
        [resend_id],
    )
    return user_id, wid


def test_webhook_rejects_unconfigured_bad_signature_replay_and_oversize(anon, monkeypatch):
    body = _payload("email.delivered", "re_1")
    monkeypatch.delenv("RESEND_WEBHOOK_SECRET", raising=False)
    assert anon.post("/api/webhooks/resend", content=body, headers=_sign(body, msg_id="msg_1")).status_code == 503

    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    # Missing signature headers.
    assert anon.post("/api/webhooks/resend", content=body).status_code == 403
    # Tampered body.
    assert anon.post("/api/webhooks/resend", content=body + b" ", headers=_sign(body, msg_id="msg_2")).status_code == 403
    # Wrong signing key.
    assert anon.post("/api/webhooks/resend", content=body, headers=_sign(body, msg_id="msg_3", secret=OLD_SECRET)).status_code == 403
    # Expired timestamp (> 5 minutes old).
    old = int(time.time()) - 600
    assert anon.post("/api/webhooks/resend", content=body, headers=_sign(body, msg_id="msg_4", ts=old)).status_code == 403
    # Future timestamp (> 5 minutes ahead).
    future = int(time.time()) + 600
    assert anon.post("/api/webhooks/resend", content=body, headers=_sign(body, msg_id="msg_5", ts=future)).status_code == 403
    # Oversize body.
    assert anon.post("/api/webhooks/resend", content=b"x" * (mail_webhooks.MAX_WEBHOOK_BYTES + 1)).status_code == 413
    # Valid signature on malformed JSON -> 400.
    bad_json = b"{not json"
    assert anon.post("/api/webhooks/resend", content=bad_json, headers=_sign(bad_json, msg_id="msg_6")).status_code == 400


def test_delivered_opened_clicked_idempotency_and_rotation(anon, admin, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    _, wid = _seed_weekly(admin, "re_w1")

    # Secret rotation: multiple space-separated signatures where the second matches.
    delivered = _payload("email.delivered", "re_w1", created_at="2026-11-30T08:01:00Z")
    r = anon.post(
        "/api/webhooks/resend",
        content=delivered,
        headers=_sign(delivered, msg_id="msg_del", extra_sigs="v1,invalidSignatureHere=="),
    )
    assert r.status_code == 200 and r.json() == {"received": True, "status": "processed", "event_type": "email.delivered", "matched": True}

    # First open.
    open1 = _payload("email.opened", "re_w1", created_at="2026-11-30T08:05:00Z")
    r_open1 = anon.post("/api/webhooks/resend", content=open1, headers=_sign(open1, msg_id="msg_open_1"))
    assert r_open1.status_code == 200 and r_open1.json()["status"] == "processed"

    # Duplicate svix-id: ignored cleanly and does not bump open_count.
    r_dup = anon.post("/api/webhooks/resend", content=open1, headers=_sign(open1, msg_id="msg_open_1"))
    assert r_dup.status_code == 200 and r_dup.json() == {"received": True, "status": "duplicate", "webhook_id": "msg_open_1"}

    # Second distinct open: keeps first opened_at and increments open_count to 2.
    open2 = _payload("email.opened", "re_w1", created_at="2026-11-30T09:00:00Z")
    assert anon.post("/api/webhooks/resend", content=open2, headers=_sign(open2, msg_id="msg_open_2")).status_code == 200

    # Click containing a secret action link URL: must track timestamp & count without storing the URL or address.
    secret_link = "https://example.test/w/SUPER_SECRET_TOKEN_XYZ"
    click = _payload("email.clicked", "re_w1", created_at="2026-11-30T08:06:00Z", extra={"click": {"link": secret_link}})
    assert anon.post("/api/webhooks/resend", content=click, headers=_sign(click, msg_id="msg_click_1")).status_code == 200

    we = admin.execute("select * from weekly_emails where id = %s", [wid]).fetchone()
    assert we["delivered_at"].isoformat() == "2026-11-30T08:01:00+00:00"
    assert we["opened_at"].isoformat() == "2026-11-30T08:05:00+00:00"
    assert we["clicked_at"].isoformat() == "2026-11-30T08:06:00+00:00"
    assert we["open_count"] == 2 and we["click_count"] == 1

    ml = admin.execute("select * from mail_log where resend_id = 're_w1'").fetchone()
    assert ml["delivered_at"] is not None and ml["opened_at"] is not None and ml["clicked_at"] is not None

    # Privacy: neither the secret action link nor the email address appear in DB event log or telemetry.
    logged = admin.execute("select * from resend_webhook_events").fetchall()
    assert "SUPER_SECRET_TOKEN_XYZ" not in str(logged) and "camille@example.com" not in str(logged)
    tel_events = telemetry_store.export_rows({}, limit=100)
    assert any(e.get("event") == "mail.webhook" for e in tel_events)
    assert "SUPER_SECRET_TOKEN_XYZ" not in str(tel_events) and "camille@example.com" not in str(tel_events)


def test_bounced_and_complaint_turns_off_weekly_email(anon, admin, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    user_id, wid = _seed_weekly(admin, "re_w2")
    assert admin.execute("select weekly_email from users where id = %s", [user_id]).fetchone()["weekly_email"] is True

    # Soft/transient bounce records bounced_at without turning off weekly_email.
    soft_bounce = _payload("email.bounced", "re_w2", created_at="2026-11-30T08:02:00Z", extra={"bounce": {"type": "Transient"}})
    assert anon.post("/api/webhooks/resend", content=soft_bounce, headers=_sign(soft_bounce, msg_id="msg_bounce")).status_code == 200
    assert admin.execute("select bounced_at from weekly_emails where id = %s", [wid]).fetchone()["bounced_at"] is not None
    assert admin.execute("select weekly_email from users where id = %s", [user_id]).fetchone()["weekly_email"] is True

    # Spam complaint turns off weekly_email.
    complaint = _payload("email.complained", "re_w2", created_at="2026-11-30T08:03:00Z")
    assert anon.post("/api/webhooks/resend", content=complaint, headers=_sign(complaint, msg_id="msg_comp")).status_code == 200
    assert admin.execute("select complained_at from weekly_emails where id = %s", [wid]).fetchone()["complained_at"] is not None
    assert admin.execute("select weekly_email from users where id = %s", [user_id]).fetchone()["weekly_email"] is False

    # Hard/permanent bounce also turns off weekly_email.
    admin.execute("update users set weekly_email = true where id = %s", [user_id])
    hard_bounce = _payload("email.bounced", "re_w2", created_at="2026-11-30T08:04:00Z", extra={"bounce": {"type": "Permanent"}})
    assert anon.post("/api/webhooks/resend", content=hard_bounce, headers=_sign(hard_bounce, msg_id="msg_hard_bounce")).status_code == 200
    assert admin.execute("select weekly_email from users where id = %s", [user_id]).fetchone()["weekly_email"] is False


def test_unknown_event_or_unmatched_email_id_returns_200(anon, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    unknown = _payload("email.sent", "re_unknown")
    r1 = anon.post("/api/webhooks/resend", content=unknown, headers=_sign(unknown, msg_id="msg_sent"))
    assert r1.status_code == 200 and r1.json() == {"received": True, "status": "ignored", "event_type": "email.sent"}

    unmatched = _payload("email.opened", "re_does_not_exist")
    r2 = anon.post("/api/webhooks/resend", content=unmatched, headers=_sign(unmatched, msg_id="msg_unmatched"))
    assert r2.status_code == 200 and r2.json() == {"received": True, "status": "processed", "event_type": "email.opened", "matched": False}


def test_webhook_marks_nudge_opened_and_clicked(anon, admin, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Nina', 'nina@example.com', 'x') returning id"
    ).fetchone()["id"]
    nid = admin.execute(
        "insert into nudge_emails (user_id, email, dedupe_key, status, sent_at, resend_id) "
        "values (%s, '1a', '1a', 'sent', now(), 're_n1') returning id", [user_id]).fetchone()["id"]
    for kind, mid in (("opened", "m_o"), ("clicked", "m_c")):
        body = _payload(f"email.{kind}", "re_n1", created_at="2026-12-01T08:00:00Z")
        r = anon.post("/api/webhooks/resend", content=body, headers=_sign(body, msg_id=mid))
        assert r.status_code == 200 and r.json()["matched"] is True
    row = admin.execute("select opened_at, clicked_at from nudge_emails where id = %s", [nid]).fetchone()
    assert row["opened_at"] is not None and row["clicked_at"] is not None


def test_complaint_or_hard_bounce_on_nudge_turns_off_nudge_email_only(anon, admin, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Omar', 'omar@example.com', 'x') returning id"
    ).fetchone()["id"]
    admin.execute("insert into nudge_emails (user_id, email, dedupe_key, status, sent_at, resend_id) "
                  "values (%s, '1a', '1a', 'sent', now(), 're_n2')", [user_id])

    def flags():
        return admin.execute("select nudge_email, weekly_email from users where id = %s", [user_id]).fetchone()

    soft = _payload("email.bounced", "re_n2", extra={"bounce": {"type": "transient"}})
    assert anon.post("/api/webhooks/resend", content=soft, headers=_sign(soft, msg_id="m_soft")).status_code == 200
    assert flags()["nudge_email"] is True
    spam = _payload("email.complained", "re_n2")
    assert anon.post("/api/webhooks/resend", content=spam, headers=_sign(spam, msg_id="m_spam")).status_code == 200
    assert flags() == {"nudge_email": False, "weekly_email": True}
    events = telemetry_store.export_rows({}, limit=100)
    assert any(e.get("event") == "nudge.unsubscribed" and e.get("user_id") == user_id for e in events)
    assert any(e.get("event") == "mail.webhook" and e.get("kind") == "nudge" and e.get("team_id") == 1 for e in events)
