"""Polar billing integration: schema/grants, webhooks, checkout, portal, sync, mail-in gating, delete-account revoke, admin overrides."""
from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import smtplib
import socket
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest

from classeur import accounts, billing, telemetry_store
from classeur.db import agent_dsn, ensure_agent_login
from classeur.mail_in import serve
from tests.conftest import TEST_URL
from tests.helpers import make_eml

WEBHOOK_SECRET = "polar_whs_test_secret_for_polar_billing_0123456789"
PROD_ESS_M = "prod_ess_month"
PROD_ESS_Y = "prod_ess_year"
PROD_ESS_FOUNDING = "prod_ess_founding_year"
PROD_PRO_M = "prod_pro_month"
PROD_PRO_Y = "prod_pro_year"


@pytest.fixture
def billing_env(monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setenv("POLAR_ENV", "sandbox")
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", "polar_oat_test")
    monkeypatch.setenv("POLAR_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("POLAR_PRODUCT_ESSENTIAL_MONTHLY", PROD_ESS_M)
    monkeypatch.setenv("POLAR_PRODUCT_ESSENTIAL_YEARLY", f"{PROD_ESS_Y}, {PROD_ESS_FOUNDING}")
    monkeypatch.setenv("POLAR_PRODUCT_PRO_MONTHLY", PROD_PRO_M)
    monkeypatch.setenv("POLAR_PRODUCT_PRO_YEARLY", PROD_PRO_Y)


def _sign(body: bytes, *, webhook_id: str, timestamp: int | None = None, secret: str = WEBHOOK_SECRET) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    signed = f"{webhook_id}.{ts}.{body.decode()}".encode()
    if secret.startswith("whsec_"):
        key = base64.b64decode(secret.removeprefix("whsec_"))
    else:
        key = secret.encode("utf-8")
    sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return {
        "content-type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig}",
    }


def _customer_dict(*, customer_id: str = "cust_1", external_id: str | None = "team_1",
                   email: str = "camille@example.com", name: str = "Camille") -> dict:
    return {
        "id": customer_id,
        "created_at": "2026-11-27T09:00:00Z",
        "modified_at": None,
        "metadata": {},
        "external_id": external_id,
        "email": email,
        "email_verified": True,
        "type": "individual",
        "name": name,
        "billing_name": None,
        "billing_address": None,
        "tax_id": None,
        "locale": "en",
        "organization_id": "org_1",
        "default_payment_method_id": None,
        "deleted_at": None,
        "first_user_event_at": None,
        "avatar_url": "https://example.com/a.png",
    }


def _product_dict(product_id: str, interval: str = "month", price: int = 900) -> dict:
    return {
        "id": product_id,
        "created_at": "2026-11-27T09:00:00Z",
        "modified_at": None,
        "trial_interval": None,
        "trial_interval_count": None,
        "name": "Plan",
        "description": None,
        "visibility": "public",
        "recurring_interval": interval,
        "recurring_interval_count": 1,
        "is_recurring": True,
        "is_archived": False,
        "is_deletable": False,
        "organization_id": "org_1",
        "metadata": {},
        "prices": [],
        "benefits": [],
        "medias": [],
        "attached_custom_fields": [],
        "meter_interval": None,
        "meter_interval_count": None,
    }


def _subscription_payload(
    event_type: str,
    *,
    sub_id: str = "sub_1",
    status: str = "active",
    product_id: str = PROD_ESS_M,
    interval: str = "month",
    customer_id: str = "cust_1",
    external_id: str | None = "team_1",
    email: str = "camille@example.com",
    cancel_at_period_end: bool = False,
    current_period_end: str = "2026-12-27T09:00:00Z",
    metadata: dict | None = None,
    event_ts: str | None = None,
) -> bytes:
    ts = event_ts or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    payload = {
        "type": event_type,
        "timestamp": ts,
        "api_version": "2026-10-01",
        "data": {
            "created_at": "2026-11-27T09:00:00Z",
            "modified_at": ts,
            "id": sub_id,
            "amount": 900 if product_id == PROD_ESS_M else 1900,
            "currency": "eur",
            "recurring_interval": interval,
            "recurring_interval_count": 1,
            "status": status,
            "current_period_start": "2026-11-27T09:00:00Z",
            "current_period_end": current_period_end,
            "current_meter_period_start": "2026-11-27T09:00:00Z",
            "current_meter_period_end": current_period_end,
            "trial_start": None,
            "trial_end": None,
            "cancel_at_period_end": cancel_at_period_end,
            "canceled_at": ts if cancel_at_period_end else None,
            "started_at": "2026-11-27T09:00:00Z",
            "ends_at": current_period_end if cancel_at_period_end else None,
            "ended_at": None,
            "past_due_at": ts if status == "past_due" else None,
            "pause_at_period_end": False,
            "paused_at": None,
            "resumes_at": None,
            "customer_id": customer_id,
            "product_id": product_id,
            "discount_id": None,
            "checkout_id": "chk_1",
            "seats": None,
            "units": None,
            "customer_cancellation_reason": None,
            "customer_cancellation_comment": None,
            "metadata": metadata or {},
            "custom_field_data": {},
            "customer": _customer_dict(customer_id=customer_id, external_id=external_id, email=email),
            "product": _product_dict(product_id, interval=interval),
            "discount": None,
            "prices": [],
            "meters": [],
            "pending_update": None,
        },
    }
    return json.dumps(payload).encode()


def _customer_state_payload(
    *,
    customer_id: str = "cust_1",
    external_id: str | None = "team_1",
    email: str = "camille@example.com",
    active_subscriptions: list[dict] | None = None,
    event_ts: str | None = None,
) -> bytes:
    ts = event_ts or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    payload = {
        "type": "customer.state_changed",
        "timestamp": ts,
        "api_version": "2026-10-01",
        "data": {
            **_customer_dict(customer_id=customer_id, external_id=external_id, email=email),
            "active_subscriptions": active_subscriptions or [],
            "granted_benefits": [],
            "active_meters": [],
        },
    }
    return json.dumps(payload).encode()


def _active_sub_dict(
    *,
    sub_id: str = "sub_1",
    product_id: str = PROD_ESS_M,
    interval: str = "month",
    status: str = "active",
    cancel_at_period_end: bool = False,
    current_period_end: str = "2026-12-27T09:00:00Z",
) -> dict:
    return {
        "id": sub_id,
        "created_at": "2026-11-27T09:00:00Z",
        "modified_at": "2026-11-27T09:00:00Z",
        "custom_field_data": {},
        "metadata": {},
        "status": status,
        "amount": 900,
        "currency": "eur",
        "recurring_interval": interval,
        "current_period_start": "2026-11-27T09:00:00Z",
        "current_period_end": current_period_end,
        "trial_start": None,
        "trial_end": None,
        "cancel_at_period_end": cancel_at_period_end,
        "canceled_at": None,
        "started_at": "2026-11-27T09:00:00Z",
        "ends_at": None,
        "product_id": product_id,
        "discount_id": None,
        "seats": None,
        "units": None,
        "meters": [],
    }


def _fake_polar():
    polar = MagicMock()
    polar.__enter__.return_value = polar
    polar.__exit__.return_value = False
    return polar


# ── Schema, grants, and config ──────────────────────────────────────────────────────────────────────────────────────

def test_billing_table_permissions_for_app_and_agent(admin, conn):
    ensure_agent_login(admin, 1)
    # classeur_app reads team_billing, cannot modify it or teams.plan_override, and cannot read billing_webhook_events.
    assert conn.execute("select * from team_billing").fetchall() == []
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("insert into team_billing (team_id) values (1)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update teams set plan_override = 'pro' where id = 1")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("select * from billing_webhook_events")

    with psycopg.connect(agent_dsn(1, TEST_URL), autocommit=True) as model:
        for table in ("public.team_billing", "public.billing_webhook_events", "public.teams"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                model.execute(f"select * from {table}")


def test_validate_config_and_multi_product_mapping(billing_env, monkeypatch):
    billing.validate_config()
    assert billing.product_id_for("essential", "year") == PROD_ESS_Y
    assert billing.plan_for_product(PROD_ESS_Y) == ("essential", "year")
    assert billing.plan_for_product(PROD_ESS_FOUNDING) == ("essential", "year")
    assert billing.plan_for_product("unknown_prod") is None

    # Duplicate product ID across two plans fails fast.
    monkeypatch.setenv("POLAR_PRODUCT_PRO_YEARLY", PROD_ESS_FOUNDING)
    with pytest.raises(RuntimeError, match="multiple plans"):
        billing.validate_config()

    # Invalid POLAR_ENV fails fast.
    monkeypatch.setenv("POLAR_PRODUCT_PRO_YEARLY", PROD_PRO_Y)
    monkeypatch.setenv("POLAR_ENV", "staging")
    with pytest.raises(RuntimeError, match="POLAR_ENV"):
        billing.validate_config()

    # Missing secret fails fast when on, ignored when off.
    monkeypatch.setenv("POLAR_ENV", "sandbox")
    monkeypatch.delenv("POLAR_WEBHOOK_SECRET")
    with pytest.raises(RuntimeError, match="POLAR_WEBHOOK_SECRET"):
        billing.validate_config()
    monkeypatch.setenv("BILLING_ENABLED", "off")
    billing.validate_config()


def test_effective_plan_precedence():
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    future = now + timedelta(days=30)
    past = now - timedelta(seconds=1)

    assert billing.effective_plan(None, None, None, None, now=now) == ("free", "free")
    assert billing.effective_plan("pro", None, "essential", "active", now=now) == ("pro", "override")
    assert billing.effective_plan("essential", future, None, None, now=now) == ("essential", "override")
    assert billing.effective_plan("essential", past, None, None, now=now) == ("free", "free")
    assert billing.effective_plan("essential", past, "pro", "active", now=now) == ("pro", "polar")
    for live in ("active", "trialing", "past_due"):
        assert billing.effective_plan(None, None, "essential", live, now=now) == ("essential", "polar")
    for dead in ("canceled", "revoked", "unpaid", "incomplete", "paused"):
        assert billing.effective_plan(None, None, "pro", dead, now=now) == ("free", "free")


# ── Webhook crypto, lifecycle, idempotency, email fallback ──────────────────────────────────────────────────────────

def test_webhook_signature_validation_and_limits(anon, billing_env, monkeypatch):
    body = _subscription_payload("subscription.active")
    # Missing headers -> 403.
    assert anon.post("/api/webhooks/polar", content=body).status_code == 403
    # Tampered body -> 403.
    headers = _sign(body, webhook_id="msg_tamper")
    assert anon.post("/api/webhooks/polar", content=body + b" ", headers=headers).status_code == 403
    # Expired timestamp -> 403.
    old_headers = _sign(body, webhook_id="msg_old", timestamp=int(time.time()) - 600)
    assert anon.post("/api/webhooks/polar", content=body, headers=old_headers).status_code == 403
    # Oversized body -> 413.
    assert anon.post("/api/webhooks/polar", content=b"x" * (billing.MAX_WEBHOOK_BYTES + 1)).status_code == 413
    # Cross-site headers do NOT block Polar webhooks (HMAC authenticates them instead).
    ok = anon.post("/api/webhooks/polar", content=body,
                   headers={**headers, "origin": "https://polar.sh", "sec-fetch-site": "cross-site"})
    assert ok.status_code == 200 and ok.json()["plan"] == "essential"

    # Also verify standard whsec_<base64> secret format works.
    whsec = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
    monkeypatch.setenv("POLAR_WEBHOOK_SECRET", whsec)
    body2 = _subscription_payload("subscription.updated", product_id=PROD_PRO_Y, interval="year")
    r2 = anon.post("/api/webhooks/polar", content=body2, headers=_sign(body2, webhook_id="msg_whsec", secret=whsec))
    assert r2.status_code == 200 and r2.json()["plan"] == "pro"

    # Unknown future event type with valid signature returns 200 (never causes infinite retries).
    unknown = json.dumps({"type": "future.event", "timestamp": "2026-11-27T12:00:00Z", "data": {}}).encode()
    r3 = anon.post("/api/webhooks/polar", content=unknown, headers=_sign(unknown, webhook_id="msg_unknown", secret=whsec))
    assert r3.status_code == 200 and r3.json()["status"] == "ignored"

    # Unconfigured webhook secret -> 503.
    monkeypatch.delenv("POLAR_WEBHOOK_SECRET")
    assert anon.post("/api/webhooks/polar", content=body, headers=headers).status_code == 503


def test_webhook_full_subscription_lifecycle_idempotency_and_out_of_order(anon, client, admin, billing_env):
    t0 = datetime.now(UTC)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")

    def send(payload: bytes, wid: str):
        r = anon.post("/api/webhooks/polar", content=payload, headers=_sign(payload, webhook_id=wid))
        assert r.status_code == 200
        return r.json()

    # 1. Created (incomplete) -> still Free.
    send(_subscription_payload("subscription.created", status="incomplete", event_ts=iso(t0)), "w1")
    assert client.get("/api/session").json()["billing"]["plan"] == "free"

    # 2. Active (Essential Monthly).
    send(_subscription_payload("subscription.active", status="active", product_id=PROD_ESS_M, interval="month",
                               event_ts=iso(t0 + timedelta(seconds=1))), "w2")
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "essential" and s["source"] == "polar" and s["interval"] == "month" and s["has_portal"] is True
    # The allowance now counts 30-day periods from the subscription's start.
    started = admin.execute("select started_at from team_billing where team_id = 1").fetchone()["started_at"]
    assert started == datetime(2026, 11, 27, 9, tzinfo=UTC)
    assert client.get("/api/usage").json()["resets_at"] == (started + timedelta(days=30)).isoformat()

    # 3. Duplicate webhook-id is a no-op.
    dup = send(_subscription_payload("subscription.revoked", status="canceled", event_ts=iso(t0 + timedelta(seconds=99))), "w2")
    assert dup["status"] == "duplicate"
    assert client.get("/api/session").json()["billing"]["plan"] == "essential"

    # 4. Upgrade to Pro Yearly via subscription.updated.
    send(_subscription_payload("subscription.updated", status="active", product_id=PROD_PRO_Y, interval="year",
                               event_ts=iso(t0 + timedelta(seconds=5))), "w3")
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "pro" and s["interval"] == "year"

    # 5. Out-of-order stale event does NOT downgrade Pro back to Essential.
    stale = send(_subscription_payload("subscription.active", status="active", product_id=PROD_ESS_M, interval="month",
                                       event_ts=iso(t0 + timedelta(seconds=2))), "w4")
    assert stale["status"] == "stale"
    assert client.get("/api/session").json()["billing"]["plan"] == "pro"

    # 6. Canceled at period end -> keeps Pro access with cancel_at_period_end=True.
    send(_subscription_payload("subscription.canceled", status="active", product_id=PROD_PRO_Y, interval="year",
                               cancel_at_period_end=True, event_ts=iso(t0 + timedelta(seconds=10))), "w5")
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "pro" and s["cancel_at_period_end"] is True

    # 7. Past due -> keeps Pro access during Polar retry grace, and customer.state_changed with empty active_subscriptions preserves past_due.
    send(_subscription_payload("subscription.past_due", status="past_due", product_id=PROD_PRO_Y, interval="year",
                               event_ts=iso(t0 + timedelta(seconds=15))), "w6")
    send(_customer_state_payload(active_subscriptions=[], event_ts=iso(t0 + timedelta(seconds=16))), "w7")
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "pro" and s["status"] == "past_due"

    # 8. Older revoked subscription does NOT clobber newer active subscription on the same team.
    send(_subscription_payload("subscription.active", sub_id="sub_new", status="active", product_id=PROD_PRO_Y, interval="year",
                               event_ts=iso(t0 + timedelta(seconds=20))), "w8")
    old_rev = send(_subscription_payload("subscription.revoked", sub_id="sub_1", status="canceled", product_id=PROD_ESS_M,
                                         event_ts=iso(t0 + timedelta(seconds=21))), "w9")
    assert old_rev["reason"] == "older_subscription"
    assert client.get("/api/session").json()["billing"]["plan"] == "pro"

    # 9. Revoking the current subscription drops back to Free while keeping has_portal=True.
    send(_subscription_payload("subscription.revoked", sub_id="sub_new", status="canceled", product_id=PROD_PRO_Y,
                               event_ts=iso(t0 + timedelta(seconds=25))), "w10")
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "free" and s["status"] == "revoked" and s["has_portal"] is True

    # Audit rows never store customer email or name PII.
    stored = admin.execute("select summary from billing_webhook_events").fetchall()
    assert all("camille@example.com" not in json.dumps(r["summary"]) for r in stored)


def test_hand_sent_checkout_link_matches_by_email_and_founding_product_id(anon, client, admin, billing_env, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    # Hand-sent Polar link: no external_id, no metadata.team_id, secondary Founding Plan product ID.
    body = _subscription_payload(
        "subscription.active",
        sub_id="sub_founding",
        product_id=PROD_ESS_FOUNDING,
        interval="year",
        customer_id="cust_founding",
        external_id=None,
        email="CAMILLE@Example.com",
    )
    r = anon.post("/api/webhooks/polar", content=body, headers=_sign(body, webhook_id="w_founding"))
    assert r.status_code == 200 and r.json()["plan"] == "essential"
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "essential" and s["interval"] == "year" and s["has_portal"] is True

    # Unknown buyer email logs warning without storing email PII and returns 200.
    unmatched = _subscription_payload("subscription.active", sub_id="sub_stranger", customer_id="cust_stranger",
                                      external_id=None, email="stranger@example.com")
    r2 = anon.post("/api/webhooks/polar", content=unmatched, headers=_sign(unmatched, webhook_id="w_stranger"))
    assert r2.status_code == 200 and r2.json()["status"] == "unmatched"
    row = admin.execute("select team_id, summary from billing_webhook_events where webhook_id = 'w_stranger'").fetchone()
    assert row["team_id"] is None and "stranger@example.com" not in json.dumps(row["summary"])
    events = telemetry_store.export_rows({"event": "billing.webhook_unmatched_customer"})
    assert len(events) == 1 and events[0]["level"] == "warning"

    # Deleted team reference returns 200 gracefully.
    gone = _subscription_payload("subscription.revoked", sub_id="sub_gone", customer_id="cust_gone", external_id="team_9999")
    r3 = anon.post("/api/webhooks/polar", content=gone, headers=_sign(gone, webhook_id="w_gone"))
    assert r3.status_code == 200 and r3.json()["status"] == "unmatched"


def test_customer_state_changed_picks_highest_tier(anon, client, billing_env):
    body = _customer_state_payload(
        active_subscriptions=[
            _active_sub_dict(sub_id="sub_e", product_id=PROD_ESS_M, interval="month"),
            _active_sub_dict(sub_id="sub_p", product_id=PROD_PRO_Y, interval="year"),
        ],
    )
    r = anon.post("/api/webhooks/polar", content=body, headers=_sign(body, webhook_id="w_state_hi"))
    assert r.status_code == 200 and r.json()["plan"] == "pro"
    assert client.get("/api/session").json()["billing"]["interval"] == "year"


# ── Checkout, Portal, Sync ──────────────────────────────────────────────────────────────────────────────────────────

def test_billing_routes_off_when_disabled(client, anon, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "off")
    assert "billing" not in client.get("/api/session").json()
    assert anon.post("/api/billing/checkout", json={"plan": "essential", "interval": "month"}).status_code == 401
    assert client.post("/api/billing/checkout", json={"plan": "essential", "interval": "month"}).status_code == 404
    assert client.post("/api/billing/portal").status_code == 404
    assert client.post("/api/billing/sync", json={}).status_code == 404


def test_checkout_portal_and_sync_endpoints(client, admin, billing_env, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    monkeypatch.setenv("PUBLIC_HOSTS", "example.test")
    polar = _fake_polar()
    monkeypatch.setattr(billing, "_make_client", lambda: polar)

    # Cross-site refused, invalid plan refused.
    assert client.post("/api/billing/checkout", json={"plan": "essential", "interval": "month"},
                       headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/billing/checkout", json={"plan": "enterprise", "interval": "month"}).status_code == 422

    # Free team starts checkout -> uses external_customer_id + primary product ID + server-built URLs.
    polar.checkouts.create.return_value = SimpleNamespace(id="chk_123", url="https://sandbox.polar.sh/checkout/chk_123")
    r = client.post("/api/billing/checkout", json={"plan": "essential", "interval": "year"})
    assert r.status_code == 200 and r.json() == {"url": "https://sandbox.polar.sh/checkout/chk_123"}
    kwargs = polar.checkouts.create.call_args.kwargs
    assert kwargs["products"] == [PROD_ESS_Y]
    assert kwargs["external_customer_id"] == "team_1"
    assert kwargs["allow_discount_codes"] is True
    assert kwargs["currency"] == "eur"
    assert kwargs["success_url"] == "https://example.test/me?billing=success&checkout_id={CHECKOUT_ID}"
    assert kwargs["return_url"] == "https://example.test/me"

    # Portal fails with 409 before a Polar customer exists.
    assert client.post("/api/billing/portal").status_code == 409

    # Post-checkout sync verifies checkout ownership, pulls CustomerState, unlocks mail_in immediately.
    polar.checkouts.get.return_value = SimpleNamespace(id="chk_123", external_customer_id="team_1", customer_id="cust_1", metadata={})
    polar.customers.get_state.return_value = SimpleNamespace(
        id="cust_1",
        active_subscriptions=[SimpleNamespace(
            id="sub_sync", product_id=PROD_ESS_Y, status="active",
            cancel_at_period_end=False, current_period_end="2027-11-27T09:00:00Z",
        )],
    )
    synced = client.post("/api/billing/sync", json={"checkout_id": "chk_123"})
    assert synced.status_code == 200
    body = synced.json()
    assert body["billing"]["plan"] == "essential" and body["billing"]["interval"] == "year"
    assert body["mail_in"].endswith("@in.example.test")

    # Sync refuses a checkout belonging to another team.
    polar.checkouts.get.return_value = SimpleNamespace(id="chk_other", external_customer_id="team_2", customer_id="cust_2", metadata={})
    assert client.post("/api/billing/sync", json={"checkout_id": "chk_other"}).status_code == 403

    # Duplicate checkout blocked with 409 while subscription is live; portal works instead.
    assert client.post("/api/billing/checkout", json={"plan": "pro", "interval": "month"}).status_code == 409
    polar.customer_sessions.create.return_value = SimpleNamespace(customer_portal_url="https://sandbox.polar.sh/portal/1")
    portal_res = client.post("/api/billing/portal")
    assert portal_res.status_code == 200 and portal_res.json() == {"url": "https://sandbox.polar.sh/portal/1"}
    assert polar.customer_sessions.create.call_args.kwargs == {"customer_id": "cust_1", "return_url": "https://example.test/me"}

    # Returning customer (revoked sub) reuses stored polar_customer_id on next checkout.
    admin.execute("update team_billing set plan = 'free', status = 'revoked' where team_id = 1")
    polar.checkouts.create.reset_mock()
    assert client.post("/api/billing/checkout", json={"plan": "pro", "interval": "month"}).status_code == 200
    assert polar.checkouts.create.call_args.kwargs["customer_id"] == "cust_1"
    assert "external_customer_id" not in polar.checkouts.create.call_args.kwargs


# ── Mail-in plan gating ─────────────────────────────────────────────────────────────────────────────────────────────

def test_mail_in_gated_to_paid_plans_in_session_and_smtp(client, admin, conn, data_dir, billing_env, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    row = admin.execute("select mail_in from users where email = 'camille@example.com'").fetchone()
    addr = f"{row['mail_in']}@in.example.test"

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = serve(port, host="127.0.0.1", daily_max=10)

    def send_mail():
        with smtplib.SMTP("127.0.0.1", port) as smtp:
            return smtp.sendmail("supplier@example.com", addr, make_eml(subject="Facture 42"))

    try:
        # Free team: no mail_in in session and SMTP refuses 550.
        assert "mail_in" not in client.get("/api/session").json()
        with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
            send_mail()
        assert refused.value.recipients[addr][0] == 550

        # Grant Essential override -> mail_in appears and SMTP accepts 250.
        accounts.set_plan_override(admin, 1, "essential")
        assert client.get("/api/session").json()["mail_in"] == addr
        send_mail()
        assert conn.execute("select filename from documents where parent_id is null").fetchall() == [{"filename": "Facture 42.eml"}]

        # Clear override -> back to Free, SMTP refuses 550, users.mail_in stays intact for future re-upgrade.
        accounts.set_plan_override(admin, 1, None)
        assert "mail_in" not in client.get("/api/session").json()
        with pytest.raises(smtplib.SMTPRecipientsRefused) as refused2:
            send_mail()
        assert refused2.value.recipients[addr][0] == 550

        # Teams listed in MAIL_IN_FREE_TEAMS keep mail-in on Free (guests from before billing).
        monkeypatch.setenv("MAIL_IN_FREE_TEAMS", "1, 7")
        assert client.get("/api/session").json()["mail_in"] == addr
        send_mail()
        assert client.get("/api/session").json()["billing"]["plan"] == "free"
        assert admin.execute("select mail_in from users where email = 'camille@example.com'").fetchone()["mail_in"] == row["mail_in"]
    finally:
        server.stop()


# ── Account & team deletion revokes Polar subscription ──────────────────────────────────────────────────────────────

def test_delete_own_account_revokes_polar_subscription_and_fails_closed(admin, billing_env, monkeypatch):
    from fastapi.testclient import TestClient
    from classeur.app import app

    token = accounts.invite(admin, "Camille", "camille@example.com")
    browser = TestClient(app, base_url="http://localhost")
    info = browser.post(f"/api/invite/{token}", json={"password": "correct horse battery"}).json()
    team_id = info["team"]["id"]
    admin.execute(
        """insert into team_billing (team_id, polar_customer_id, polar_subscription_id, plan, interval, status)
           values (%s, 'cust_del', 'sub_del', 'essential', 'month', 'active')""",
        [team_id],
    )

    polar = _fake_polar()
    monkeypatch.setattr(billing, "_make_client", lambda: polar)

    # Polar outage -> fails closed with 503 and keeps team intact.
    polar.subscriptions.revoke.side_effect = RuntimeError("polar down")
    r_fail = browser.post("/api/account/delete", json={"password": "correct horse battery"})
    assert r_fail.status_code == 503
    assert admin.execute("select count(*) as n from teams where id = %s", [team_id]).fetchone()["n"] == 1

    # Polar recovers -> revokes subscription first, then deletes team.
    polar.subscriptions.revoke.side_effect = None
    r_ok = browser.post("/api/account/delete", json={"password": "correct horse battery"})
    assert r_ok.status_code == 200 and r_ok.json()["scope"] == "team"
    polar.subscriptions.revoke.assert_called_with("sub_del")
    assert admin.execute("select count(*) as n from teams where id = %s", [team_id]).fetchone()["n"] == 0


def test_shared_team_member_leaving_keeps_team_subscription(admin, billing_env, monkeypatch):
    from fastapi.testclient import TestClient
    from classeur.app import app

    t1 = accounts.invite(admin, "Alice", "alice@example.com")
    team_id = admin.execute("select team_id from users where email = 'alice@example.com'").fetchone()["team_id"]
    t2 = accounts.invite(admin, "Bob", "bob@example.com", team=team_id)
    for tok in (t1, t2):
        TestClient(app, base_url="http://localhost").post(f"/api/invite/{tok}", json={"password": "correct horse battery"})
    admin.execute(
        """insert into team_billing (team_id, polar_customer_id, polar_subscription_id, plan, interval, status)
           values (%s, 'cust_shared', 'sub_shared', 'pro', 'year', 'active')""",
        [team_id],
    )
    polar = _fake_polar()
    monkeypatch.setattr(billing, "_make_client", lambda: polar)

    bob = TestClient(app, base_url="http://localhost")
    assert bob.post("/api/login", json={"email": "bob@example.com", "password": "correct horse battery"}).status_code == 200
    r = bob.post("/api/account/delete", json={"password": "correct horse battery"})
    assert r.status_code == 200 and r.json()["scope"] == "user"
    polar.subscriptions.revoke.assert_not_called()
    assert admin.execute("select status from team_billing where team_id = %s", [team_id]).fetchone()["status"] == "active"


# ── Admin People UI & CLI plan overrides ────────────────────────────────────────────────────────────────────────────

def test_admin_people_plan_override_and_summary(owner_client, client, anon, admin, conn2):
    from classeur import admin_people
    csrf = {"csrf": admin_people.csrf_token_for(owner_client.cookies.get("classeur_session"))}
    assert anon.post("/admin/people/plan", data={"team": 2, "plan": "pro"}).status_code == 404
    assert client.post("/admin/people/plan", data={"team": 2, "plan": "pro"}).status_code == 404

    future_day = (datetime.now(UTC) + timedelta(days=90)).strftime("%Y-%m-%d")
    page = owner_client.post("/admin/people/plan", data={**csrf, "team": 2, "plan": "essential", "until": future_day})
    assert page.status_code == 200
    assert f"Set Team 2 to essential until {future_day}." in page.text
    assert "1 on a plan you gave" in page.text

    # Add a Polar-paying team 3 and verify paying counter excludes owner's Team 1.
    t3 = admin.execute("insert into teams (name) values ('Payer Co') returning id").fetchone()["id"]
    admin.execute("insert into users (team_id, name, email) values (%s, 'Pat', 'pat@payer.example')", [t3])
    admin.execute(
        """insert into team_billing (team_id, polar_customer_id, polar_subscription_id, plan, interval, status)
           values (%s, 'cust_3', 'sub_3', 'pro', 'year', 'active')""",
        [t3],
    )
    tab = owner_client.get("/admin/telemetry", params={"tab": "people"}).text
    assert "1 paying (0 Essential, 1 Pro)" in tab and "1 on a plan you gave" in tab

    cleared = owner_client.post("/admin/people/plan", data={**csrf, "team": 2, "plan": "auto"})
    assert cleared.status_code == 200 and "Cleared plan override for Team 2" in cleared.text


def test_cli_plan_override_command(admin, conn2, capsys):
    assert accounts.main(["plan", "2", "essential", "--days", "90"]) == 0
    assert "plan override set to essential until" in capsys.readouterr().out
    assert billing.team_plan(admin, 2) == "essential"

    assert accounts.main(["list"]) == 0
    assert "essential(override)" in capsys.readouterr().out

    assert accounts.main(["plan", "2", "auto"]) == 0
    assert "plan override cleared" in capsys.readouterr().out
    assert billing.team_plan(admin, 2) == "free"

    assert accounts.main(["plan", "2", "auto", "--days", "10"]) == 1
    assert "Cannot combine" in capsys.readouterr().err


def test_founding_offer_is_pro_yearly_for_testers(anon, client, admin, billing_env, monkeypatch):
    """Test phase: POLAR_PRODUCT_FOUNDING set -> the app offers only the Founding plan, which is Pro billed yearly."""
    PROD_FOUNDING = "prod_founding_pro_year"
    assert client.get("/api/session").json()["billing"]["offer"] is None
    monkeypatch.setenv("POLAR_PRODUCT_FOUNDING", PROD_FOUNDING)
    billing.validate_config()
    assert billing.plan_for_product(PROD_FOUNDING) == ("pro", "year")
    s = client.get("/api/session").json()["billing"]
    assert s["offer"] == "founding" and s["founding"] is False

    polar = _fake_polar()
    monkeypatch.setattr(billing, "_make_client", lambda: polar)
    polar.checkouts.create.return_value = SimpleNamespace(id="chk_f", url="https://sandbox.polar.sh/checkout/chk_f")
    assert client.post("/api/billing/checkout", json={"plan": "founding", "interval": "year"}).status_code == 200
    kwargs = polar.checkouts.create.call_args.kwargs
    assert kwargs["products"] == [PROD_FOUNDING]
    assert kwargs["metadata"]["plan"] == "pro" and kwargs["metadata"]["interval"] == "year"

    body = _subscription_payload("subscription.active", sub_id="sub_f", product_id=PROD_FOUNDING, interval="year")
    r = anon.post("/api/webhooks/polar", content=body, headers=_sign(body, webhook_id="w_f"))
    assert r.status_code == 200 and r.json()["plan"] == "pro"
    s = client.get("/api/session").json()["billing"]
    assert s["plan"] == "pro" and s["founding"] is True

    # Seats: a live Founding subscription takes one; when none are left the offer and its checkout go away.
    assert anon.get("/api/founding").json() == {"seats": billing.FOUNDING_SEATS, "left": billing.FOUNDING_SEATS - 1}
    monkeypatch.setattr(billing, "FOUNDING_SEATS", 1)
    assert anon.get("/api/founding").json()["left"] == 0
    assert client.get("/api/session").json()["billing"]["offer"] is None
    with pytest.raises(billing.BillingError, match="sold out"):
        billing.create_checkout(admin, team_id=2, email="", name="", plan="founding", interval="year", base_url="http://x")

    # The same ID on a normal plan too is a configuration mistake.
    monkeypatch.setenv("POLAR_PRODUCT_PRO_YEARLY", f"{PROD_PRO_Y},{PROD_FOUNDING}")
    with pytest.raises(RuntimeError):
        billing.validate_config()
