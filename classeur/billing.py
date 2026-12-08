"""Polar billing integration: plans, checkout, customer portal, webhooks, and mail-in gating.

Environment variables:
  BILLING_ENABLED                    on/off (default off). Shared by `app` and `mail` (non-secret).
  MAIL_IN_FREE_TEAMS                 Team ids that keep mail-in on Free ("1,4"). Shared by `app` and `mail`.
  POLAR_ENV                          sandbox or production (default sandbox). `app` only.
  POLAR_ACCESS_TOKEN                 Polar Organization Access Token. `app` only.
  POLAR_WEBHOOK_SECRET               Polar Standard Webhooks signing secret. `app` only.
  POLAR_PRODUCT_ESSENTIAL_MONTHLY    Comma-separated Polar product IDs (first used for new checkouts).
  POLAR_PRODUCT_ESSENTIAL_YEARLY     Comma-separated Polar product IDs (supports founding/legacy IDs).
  POLAR_PRODUCT_PRO_MONTHLY          Comma-separated Polar product IDs.
  POLAR_PRODUCT_PRO_YEARLY           Comma-separated Polar product IDs.
  POLAR_PRODUCT_FOUNDING             Optional. The Founding plan (Pro, billed yearly, at the Essential price) for the
                                     test phase: while set, the app offers only this plan.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import os
import re
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import telemetry
from classeur.readers.mail import mail_in_domain, mail_in_team

# Single source of truth for plan allowances (only enforced with BILLING_ENABLED=on).
PLANS: dict[str, dict[str, Any]] = {
    "free": {"documents_per_month": 30, "questions_per_month": 30, "storage_gb": 1, "archive_free": 0, "mail_in": False},
    "essential": {"documents_per_month": 300, "questions_per_month": 300, "storage_gb": 5, "archive_free": 1000, "mail_in": True},
    "pro": {"documents_per_month": 1500, "questions_per_month": 1500, "storage_gb": 25, "archive_free": 1000, "mail_in": True},
}
PLAN_RANK = {"free": 0, "essential": 1, "pro": 2}
PAID_PLANS = ("essential", "pro")
INTERVALS = ("month", "year")

# Polar subscription statuses that keep paid access (past_due retains access during Polar's retry grace period).
LIVE_STATUSES = frozenset({"active", "trialing", "past_due"})
VALID_STATUSES = frozenset({
    "none", "incomplete", "incomplete_expired", "trialing", "active",
    "past_due", "canceled", "revoked", "unpaid", "paused", "trial_ended",
})
SUBSCRIPTION_EVENTS = frozenset({
    "subscription.created", "subscription.active", "subscription.updated",
    "subscription.canceled", "subscription.uncanceled", "subscription.revoked",
    "subscription.past_due", "subscription.paused", "subscription.resumed",
})

PRODUCT_ENV: dict[tuple[str, str], str] = {
    ("essential", "month"): "POLAR_PRODUCT_ESSENTIAL_MONTHLY",
    ("essential", "year"): "POLAR_PRODUCT_ESSENTIAL_YEARLY",
    ("pro", "month"): "POLAR_PRODUCT_PRO_MONTHLY",
    ("pro", "year"): "POLAR_PRODUCT_PRO_YEARLY",
}

FOUNDING_ENV = "POLAR_PRODUCT_FOUNDING"
FOUNDING_PLAN = ("pro", "year")

MAX_WEBHOOK_BYTES = 256 * 1024
_EXTERNAL_ID = re.compile(r"^team_([1-9][0-9]*)$")
_SUB_STATUS_RANK = {
    "incomplete": 0, "trialing": 1, "paused": 1, "active": 2, "past_due": 2,
    "canceled": 3, "unpaid": 4, "trial_ended": 4, "incomplete_expired": 4, "revoked": 5,
}


class BillingError(Exception):
    """A billing operation failed with a user-facing HTTP status and sentence."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class BillingUnavailableError(BillingError):
    def __init__(self, message: str = "Billing is temporarily unavailable. Please try again."):
        super().__init__(503, message)


class WebhookSignatureError(BillingError):
    def __init__(self, message: str = "Invalid webhook signature."):
        super().__init__(403, message)


def billing_enabled() -> bool:
    return os.environ.get("BILLING_ENABLED", "off").strip().lower() in ("1", "true", "on", "yes")


def polar_env() -> str:
    return (os.environ.get("POLAR_ENV") or "sandbox").strip().lower()


def polar_access_token() -> str:
    return os.environ.get("POLAR_ACCESS_TOKEN", "").strip()


def polar_webhook_secret() -> str:
    return os.environ.get("POLAR_WEBHOOK_SECRET", "").strip()


def _product_ids(env_name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(env_name, "").split(",") if part.strip()]


def product_id_for(plan: str, interval: str) -> str:
    if (plan, interval) not in PRODUCT_ENV:
        raise BillingError(422, "Unknown plan or billing interval.")
    ids = _product_ids(PRODUCT_ENV[(plan, interval)])
    if not ids:
        raise BillingUnavailableError("This plan is not configured for checkout yet.")
    return ids[0]


# The Founding plan is for the first customers only: the landing shows how many seats are left, and checkout stops
# offering it once they are taken. A seat is a live Founding subscription, so a cancelled one frees its seat.
FOUNDING_SEATS = int(os.environ.get("FOUNDING_SEATS", "25"))


def founding_left(conn: Connection | None = None) -> int | None:
    """Founding seats still open, or None when the plan is not offered at all."""
    ids = _product_ids(FOUNDING_ENV)
    if not ids:
        return None
    if conn is None:
        from classeur.db import connect

        with connect() as conn:
            return founding_left(conn)
    row = conn.execute("select count(*) as n from team_billing where polar_product_id = any(%s) and status = any(%s)",
                       [ids, list(LIVE_STATUSES)]).fetchone()
    return max(0, FOUNDING_SEATS - row["n"])


def founding_offer() -> bool:
    return bool(founding_left())


def plan_for_product(product_id: str | None) -> tuple[str, str] | None:
    if not product_id:
        return None
    if product_id in _product_ids(FOUNDING_ENV):
        return FOUNDING_PLAN
    for key, env_name in PRODUCT_ENV.items():
        if product_id in _product_ids(env_name):
            return key
    return None


def validate_config() -> None:
    """Called at app startup when BILLING_ENABLED=on so misconfiguration fails fast."""
    if not billing_enabled():
        return
    if polar_env() not in ("sandbox", "production"):
        raise RuntimeError("BILLING_ENABLED=on: POLAR_ENV must be 'sandbox' or 'production'.")
    missing = [name for name in ("POLAR_ACCESS_TOKEN", "POLAR_WEBHOOK_SECRET") if not os.environ.get(name, "").strip()]
    seen: dict[str, tuple[str, str]] = {}
    for key, env_name in [*PRODUCT_ENV.items(), (("founding", "year"), FOUNDING_ENV)]:
        ids = _product_ids(env_name)
        if not ids and env_name != FOUNDING_ENV:
            missing.append(env_name)
        for pid in ids:
            if pid in seen and seen[pid] != key:
                raise RuntimeError(f"BILLING_ENABLED=on: Polar product ID {pid} is assigned to multiple plans.")
            seen[pid] = key
    if missing:
        raise RuntimeError(f"BILLING_ENABLED=on: missing Polar configuration: {', '.join(missing)}.")


def external_customer_id(team_id: int) -> str:
    return f"team_{int(team_id)}"


def parse_team_id(value: str | None) -> int | None:
    if not value:
        return None
    match = _EXTERNAL_ID.fullmatch(value.strip())
    return int(match.group(1)) if match else None


def public_base_url(request=None) -> str:
    hosts = [h.strip() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()]
    if hosts:
        return f"https://{hosts[0]}"
    if request is not None:
        host = request.headers.get("host") or request.url.netloc or "localhost:8000"
        scheme = request.url.scheme if request.url.scheme in ("http", "https") else "http"
        return f"{scheme}://{host}"
    return "http://localhost:8000"


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return None


def _iso(value: Any) -> str | None:
    dt = _as_utc(value)
    return dt.isoformat() if dt is not None else None


def override_active(plan_override: str | None, plan_override_until: datetime | None, *, now: datetime | None = None) -> bool:
    if plan_override not in PLANS:
        return False
    until = _as_utc(plan_override_until)
    return until is None or until > _utc_now(now)


def effective_plan(
    plan_override: str | None,
    plan_override_until: datetime | None,
    sub_plan: str | None,
    sub_status: str | None,
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Returns (plan, source) where source is 'override', 'polar', or 'free'."""
    if override_active(plan_override, plan_override_until, now=now):
        return plan_override, "override"  # type: ignore[return-value]
    if sub_status in LIVE_STATUSES and sub_plan in PAID_PLANS:
        return sub_plan, "polar"  # type: ignore[return-value]
    return "free", "free"


def billing_snapshot(row: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The `billing` object returned by GET /api/session when BILLING_ENABLED=on."""
    plan, source = effective_plan(
        row.get("plan_override"),
        row.get("plan_override_until"),
        row.get("sub_plan"),
        row.get("sub_status"),
        now=now,
    )
    sub_status = row.get("sub_status") or "none"
    live_sub = sub_status in LIVE_STATUSES
    return {
        "plan": plan,
        "source": source,
        "interval": row.get("sub_interval") if (source == "polar" or live_sub) else None,
        "status": sub_status,
        "cancel_at_period_end": bool(row.get("cancel_at_period_end")) if live_sub else False,
        "current_period_end": _iso(row.get("current_period_end")) if live_sub else None,
        "override_until": _iso(row.get("plan_override_until")) if source == "override" else None,
        "has_portal": bool(row.get("polar_customer_id")),
        "offer": "founding" if founding_offer() else None,
        "founding": source == "polar" and row.get("polar_product_id") in _product_ids(FOUNDING_ENV),
    }


def team_has_mail_in(team_id: int, plan: str) -> bool:
    # MAIL_IN_FREE_TEAMS: team ids that keep mail-in on Free (the guests from before billing went live).
    kept = str(team_id) in os.environ.get("MAIL_IN_FREE_TEAMS", "").replace(",", " ").split()
    paid = bool(PLANS.get(plan, {}).get("mail_in"))
    return bool(mail_in_domain()) and mail_in_team(team_id) and (not billing_enabled() or paid or kept)


def team_plan(conn: Connection, team_id: int) -> str:
    """Reads a team's effective plan (works as classeur_app or superuser)."""
    row = conn.execute(
        """select t.plan_override, t.plan_override_until, b.plan as sub_plan, b.status as sub_status
           from teams t left join team_billing b on b.team_id = t.id
           where t.id = %s""",
        [team_id],
    ).fetchone()
    if row is None:
        return "free"
    return effective_plan(row["plan_override"], row["plan_override_until"], row["sub_plan"], row["sub_status"])[0]


def team_has_mail_in_conn(conn: Connection, team_id: int) -> bool:
    if not mail_in_domain() or not mail_in_team(team_id):
        return False
    if not billing_enabled():
        return True
    return team_has_mail_in(team_id, team_plan(conn, team_id))


# Polar API client access.

def _make_client():
    from polar.v2026_10 import Polar

    token = polar_access_token()
    if not token:
        raise BillingUnavailableError("Polar access token is not configured.")
    return Polar(access_token=token, environment=polar_env())  # type: ignore[arg-type]


@contextmanager
def _polar_client(client=None):
    if client is not None:
        yield client
        return
    created = _make_client()
    if hasattr(created, "__enter__"):
        with created as entered:
            yield entered
    else:
        yield created


def _is_not_found(exc: Exception) -> bool:
    from polar import PolarClientError
    from polar.v2026_10 import errors as polar_errors

    if isinstance(exc, (polar_errors.ResourceNotFound, polar_errors.AlreadyCanceledSubscription)):
        return True
    return isinstance(exc, PolarClientError) and exc.status_code in (404, 410)


def _billing_row(conn: Connection, team_id: int) -> dict[str, Any] | None:
    return conn.execute("select * from team_billing where team_id = %s", [team_id]).fetchone()


def create_checkout(
    admin_conn: Connection,
    *,
    team_id: int,
    email: str,
    name: str,
    plan: str,
    interval: str,
    base_url: str,
    lang: str = "en",
    source: str = "plan",
    client=None,
) -> str:
    """Creates a Polar checkout URL for a team without an active Polar subscription. `source` names the offer that was
    clicked, kept on the checkout for the funnel."""
    if not billing_enabled():
        raise BillingError(404, "Billing is not enabled.")
    product_id = None
    if plan == "founding":
        ids = _product_ids(FOUNDING_ENV)
        if not ids:
            raise BillingError(422, "The Founding plan is not offered.")
        if not founding_left(admin_conn):
            raise BillingError(409, "The Founding plan is sold out.")
        product_id, (plan, interval) = ids[0], FOUNDING_PLAN
    elif plan not in PAID_PLANS or interval not in INTERVALS:
        raise BillingError(422, "Choose Essential or Pro, billed monthly or yearly.")
    existing = _billing_row(admin_conn, team_id)
    if existing and existing["status"] in LIVE_STATUSES and existing["polar_subscription_id"]:
        raise BillingError(409, "Your workspace already has an active subscription. Use Manage subscription to change plans.")

    product_id = product_id or product_id_for(plan, interval)
    payload: dict[str, Any] = {
        "products": [product_id],
        "allow_discount_codes": True,
        "currency": "eur",  # prices are set in euros; without it Polar may charge in the organization's default (USD)
        "locale": "fr" if lang == "fr" else "en",
        "metadata": {"team_id": str(team_id), "plan": plan, "interval": interval, "source": source},
        "success_url": f"{base_url}/me?billing=success&checkout_id={{CHECKOUT_ID}}",
        "return_url": f"{base_url}/me",
    }
    if existing and existing["polar_customer_id"]:
        payload["customer_id"] = existing["polar_customer_id"]
    else:
        payload["external_customer_id"] = external_customer_id(team_id)
        if email:
            payload["customer_email"] = email
        if name:
            payload["customer_name"] = name

    from polar import PolarError

    try:
        with _polar_client(client) as polar:
            checkout = polar.checkouts.create(**payload)
    except BillingError:
        raise
    except PolarError as exc:
        telemetry.record_exception("billing.checkout_error", exc, team_id=team_id, plan=plan, interval=interval)
        raise BillingUnavailableError("Could not start checkout right now. Please try again.") from exc
    except Exception as exc:
        telemetry.record_exception("billing.checkout_error", exc, team_id=team_id, plan=plan, interval=interval)
        raise BillingUnavailableError("Could not start checkout right now. Please try again.") from exc

    telemetry.record("billing.checkout_created", team_id=team_id, plan=plan, interval=interval, checkout_id=checkout.id,
                     source=source)
    return checkout.url


def create_portal_session(
    admin_conn: Connection,
    *,
    team_id: int,
    base_url: str,
    client=None,
) -> str:
    """Creates a Polar Customer Portal session URL for an existing Polar customer."""
    if not billing_enabled():
        raise BillingError(404, "Billing is not enabled.")
    existing = _billing_row(admin_conn, team_id)
    if not existing or not existing["polar_customer_id"]:
        raise BillingError(409, "There is no billing account to manage yet.")

    from polar import PolarError

    try:
        with _polar_client(client) as polar:
            session = polar.customer_sessions.create(
                customer_id=existing["polar_customer_id"],
                return_url=f"{base_url}/me",
            )
    except BillingError:
        raise
    except PolarError as exc:
        telemetry.record_exception("billing.portal_error", exc, team_id=team_id)
        raise BillingUnavailableError("Could not open the billing portal right now. Please try again.") from exc
    except Exception as exc:
        telemetry.record_exception("billing.portal_error", exc, team_id=team_id)
        raise BillingUnavailableError("Could not open the billing portal right now. Please try again.") from exc

    telemetry.record("billing.portal_opened", team_id=team_id)
    return session.customer_portal_url


def _pick_active_subscription(active_subs: list[Any]) -> tuple[Any, str, str] | None:
    """Chooses the highest-tier mapped subscription from CustomerState.active_subscriptions."""
    candidates: list[tuple[tuple[int, int, float], Any, str, str]] = []
    for sub in active_subs or []:
        mapped = plan_for_product(getattr(sub, "product_id", None))
        if mapped is None:
            continue
        plan, interval = mapped
        end = _as_utc(getattr(sub, "current_period_end", None))
        score = (PLAN_RANK[plan], 1 if interval == "year" else 0, end.timestamp() if end else 0.0)
        candidates.append((score, sub, plan, interval))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, sub, plan, interval = candidates[0]
    return sub, plan, interval


def _upsert_billing(
    conn: Connection,
    *,
    team_id: int,
    polar_customer_id: str | None,
    polar_subscription_id: str | None,
    polar_product_id: str | None,
    plan: str,
    interval: str | None,
    status: str,
    cancel_at_period_end: bool,
    current_period_end: datetime | None,
    last_event_at: datetime | None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    clean_status = status if status in VALID_STATUSES else "none"
    clean_interval = interval if interval in INTERVALS else None
    return conn.execute(
        """insert into team_billing (
             team_id, polar_customer_id, polar_subscription_id, polar_product_id,
             plan, interval, status, cancel_at_period_end, current_period_end, last_event_at, started_at, updated_at
           ) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
           on conflict (team_id) do update set
             polar_customer_id = coalesce(team_billing.polar_customer_id, excluded.polar_customer_id),
             polar_subscription_id = coalesce(excluded.polar_subscription_id, team_billing.polar_subscription_id),
             polar_product_id = coalesce(excluded.polar_product_id, team_billing.polar_product_id),
             plan = excluded.plan,
             interval = excluded.interval,
             status = excluded.status,
             cancel_at_period_end = excluded.cancel_at_period_end,
             current_period_end = excluded.current_period_end,
             started_at = excluded.started_at,
             last_event_at = greatest(coalesce(team_billing.last_event_at, excluded.last_event_at),
                                      coalesce(excluded.last_event_at, team_billing.last_event_at)),
             updated_at = now()
           returning *""",
        [
            team_id, polar_customer_id, polar_subscription_id, polar_product_id,
            plan, clean_interval, clean_status, cancel_at_period_end, current_period_end, last_event_at, started_at,
        ],
    ).fetchone()


def _reconcile_customer_state(
    conn: Connection,
    *,
    team_id: int,
    state: Any,
    event_ts: datetime | None,
) -> dict[str, Any]:
    """Reconciles a Polar CustomerState object into team_billing (caller holds row lock on teams)."""
    existing = _billing_row(conn, team_id)
    customer_id = getattr(state, "id", None)
    picked = _pick_active_subscription(getattr(state, "active_subscriptions", None) or [])
    if picked is not None:
        sub, plan, interval = picked
        status = getattr(sub, "status", None) or "active"
        return _upsert_billing(
            conn,
            team_id=team_id,
            polar_customer_id=customer_id,
            polar_subscription_id=getattr(sub, "id", None),
            polar_product_id=getattr(sub, "product_id", None),
            plan=plan if status in LIVE_STATUSES else "free",
            interval=interval,
            status=status,
            cancel_at_period_end=bool(getattr(sub, "cancel_at_period_end", False)),
            current_period_end=_as_utc(getattr(sub, "current_period_end", None)),
            last_event_at=event_ts,
            started_at=_as_utc(getattr(sub, "started_at", None)),
        )

    # Polar omits past_due subscriptions from active_subscriptions; let subscription.* own past_due -> revoked.
    if existing and existing["status"] == "past_due":
        return _upsert_billing(
            conn,
            team_id=team_id,
            polar_customer_id=customer_id or existing["polar_customer_id"],
            polar_subscription_id=existing["polar_subscription_id"],
            polar_product_id=existing["polar_product_id"],
            plan=existing["plan"],
            interval=existing["interval"],
            status=existing["status"],
            cancel_at_period_end=bool(existing["cancel_at_period_end"]),
            current_period_end=existing["current_period_end"],
            last_event_at=event_ts,
            started_at=existing.get("started_at"),
        )

    next_status = "revoked" if (existing and existing["status"] in LIVE_STATUSES) else (existing["status"] if existing else "none")
    return _upsert_billing(
        conn,
        team_id=team_id,
        polar_customer_id=customer_id or (existing["polar_customer_id"] if existing else None),
        polar_subscription_id=existing["polar_subscription_id"] if existing else None,
        polar_product_id=existing["polar_product_id"] if existing else None,
        plan="free",
        interval=None,
        status=next_status,
        cancel_at_period_end=False,
        current_period_end=None,
        last_event_at=event_ts,
    )


def _checkout_belongs_to_team(checkout: Any, team_id: int, stored_customer_id: str | None) -> bool:
    if parse_team_id(getattr(checkout, "external_customer_id", None)) == team_id:
        return True
    meta = getattr(checkout, "metadata", None) or {}
    if isinstance(meta, dict) and str(meta.get("team_id", "")).strip() == str(team_id):
        return True
    checkout_cid = getattr(checkout, "customer_id", None)
    return bool(stored_customer_id and checkout_cid and checkout_cid == stored_customer_id)


def sync_team_billing(
    admin_conn: Connection,
    *,
    team_id: int,
    checkout_id: str | None = None,
    client=None,
) -> dict[str, Any] | None:
    """Pulls authoritative CustomerState from Polar and reconciles team_billing."""
    if not billing_enabled():
        raise BillingError(404, "Billing is not enabled.")

    existing = _billing_row(admin_conn, team_id)
    stored_customer_id = existing["polar_customer_id"] if existing else None
    customer_id = stored_customer_id

    from polar import PolarError

    try:
        with _polar_client(client) as polar:
            if checkout_id:
                try:
                    checkout = polar.checkouts.get(checkout_id)
                except Exception as exc:
                    if _is_not_found(exc):
                        checkout = None
                    else:
                        raise
                if checkout is not None:
                    if not _checkout_belongs_to_team(checkout, team_id, stored_customer_id):
                        raise BillingError(403, "This checkout does not belong to your workspace.")
                    if getattr(checkout, "customer_id", None):
                        customer_id = checkout.customer_id
            try:
                if customer_id:
                    state = polar.customers.get_state(customer_id)
                else:
                    state = polar.customers.get_state_external(external_customer_id(team_id))
            except Exception as exc:
                if _is_not_found(exc):
                    return existing
                raise
    except BillingError:
        raise
    except PolarError as exc:
        telemetry.record_exception("billing.sync_error", exc, team_id=team_id)
        raise BillingUnavailableError("Could not refresh billing status right now. Please try again.") from exc
    except Exception as exc:
        telemetry.record_exception("billing.sync_error", exc, team_id=team_id)
        raise BillingUnavailableError("Could not refresh billing status right now. Please try again.") from exc

    with admin_conn.transaction():
        if admin_conn.execute("select 1 from teams where id = %s for update", [team_id]).fetchone() is None:
            return None
        row = _reconcile_customer_state(admin_conn, team_id=team_id, state=state, event_ts=None)
    telemetry.record("billing.synced", team_id=team_id, plan=row["plan"], status=row["status"],
                     source="checkout" if checkout_id else "manual")
    return row


def revoke_team_subscription(admin_conn: Connection, team_id: int, *, client=None) -> bool:
    """Immediately revokes any live Polar subscription for a team before deleting the team."""
    existing = _billing_row(admin_conn, team_id)
    if not existing or not existing["polar_subscription_id"] or existing["status"] not in LIVE_STATUSES:
        return False
    if not billing_enabled() and not polar_access_token() and client is None:
        return False

    sub_id = existing["polar_subscription_id"]
    from polar import PolarError

    try:
        with _polar_client(client) as polar:
            polar.subscriptions.revoke(sub_id)
    except Exception as exc:
        if not _is_not_found(exc):
            if isinstance(exc, PolarError) or not isinstance(exc, BillingError):
                telemetry.record_exception("billing.revoke_error", exc, team_id=team_id, polar_subscription_id=sub_id)
                raise BillingUnavailableError(
                    "Could not cancel your subscription right now. Please try again or cancel from your billing portal before closing your account."
                ) from exc
            raise

    admin_conn.execute(
        "update team_billing set plan = 'free', status = 'revoked', cancel_at_period_end = false, updated_at = now() where team_id = %s",
        [team_id],
    )
    telemetry.record("billing.subscription_revoked_on_delete", team_id=team_id, polar_subscription_id=sub_id)
    return True


# Webhook processing.

def _parse_event_timestamp(event_timestamp: Any, header_timestamp: str | None) -> datetime:
    parsed = _as_utc(event_timestamp)
    if parsed is not None:
        return parsed
    if header_timestamp:
        try:
            return datetime.fromtimestamp(float(header_timestamp), tz=UTC)
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC)


def _metadata_team_id(metadata: Any) -> int | None:
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("team_id")
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) > 0:
        return int(raw.strip())
    return None


def _resolve_team_id(
    conn: Connection,
    *,
    external_id: str | None,
    metadata: Any,
    polar_customer_id: str | None,
    customer_email: str | None,
) -> tuple[int | None, str | None, bool]:
    """Returns (team_id, linked_by, explicit_team_ref)."""
    if (tid := parse_team_id(external_id)) is not None:
        return tid, "external_id", True
    if (tid := _metadata_team_id(metadata)) is not None:
        return tid, "metadata", True
    if polar_customer_id:
        row = conn.execute("select team_id from team_billing where polar_customer_id = %s", [polar_customer_id]).fetchone()
        if row is not None:
            return row["team_id"], "polar_customer_id", False
    if customer_email and customer_email.strip():
        row = conn.execute("select team_id from users where email = %s", [customer_email.strip().lower()]).fetchone()
        if row is not None:
            return row["team_id"], "email", False
    return None, None, False


def _record_event_result(
    conn: Connection,
    *,
    webhook_id: str,
    team_id: int | None,
    polar_customer_id: str | None,
    polar_subscription_id: str | None,
    summary: dict[str, Any],
) -> None:
    conn.execute(
        """update billing_webhook_events
           set team_id = %s, polar_customer_id = %s, polar_subscription_id = %s, summary = %s
           where webhook_id = %s""",
        [team_id, polar_customer_id, polar_subscription_id, Jsonb(summary), webhook_id],
    )


def handle_webhook(admin_conn: Connection, raw_body: bytes, headers: dict[str, str]) -> dict[str, Any]:
    """Verifies a Polar Standard Webhook payload and reconciles team_billing idempotently."""
    secret = polar_webhook_secret()
    if not secret:
        raise BillingUnavailableError("Billing webhooks are not configured.")

    from polar.v2026_10.webhooks import (
        PolarWebhookError,
        PolarWebhookUnknownTypeError,
        PolarWebhookVerificationError,
        validate_event,
    )

    normalized = {k.lower(): v for k, v in headers.items()}
    try:
        event = validate_event(raw_body, normalized, secret)
    except PolarWebhookVerificationError as exc:
        telemetry.record("billing.webhook_rejected", level="warning", reason="invalid_signature")
        raise WebhookSignatureError("Invalid webhook signature.") from exc
    except PolarWebhookUnknownTypeError as exc:
        telemetry.record("billing.webhook_ignored", reason="unknown_type", event_type=exc.event_type)
        return {"status": "ignored", "reason": "unknown_type"}
    except PolarWebhookError as exc:
        telemetry.record("billing.webhook_rejected", level="warning", reason="invalid_payload")
        raise BillingError(400, "Invalid webhook payload.") from exc

    webhook_id = normalized.get("webhook-id") or ""
    event_type = event.type
    event_ts = _parse_event_timestamp(getattr(event, "timestamp", None), normalized.get("webhook-timestamp"))

    with admin_conn.transaction():
        inserted = admin_conn.execute(
            """insert into billing_webhook_events (webhook_id, event_type, event_timestamp, summary)
               values (%s, %s, %s, '{}'::jsonb)
               on conflict (webhook_id) do nothing
               returning webhook_id""",
            [webhook_id, event_type, event_ts],
        ).fetchone()
        if inserted is None:
            return {"status": "duplicate", "webhook_id": webhook_id}

        if event_type != "customer.state_changed" and event_type not in SUBSCRIPTION_EVENTS:
            _record_event_result(admin_conn, webhook_id=webhook_id, team_id=None, polar_customer_id=None,
                                 polar_subscription_id=None, summary={"ignored": True})
            return {"status": "ignored", "event_type": event_type}

        data = event.data
        if event_type == "customer.state_changed":
            polar_customer_id = getattr(data, "id", None)
            polar_subscription_id = None
            ext_id = getattr(data, "external_id", None)
            metadata = getattr(data, "metadata", None)
            email = getattr(data, "email", None)
        else:
            customer = getattr(data, "customer", None)
            polar_customer_id = getattr(data, "customer_id", None) or getattr(customer, "id", None)
            polar_subscription_id = getattr(data, "id", None)
            ext_id = getattr(customer, "external_id", None)
            metadata = getattr(data, "metadata", None)
            email = getattr(customer, "email", None)

        team_id, linked_by, explicit_ref = _resolve_team_id(
            admin_conn,
            external_id=ext_id,
            metadata=metadata,
            polar_customer_id=polar_customer_id,
            customer_email=email,
        )
        team_exists = (
            team_id is not None
            and admin_conn.execute("select 1 from teams where id = %s for update", [team_id]).fetchone() is not None
        )
        if not team_exists:
            _record_event_result(
                admin_conn,
                webhook_id=webhook_id,
                team_id=None,
                polar_customer_id=polar_customer_id,
                polar_subscription_id=polar_subscription_id,
                summary={"unmatched": True, "missing_team": explicit_ref},
            )
            if explicit_ref:
                telemetry.record("billing.webhook_ignored_missing_team", level="warning",
                                 event_type=event_type, webhook_id=webhook_id, target_team_id=team_id)
            else:
                telemetry.record("billing.webhook_unmatched_customer", level="warning",
                                 event_type=event_type, webhook_id=webhook_id,
                                 polar_customer_id=polar_customer_id, polar_subscription_id=polar_subscription_id)
            return {"status": "unmatched", "event_type": event_type}

        existing = _billing_row(admin_conn, team_id)
        if (linked_by == "email" and existing and existing["polar_customer_id"]
                and polar_customer_id and existing["polar_customer_id"] != polar_customer_id):
            _record_event_result(
                admin_conn,
                webhook_id=webhook_id,
                team_id=team_id,
                polar_customer_id=polar_customer_id,
                polar_subscription_id=polar_subscription_id,
                summary={"ignored": True, "reason": "customer_mismatch"},
            )
            telemetry.record("billing.webhook_customer_mismatch", level="warning",
                             team_id=team_id, event_type=event_type, webhook_id=webhook_id)
            return {"status": "ignored", "reason": "customer_mismatch", "team_id": team_id}
        if existing and existing["last_event_at"] and event_ts < existing["last_event_at"]:
            _record_event_result(
                admin_conn,
                webhook_id=webhook_id,
                team_id=team_id,
                polar_customer_id=polar_customer_id,
                polar_subscription_id=polar_subscription_id,
                summary={"stale": True},
            )
            telemetry.record("billing.webhook_stale", team_id=team_id, event_type=event_type, webhook_id=webhook_id)
            return {"status": "stale", "team_id": team_id}

        if event_type == "customer.state_changed":
            row = _reconcile_customer_state(admin_conn, team_id=team_id, state=data, event_ts=event_ts)
            polar_subscription_id = row["polar_subscription_id"]
            summary = {
                "plan": row["plan"],
                "interval": row["interval"],
                "status": row["status"],
                "product_id": row["polar_product_id"],
                "cancel_at_period_end": row["cancel_at_period_end"],
                "current_period_end": _iso(row["current_period_end"]),
                "linked_by": linked_by,
            }
        else:
            product_id = getattr(data, "product_id", None)
            mapped = plan_for_product(product_id)
            if mapped is None:
                _record_event_result(
                    admin_conn,
                    webhook_id=webhook_id,
                    team_id=team_id,
                    polar_customer_id=polar_customer_id,
                    polar_subscription_id=polar_subscription_id,
                    summary={"unknown_product": True, "product_id": product_id},
                )
                telemetry.record("billing.webhook_unknown_product", level="warning",
                                 team_id=team_id, event_type=event_type, product_id=product_id)
                return {"status": "ignored", "reason": "unknown_product"}

            mapped_plan, mapped_interval = mapped
            raw_status = getattr(data, "status", None) or "none"
            status = "revoked" if event_type == "subscription.revoked" else raw_status
            if status not in VALID_STATUSES:
                status = "none"

            # Never let an older revoked/canceled subscription clobber a newer active subscription on the same team.
            if (existing and existing["polar_subscription_id"] and polar_subscription_id
                    and existing["polar_subscription_id"] != polar_subscription_id
                    and existing["status"] in LIVE_STATUSES and status not in LIVE_STATUSES):
                _record_event_result(
                    admin_conn,
                    webhook_id=webhook_id,
                    team_id=team_id,
                    polar_customer_id=polar_customer_id,
                    polar_subscription_id=polar_subscription_id,
                    summary={"ignored_old_subscription": True, "status": status},
                )
                return {"status": "ignored", "reason": "older_subscription"}

            # Same-second race (e.g. subscription.created arriving after subscription.active at equal timestamp).
            if (existing and existing["polar_subscription_id"] == polar_subscription_id
                    and existing["last_event_at"] == event_ts
                    and _SUB_STATUS_RANK.get(status, 0) < _SUB_STATUS_RANK.get(existing["status"], 0)):
                _record_event_result(
                    admin_conn,
                    webhook_id=webhook_id,
                    team_id=team_id,
                    polar_customer_id=polar_customer_id,
                    polar_subscription_id=polar_subscription_id,
                    summary={"stale_same_second": True, "status": status},
                )
                return {"status": "stale", "team_id": team_id}

            live = status in LIVE_STATUSES
            row = _upsert_billing(
                admin_conn,
                team_id=team_id,
                polar_customer_id=polar_customer_id,
                polar_subscription_id=polar_subscription_id,
                polar_product_id=product_id,
                plan=mapped_plan if live else "free",
                interval=mapped_interval if live else None,
                status=status,
                cancel_at_period_end=bool(getattr(data, "cancel_at_period_end", False)) if live else False,
                current_period_end=_as_utc(getattr(data, "current_period_end", None)) if live else None,
                last_event_at=event_ts,
                started_at=_as_utc(getattr(data, "started_at", None)) if live else None,
            )
            summary = {
                "plan": row["plan"],
                "interval": row["interval"],
                "status": row["status"],
                "product_id": product_id,
                "cancel_at_period_end": row["cancel_at_period_end"],
                "current_period_end": _iso(row["current_period_end"]),
                "linked_by": linked_by,
            }

        _record_event_result(
            admin_conn,
            webhook_id=webhook_id,
            team_id=team_id,
            polar_customer_id=polar_customer_id,
            polar_subscription_id=polar_subscription_id,
            summary=summary,
        )

    telemetry.record("billing.webhook_received", team_id=team_id, event_type=event_type, webhook_id=webhook_id,
                     plan=row["plan"], status=row["status"], linked_by=linked_by)
    return {"status": "ok", "team_id": team_id, "plan": row["plan"], "subscription_status": row["status"]}
