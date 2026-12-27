#!/usr/bin/env python3
"""Local-network photo-to-parcel Flask prototype.

Run from the pyLatLong2ParcelMap project folder:
    python parcel_web.py
Then visit http://<debian-lan-ip>:5000 from a phone on the same Wi-Fi.

Requires Flask, ExifTool, and the existing pyPhoto2Parcel.py / mapper.
Do not expose this development server to the public internet.
"""
import uuid
import contextlib
import io
import json
import os
import secrets
import threading
import time
import stripe
from pathlib import Path
from tempfile import TemporaryDirectory
from sqlalchemy.exc import IntegrityError
from flask import Flask, abort, render_template, render_template_string, request, send_file, url_for, Response, redirect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from pyPhoto2Parcel import extract_coordinates, run_mapper

from flask_login import (
    LoginManager,
    login_user,
    logout_user,
    current_user,
)
from models import db, User
#----------------------------------------------------------------------
GOOGLE_TAG = """
<!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id=AW-18550147252"></script>
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){dataLayer.push(arguments);}
  gtag('js', new Date());

  gtag('config', 'AW-18550147252');
</script>
"""
#----------------------------------------------------------------------
BASE = Path(__file__).resolve().parent
MAX_BYTES = 25 * 1024 * 1024
app = Flask(__name__)

# Temporary free access for registered users; subscriptions are enforced by default.
app.config["FREE_ACCESS"] = os.environ.get("FREE_ACCESS", "false").strip().lower() == "true"

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
)
#----------------------------------------------------------------------
@app.after_request
def add_google_tag(response):
    if request.endpoint in {"forgot_password", "reset_password"}:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if response.mimetype == "text/html":
        html = response.get_data(as_text=True)
        if "</head>" in html and "googletagmanager.com/gtag/js?id=AW-18550147252" not in html:
            html = html.replace("</head>", GOOGLE_TAG + "</head>", 1)
            response.set_data(html)
    return response
#----------------------------------------------------------------------
import os

os.environ["PATH"] = (
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
    + os.pathsep
    + os.environ.get("PATH", "")
)

app.config["MAX_CONTENT_LENGTH"] = MAX_BYTES

# Use a persistent secret for login sessions.
app.config["SECRET_KEY"] = os.environ.get(
    "FLASK_SECRET_KEY",
    secrets.token_hex(32)
)

# SQLite locally; PostgreSQL on Render.
database_url = os.environ.get(
    "DATABASE_URL",
    "sqlite:///parcel_users.db"
)

# Render may provide a postgres:// URL.
if database_url.startswith("postgres://"):
    database_url = database_url.replace(
        "postgres://",
        "postgresql://",
        1
    )

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)

# Customer authentication
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except (ValueError, TypeError):
        return None

# The existing mapper uses fixed cache/output paths and creates a desktop image
# viewer. Run one map request at a time to avoid concurrent writes.
map_lock = threading.Lock()
results = {}  # token -> {path, details, timestamp}; local demo, memory only
RESULT_TTL = 60 * 60

# Require authentication before serving any page or processing uploads.
@app.before_request
def require_authentication():
    # These pages must be accessible without an existing account.
    public_endpoints = {
        "home", "robots_txt", "sitemap_xml",
        "register", "login", "logout",
        "subscribe", "stripe_webhook", "checkout_success", "static",
        "billing",
        "forgot_password", "reset_password",
    }

    if request.endpoint in public_endpoints:
        return None
    # Allow authenticated customers during free access, or with a valid subscription.
    protected_customer_endpoints = {
    "index",
    "confirm_parcel",
    "get_map",
    "get_geojson",
    }

    if request.endpoint in protected_customer_endpoints:
        if current_user.is_authenticated:
            if app.config["FREE_ACCESS"]:
                return None

            from datetime import datetime, timezone

            if current_user.subscription_status == "active":
                return None

            if current_user.subscription_status == "trialing":
                trial_end = current_user.trial_ends_at

                if trial_end is not None:
                    # SQLite may return a datetime without timezone information.
                    if trial_end.tzinfo is None:
                        trial_end = trial_end.replace(tzinfo=timezone.utc)

                    if datetime.now(timezone.utc) < trial_end:
                        return None
    # Require customer login instead of legacy HTTP Basic Authentication.
    if not current_user.is_authenticated:
        return redirect(url_for("login"))

    # Logged-in customers without an active subscription
    # must subscribe before accessing protected features.
    return redirect(url_for("subscribe"))
#----------------------------------------------------------------------
def stripe_customer_subscriptions(stripe_client, customer_id):
    """Read all subscriptions, including historical canceled subscriptions."""
    response = stripe_client.v1.subscriptions.list(
        params={"customer": customer_id, "status": "all", "limit": 100}
    )
    return list(response.auto_paging_iter())


def has_open_stripe_subscription(stripe_client, customer_id):
    """A scheduled cancellation is still an open subscription."""
    return any(
        sub.status != "canceled"
        for sub in stripe_customer_subscriptions(stripe_client, customer_id)
    )


def checkout_session_subscription_id(session):
    subscription = getattr(session, "subscription", None)
    return getattr(subscription, "id", subscription)


def verify_replacement_checkout(stripe_client, user, subscription):
    """Only the current saved Checkout session may replace a canceled ID.

    If a webhook arrives before Checkout has been saved, return False so
    Stripe retries instead of acknowledging an unrecorded subscription.
    """
    if (
        user.subscription_status != "canceled"
        or not user.trial_used
        or not user.stripe_checkout_session_id
        or not user.stripe_checkout_attempt_id
    ):
        return False

    session = stripe_client.v1.checkout.sessions.retrieve(
        user.stripe_checkout_session_id
    )
    return (
        str(session.client_reference_id) == str(user.id)
        and session.customer == user.stripe_customer_id
        and session.status == "complete"
        and checkout_session_subscription_id(session) == subscription.id
        and subscription.status in ("active", "trialing")
    )


def sync_stripe_subscription(subscription):
    """Apply Stripe's current subscription state, never stale event snapshots."""
    from datetime import datetime, timezone

    metadata = getattr(subscription, "metadata", None) or {}
    try:
        user_id = int(metadata.get("user_id"))
    except (ValueError, TypeError):
        app.logger.error("Stripe subscription missing valid user metadata")
        return False

    user = db.session.get(User, user_id)
    if user is None:
        return False

    customer_id = getattr(subscription.customer, "id", subscription.customer)
    if user.stripe_customer_id not in (None, customer_id):
        app.logger.error("Stripe customer mismatch for user %s", user_id)
        return False

    client = stripe.StripeClient(os.environ["STRIPE_SECRET_KEY"])

    # Retrieve the latest state. An older 'created' or 'updated' event must
    # not reactivate a subscription that Stripe has since canceled.
    try:
        current = client.v1.subscriptions.retrieve(subscription.id)
    except stripe.StripeError:
        if subscription.status != "canceled":
            raise  # Retry temporary Stripe failures.
        # A signed deletion payload is usable when a deleted subscription
        # can no longer be retrieved.
        current = subscription

    current_customer = getattr(current.customer, "id", current.customer)
    if current_customer != customer_id:
        return False

    previous_id = user.stripe_subscription_id
    if previous_id not in (None, current.id):
        if user.subscription_status != "canceled":
            # A different subscription cannot displace an active record.
            app.logger.info("Ignoring historical subscription %s", current.id)
            return True

        if not verify_replacement_checkout(client, user, current):
            # An event may precede Checkout completion or saving its ID.
            # Retry only when it could belong to the pending Checkout.
            if user.stripe_checkout_attempt_id:
                if not user.stripe_checkout_session_id:
                    return False
                pending = client.v1.checkout.sessions.retrieve(
                    user.stripe_checkout_session_id
                )
                if checkout_session_subscription_id(pending) == current.id:
                    return False
            # Otherwise this is an unrelated or historical subscription.
            app.logger.info("Ignoring non-current subscription %s", current.id)
            return True

    # While a replacement Checkout is underway, the old subscription remains
    # canceled even if a stale webhook for it arrives.
    if (
        previous_id == current.id
        and user.subscription_status == "canceled"
        and user.stripe_checkout_attempt_id
        and current.status == "canceled"
    ):
        return True

    user.stripe_customer_id = customer_id
    user.stripe_subscription_id = current.id
    user.subscription_status = current.status
    if current.status == "trialing" or current.trial_end:
        user.trial_used = True
    user.trial_ends_at = (
        datetime.fromtimestamp(current.trial_end, timezone.utc)
        if current.trial_end else None
    )
    db.session.commit()
    app.logger.info("Synchronized subscription %s: %s", current.id, current.status)
    return True


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    if not secret:
        return Response("Webhook not configured.", status=503)

    try:
        event = stripe.Webhook.construct_event(
            request.get_data(), request.headers.get("Stripe-Signature", ""), secret
        )
    except (ValueError, stripe.SignatureVerificationError):
        return Response("Invalid webhook signature.", status=400)

    if event["type"] in (
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    ):
        try:
            synchronized = sync_stripe_subscription(event["data"]["object"])
        except Exception:
            app.logger.exception("Stripe subscription synchronization failed")
            return Response("Subscription synchronization unavailable.", status=503)
        if not synchronized:
            return Response("Subscription not synchronized.", status=503)
    return Response("Webhook received.", status=200)


# ----------------------------------------------------------------------
def checkout_attempt_age_seconds(started_at):
    from datetime import datetime, timezone
    if started_at is None:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - started_at).total_seconds())


def checkout_attempt_needs_recovery(started_at):
    age = checkout_attempt_age_seconds(started_at)
    return age is None or age >= 120


def find_customer_checkout_sessions(stripe_client, user):
    if not user.stripe_customer_id:
        return []
    response = stripe_client.v1.checkout.sessions.list(
        params={"customer": user.stripe_customer_id, "limit": 100}
    )
    return [
        session for session in response.auto_paging_iter()
        if str(session.client_reference_id) == str(user.id)
    ]


def get_or_create_stripe_customer(stripe_client, user):
    if user.stripe_customer_id:
        return user.stripe_customer_id
    customer = stripe_client.v1.customers.create(
        {"email": user.email, "metadata": {"user_id": str(user.id)}},
        options={"idempotency_key": f"parcel-customer-{user.id}"},
    )
    from sqlalchemy import update
    result = db.session.execute(
        update(User)
        .where(User.id == user.id, User.stripe_customer_id.is_(None))
        .values(stripe_customer_id=customer.id)
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    db.session.refresh(user)
    if user.stripe_customer_id != customer.id:
        raise RuntimeError("Conflicting Stripe customer")
    return customer.id


def prepare_canceled_checkout(stripe_client, user):
    """Clear only the old completed session, never a pending new Checkout."""
    from sqlalchemy import update
    if (
        user.subscription_status != "canceled"
        or not user.trial_used
        or not user.stripe_subscription_id
        or not user.stripe_customer_id
    ):
        return False

    # Never permit a replacement while any subscription is still open.
    subscriptions = stripe_customer_subscriptions(
        stripe_client, user.stripe_customer_id
    )
    if any(sub.status != "canceled" for sub in subscriptions):
        return False
    if not any(
        sub.id == user.stripe_subscription_id and sub.status == "canceled"
        for sub in subscriptions
    ):
        return False

    old_session_id = user.stripe_checkout_session_id
    old_attempt_id = user.stripe_checkout_attempt_id
    if old_session_id:
        session = stripe_client.v1.checkout.sessions.retrieve(old_session_id)
        if (
            str(session.client_reference_id) != str(user.id)
            or session.customer != user.stripe_customer_id
        ):
            return False
        # A new Checkout is pending or completed: do not erase its lock.
        if checkout_session_subscription_id(session) != user.stripe_subscription_id:
            return True
        if session.status != "complete":
            return False
    elif old_attempt_id:
        # An attempt without a saved session may still be in progress.
        return True
    else:
        return True

    # Compare-and-swap prevents a concurrent POST from erasing a new attempt.
    result = db.session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.subscription_status == "canceled",
            User.stripe_subscription_id == user.stripe_subscription_id,
            User.stripe_checkout_session_id == old_session_id,
            User.stripe_checkout_attempt_id == old_attempt_id,
        )
        .values(
            stripe_checkout_session_id=None,
            stripe_checkout_attempt_id=None,
            stripe_checkout_attempt_started_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    db.session.refresh(user)
    return result.rowcount == 1


def claim_checkout_attempt(user_id, attempt_id):
    """Only one concurrent POST can claim a new Checkout attempt."""
    from sqlalchemy import update, or_, and_
    from datetime import datetime, timezone
    result = db.session.execute(
        update(User)
        .where(
            User.id == user_id,
            User.stripe_checkout_attempt_id.is_(None),
            User.stripe_checkout_session_id.is_(None),
            or_(
                and_(
                    User.stripe_subscription_id.is_(None),
                    User.subscription_status.notin_(("active", "trialing")),
                ),
                and_(
                    User.subscription_status == "canceled",
                    User.trial_used.is_(True),
                    User.stripe_subscription_id.is_not(None),
                ),
            ),
        )
        .values(
            stripe_checkout_attempt_id=attempt_id,
            stripe_checkout_attempt_started_at=datetime.now(timezone.utc),
        )
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    return result.rowcount == 1


def release_checkout_attempt(user_id, attempt_id):
    """Release only an attempt that has no recorded Checkout session."""
    from sqlalchemy import update
    result = db.session.execute(
        update(User)
        .where(
            User.id == user_id,
            User.stripe_checkout_attempt_id == attempt_id,
            User.stripe_checkout_session_id.is_(None),
        )
        .values(
            stripe_checkout_attempt_id=None,
            stripe_checkout_attempt_started_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    return result.rowcount == 1


def reset_expired_checkout(stripe_client, user, session):
    """Clear an expired attempt only after verifying no subscription exists."""
    from sqlalchemy import update
    if session.status != "expired" or checkout_session_subscription_id(session):
        return False
    if user.stripe_customer_id and has_open_stripe_subscription(
        stripe_client, user.stripe_customer_id
    ):
        return False
    # Another open Checkout could already exist for this customer.
    for candidate in find_customer_checkout_sessions(stripe_client, user):
        if candidate.id != session.id and candidate.status == "open":
            return False
        if candidate.id != session.id and checkout_session_subscription_id(candidate):
            # Historical canceled subscriptions are okay; live ones were
            # already rejected by the subscription check above.
            continue
    result = db.session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.stripe_checkout_session_id == session.id,
            User.stripe_checkout_attempt_id == user.stripe_checkout_attempt_id,
            User.subscription_status.notin_(("active", "trialing")),
        )
        .values(
            stripe_checkout_session_id=None,
            stripe_checkout_attempt_id=None,
            stripe_checkout_attempt_started_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    db.session.refresh(user)
    return result.rowcount == 1


def recover_missing_checkout(stripe_client, user):
    """Find a session when Stripe creation succeeded but saving it failed."""
    if not user.stripe_customer_id:
        return None
    sessions = find_customer_checkout_sessions(stripe_client, user)
    # A matching open session is reusable; never create a second one.
    open_sessions = [s for s in sessions if s.status == "open"]
    if len(open_sessions) == 1:
        return open_sessions[0]
    return None


@app.route("/subscribe", methods=["GET", "POST"])
def subscribe():
    if not current_user.is_authenticated:
        return redirect(url_for("login"))

    # Handle both GET and POST before any new Stripe checkout is created.
    if app.config["FREE_ACCESS"]:
        return redirect(url_for("index"), code=303 if request.method == "POST" else 302)

    if request.method == "GET":
        if current_user.subscription_status in ("trialing", "active"):
            return redirect(url_for("index"))
        if current_user.trial_used:
            heading = "Restart Your Subscription"
            description = "$19.99 per month, starting today. Cancel anytime."
            button_text = "Subscribe for $19.99/Month"
        else:
            heading = "7-Day Free Trial"
            description = "Then $19.99 per month. Cancel anytime."
            button_text = "Start My Free Trial"
        return f"""<!doctype html><html lang="en"><head>
        <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Subscribe - Texas Parcel Mapper</title></head>
        <body style="font-family:Arial;max-width:450px;margin:60px auto;padding:20px;">
        <h1>Texas Parcel Mapper</h1><h2>{heading}</h2>
        <p>{description}</p><p>A payment card is required to subscribe.</p>
        <form method="post" action="/subscribe">
        <button type="submit">{button_text}</button></form></body></html>"""

    if current_user.subscription_status in ("active", "trialing"):
        return Response("You already have a subscription.", status=409)

    secret_key = os.environ.get("STRIPE_SECRET_KEY")
    price_id = os.environ.get("STRIPE_PRICE_ID")
    if not secret_key or not price_id:
        return Response("Stripe is not configured.", status=503)
    client = stripe.StripeClient(secret_key)

    try:
        if current_user.stripe_subscription_id:
            if not prepare_canceled_checkout(client, current_user):
                return Response("Previous subscription requires verification.", status=409)
        elif current_user.stripe_customer_id:
            if has_open_stripe_subscription(client, current_user.stripe_customer_id):
                return Response("Existing Stripe subscription requires verification.", status=409)

        # Existing saved Checkout: reuse it, never start another one.
        if current_user.stripe_checkout_session_id:
            session = client.v1.checkout.sessions.retrieve(
                current_user.stripe_checkout_session_id
            )
            if str(session.client_reference_id) != str(current_user.id):
                return Response("Checkout ownership mismatch.", status=409)
            if session.status == "open" and not checkout_session_subscription_id(session):
                return redirect(session.url, code=303)
            if session.status == "expired":
                if not reset_expired_checkout(client, current_user, session):
                    return Response("Checkout recovery needs verification.", status=409)
            else:
                return Response(
                    "Checkout completed or requires subscription synchronization. "
                    "Please refresh shortly.", status=409
                )

        # An attempt without a saved session may have timed out.
        if current_user.stripe_checkout_attempt_id:
            if not checkout_attempt_needs_recovery(
                current_user.stripe_checkout_attempt_started_at
            ):
                return Response("Checkout is starting. Please retry shortly.", status=409)
            recovered = recover_missing_checkout(client, current_user)
            if recovered:
                return redirect(recovered.url, code=303) if recovered.status == "open" else Response(
                    "Checkout requires synchronization.", status=409
                )
            # Fail closed: a timed-out API call could still have created a
            # Checkout session that is not yet visible to this search.
            return Response(
                "Unable to confirm the earlier Checkout attempt. "
                "Please contact support before retrying.", status=409
            )

        attempt_id = str(uuid.uuid4())
        if not claim_checkout_attempt(current_user.id, attempt_id):
            return Response("Checkout is already being started.", status=409)
        db.session.refresh(current_user)

        customer_id = get_or_create_stripe_customer(client, current_user)
        subscription_data = {"metadata": {"user_id": str(current_user.id)}}
        if not current_user.trial_used:
            subscription_data["trial_period_days"] = 7
        session = client.v1.checkout.sessions.create(
            {
                "mode": "subscription",
                "line_items": [{"price": price_id, "quantity": 1}],
                "customer": customer_id,
                "client_reference_id": str(current_user.id),
                "payment_method_collection": "always",
                "subscription_data": subscription_data,
                "success_url": url_for("checkout_success", _external=True) + "?session_id={CHECKOUT_SESSION_ID}",
                "cancel_url": url_for("login", _external=True) + "?checkout=cancelled",
            },
            options={"idempotency_key": f"checkout-{attempt_id}"},
        )
        # Compare-and-swap: never overwrite a newer Checkout session.
        from sqlalchemy import update
        saved = db.session.execute(
            update(User)
            .where(
                User.id == current_user.id,
                User.stripe_checkout_attempt_id == attempt_id,
                User.stripe_checkout_session_id.is_(None),
            )
            .values(stripe_checkout_session_id=session.id)
            .execution_options(synchronize_session=False)
        )
        db.session.commit()
        if saved.rowcount != 1:
            return Response("Checkout session requires reconciliation.", status=503)
        return redirect(session.url, code=303)
    except Exception:
        db.session.rollback()
        app.logger.exception("Unable to start or recover Stripe Checkout")
        return Response("Unable to verify Checkout. Please try later.", status=503)


# ----------------------------------------------------------------------
@app.route("/checkout-success")
def checkout_success():
    """Record a first-time trial only after verifying its Stripe Checkout."""
    if not current_user.is_authenticated:
        return redirect(url_for("login"))

    session_id = request.args.get("session_id", "")
    if not session_id.startswith("cs_") or len(session_id) > 255:
        return redirect(url_for("subscribe"))

    try:
        client = stripe.StripeClient(os.environ["STRIPE_SECRET_KEY"])
        checkout = client.v1.checkout.sessions.retrieve(session_id)
        if (
            checkout.status != "complete"
            or str(checkout.client_reference_id) != str(current_user.id)
            or checkout.customer != current_user.stripe_customer_id
            or checkout.id != current_user.stripe_checkout_session_id
        ):
            return redirect(url_for("subscribe"))
        subscription_id = checkout_session_subscription_id(checkout)
        if not subscription_id:
            return redirect(url_for("subscribe"))
        subscription = client.v1.subscriptions.retrieve(subscription_id)
        if getattr(subscription.customer, "id", subscription.customer) != current_user.stripe_customer_id:
            return redirect(url_for("subscribe"))
    except (stripe.StripeError, KeyError):
        app.logger.exception("Unable to verify completed Checkout for Google Ads")
        return redirect(url_for("subscribe"))

    # Resubscriptions are immediately paid, so they do not count as new trials.
    is_new_trial = (
        subscription.status == "trialing"
        and bool(subscription.trial_end)
        and current_user.stripe_subscription_id in (None, subscription_id)
    )
    if not is_new_trial:
        return redirect(url_for("index"))

    # Deduplicate refreshes/back-button navigation in this browser.
    # The Stripe session ID is not user input: it was verified above.
    storage_key = json.dumps("google_ads_trial_" + session_id)
    return f"""<!doctype html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Trial Started - Texas Parcel Mapper</title></head>
    <body style="font-family:Arial;max-width:500px;margin:60px auto;padding:20px;">
    <h1>Your free trial has started!</h1>
    <p>Your Texas Parcel Mapper subscription is ready.</p>
    <p><a href="{url_for('index')}">Open Texas Parcel Mapper</a></p>
    <script>
    (function() {{
      var key = {storage_key};
      if (sessionStorage.getItem(key)) return;
      if (typeof gtag !== 'function') return;
      sessionStorage.setItem(key, 'sent');
      gtag('event', 'conversion', {{
        'send_to': 'AW-18550147252/f6fjc064k7AdELSRs41F',
        'value': 0,
        'currency': 'USD',
        'transaction_id': {json.dumps(session_id)}
      }});
    }})();
    </script></body></html>"""


# ----------------------------------------------------------------------
@app.route("/billing")
def billing():
    if not current_user.is_authenticated:
        return redirect(url_for("login"))

    if not current_user.stripe_customer_id:
        return redirect(url_for("subscribe"))

    secret_key = os.environ.get("STRIPE_SECRET_KEY")
    if not secret_key:
        return Response("Billing is unavailable.", status=503)

    try:
        client = stripe.StripeClient(secret_key)

        session = client.v1.billing_portal.sessions.create({
            "customer": current_user.stripe_customer_id,
            "return_url": url_for("subscribe", _external=True),
        })

    except stripe.StripeError:
        app.logger.exception("Unable to open billing portal")
        return Response(
            "Unable to open billing portal. Please try again.",
            status=502,
        )

    return redirect(session.url, code=303)
#----------------------------------------------------------------------

@app.route("/logout", methods=["POST"])
def logout():
    if not current_user.is_authenticated:
        return Response("Not logged in.", status=401)

    logout_user()
    return Response("Logged out successfully.", status=200)
#----------------------------------------------------------------------
# Shared controls for registration, login, and password reset. Passwords are
# masked initially; JavaScript enhances the form but the server validates it.
PASSWORD_FORM_STYLE = """
<style>
    :root {
        color:#192a3b;background:#f2f5f8;
        font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
        color-scheme:light;
    }
    *, *::before, *::after { box-sizing:border-box; }
    body { margin:0; }
    .auth-card {
        width:min(100% - 32px, 460px);
        margin:40px auto;
        padding:28px;
        background:#fff;
        border:1px solid #dce4ec;
        border-radius:16px;
        box-shadow:0 3px 20px #192a3b0b;
    }
    .auth-brand {
        display:inline-block;margin:0 0 16px;
        color:#135e9a;font-size:15px;font-weight:750;text-decoration:none;
    }
    .auth-card h1 {
        margin:0 0 8px;font-size:clamp(1.45rem, 5.6vw, 1.8rem);
        line-height:1.2;letter-spacing:-.025em;
    }
    .auth-intro {
        color:#596a77;margin:0 0 24px;font-size:15px;line-height:1.5;
    }
    .auth-card h1 + form { margin-top:24px; }
    .auth-card a { color:#135e9a; }
    .auth-card a:hover { text-decoration:underline; }
    .auth-card label {
        display:block;margin:17px 0 7px;color:#192a3b;
        font-size:14px;font-weight:650;line-height:1.3;
    }
    .auth-card label:first-child { margin-top:0; }
    .auth-card input {
        display:block;width:100%;min-width:0;min-height:48px;
        padding:12px 13px;border:1px solid #b8c5d0;border-radius:9px;
        color:#192a3b;background:#fff;font:inherit;font-size:16px;
    }
    .password-control {
        display:flex;align-items:stretch;min-width:0;min-height:48px;
        border:1px solid #b8c5d0;border-radius:9px;background:#fff;
    }
    .password-control input {
        flex:1;min-width:0;width:100%;min-height:46px;border:0;
        border-radius:8px;padding:11px 13px;
    }
    .password-toggle {
        flex:none;min-width:66px;min-height:46px;padding:8px 11px;
        border:0;border-left:1px solid #e0e6ed;border-radius:0 8px 8px 0;
        background:#f5f8fb;color:#135e9a;font:inherit;font-size:14px;
        font-weight:650;cursor:pointer;
    }
    .password-toggle:hover { background:#e8f1f9; }
    .password-toggle[hidden] { display:none; }
    .auth-card input:focus-visible,
    .auth-card a:focus-visible,
    .auth-card button:focus-visible {
        outline:2px solid #135e9a;outline-offset:3px;
    }
    .password-control:focus-within {
        border-color:#135e9a;box-shadow:0 0 0 3px #135e9a22;
    }
    .password-control input:focus-visible { outline:none; }
    .password-hint {
        color:#596a77;font-size:13px;line-height:1.45;margin:7px 0 0;
    }
    .password-match {
        font-size:13px;line-height:1.45;min-height:0;margin:6px 0 0;
    }
    .password-match:empty { margin:0; }
    .password-match[data-match="yes"] { color:#176b35; }
    .password-match[data-match="no"] { color:#a12020; }
    .password-error, .auth-notice {
        background:#fff3e0;color:#8a4500;padding:12px;
        border-radius:9px;margin:0 0 18px;font-size:14px;line-height:1.5;
    }
    .auth-notice { background:#e8f5e9;color:#176b35; }
    .auth-primary, .auth-secondary {
        display:block;width:100%;min-height:48px;padding:13px 16px;
        border:1px solid #135e9a;border-radius:9px;font:inherit;
        font-size:16px;font-weight:700;line-height:1.35;
        text-align:center;text-decoration:none;cursor:pointer;
    }
    .auth-primary {
        margin:24px 0 0;background:#135e9a;color:#fff;
    }
    .auth-primary:hover { background:#0e4f85; }
    .auth-secondary { color:#135e9a;background:#fff; }
    .auth-secondary:hover { background:#f1f6fa; }
    .auth-footer {
        text-align:center;color:#596a77;margin:20px 0 0;
        font-size:14px;line-height:1.5;
    }
    .auth-footer a { font-weight:650; }
    .auth-separator {
        display:flex;align-items:center;gap:12px;margin:26px 0 16px;
        color:#596a77;font-size:12px;text-align:center;
    }
    .auth-separator::before, .auth-separator::after {
        content:"";flex:1;border-top:1px solid #dce4ec;
    }
    .auth-demo {
        margin-top:26px;padding-top:22px;border-top:1px solid #dce4ec;
        text-align:center;
    }
    .auth-demo h2 { font-size:19px;margin:0 0 8px; }
    .auth-demo p { color:#596a77;line-height:1.5;font-size:14px; }
    .auth-demo iframe {
        display:block;width:100%;height:auto;aspect-ratio:21/32;
        border:0;border-radius:9px;
    }
    @media (max-width:480px) {
        .auth-card { width:calc(100% - 24px);margin:20px auto;padding:22px; }
    }
    @media (max-width:360px) {
        .auth-card { padding:18px; }
    }
</style>
"""

PASSWORD_FORM_SCRIPT = """
<script>
    (() => {
        // Buttons stay hidden if JavaScript is disabled; the form still works.
        document.querySelectorAll('.password-toggle').forEach(button => {
            const field = document.getElementById(button.getAttribute('aria-controls'));
            if (!field) return;

            button.addEventListener('click', () => {
                const visible = field.type === 'password';
                field.type = visible ? 'text' : 'password';
                button.textContent = visible ? 'Hide' : 'Show';
                button.setAttribute('aria-label',
                    (visible ? 'Hide ' : 'Show ') + button.dataset.passwordLabel);
            });
            button.hidden = false;
        });

        document.querySelectorAll('form[data-password-confirmation]').forEach(form => {
            const password = form.elements.namedItem('password');
            const confirm = form.elements.namedItem('confirm');
            const feedback = form.querySelector('.password-match');

            const update = () => {
                const filled = confirm.value.length > 0;
                const matches = password.value === confirm.value;
                const mismatch = filled && !matches;
                const message = !filled ? '' :
                    (matches ? 'Passwords match.' : 'Passwords do not match.');
                if (feedback.textContent !== message) feedback.textContent = message;
                feedback.dataset.match = !filled ? '' : (matches ? 'yes' : 'no');
                if (mismatch) confirm.setAttribute('aria-invalid', 'true');
                else confirm.removeAttribute('aria-invalid');
                return matches;
            };

            [password, confirm].forEach(field => {
                field.addEventListener('input', update);
                field.addEventListener('change', update);
            });
            window.addEventListener('pageshow', update);
            form.addEventListener('submit', event => {
                // Also check at submission in case autofill did not fire input.
                if (!update()) {
                    event.preventDefault();
                    confirm.focus();
                }
            });
            update();
        });
    })();
</script>
"""


def render_password_page(template, **context):
    return render_template_string(
        template,
        password_style=PASSWORD_FORM_STYLE,
        password_script=PASSWORD_FORM_SCRIPT,
        **context,
    )


# Password recovery
@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("3 per hour", methods=["POST"])
def forgot_password():
    import smtplib
    import ssl
    from email.message import EmailMessage
    from itsdangerous import URLSafeTimedSerializer

    message = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        # Respond identically whether or not this email belongs to an account.
        message = (
            "If an account exists for that email address, "
            "a password reset link has been sent."
        )
        user = User.query.filter_by(email=email).first()

        if user is not None:
            base_url = os.environ.get("APP_BASE_URL", "").rstrip("/")
            if not base_url.startswith("https://"):
                app.logger.error("Password reset: APP_BASE_URL must be HTTPS")
            else:
                serializer = URLSafeTimedSerializer(app.secret_key)
                token = serializer.dumps(
                    [user.id, user.password_hash], salt="password-reset"
                )
                reset_url = f"{base_url}/reset-password/{token}"

                try:
                    msg = EmailMessage()
                    msg["Subject"] = "Texas Parcel Mapper - Reset Password"
                    msg["From"] = os.environ["SMTP_FROM"]
                    msg["To"] = user.email
                    msg.set_content(
                        "To reset your Texas Parcel Mapper password, "
                        "open this link:\n\n"
                        f"{reset_url}\n\n"
                        "This link expires in 30 minutes. "
                        "If you did not request it, ignore this email."
                    )
                    with smtplib.SMTP(
                        os.environ["SMTP_HOST"],
                        int(os.environ.get("SMTP_PORT", "587")),
                        timeout=15,
                    ) as server:
                        server.starttls(context=ssl.create_default_context())
                        server.login(
                            os.environ["SMTP_USERNAME"],
                            os.environ["SMTP_PASSWORD"],
                        )
                        server.send_message(msg)
                except Exception:
                    app.logger.exception("Password reset email failed")

    return render_password_page("""
    <!doctype html>
    <html lang="en">
    <head>
        <meta charset="utf-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1">
        <title>Reset Password - Texas Parcel Mapper</title>
        {{ password_style|safe }}
    </head>
    <body>
      <main class="auth-card">
        <a class="auth-brand" href="/">Texas Parcel Mapper</a>
        <h1>Forgot Your Password?</h1>
        <p class="auth-intro">Enter your account email to request a reset link.</p>
        {% if message %}
        <div class="auth-notice" role="status">{{ message }}</div>
        {% endif %}
        <form method="post">
            <label for="email">Email address</label>
            <input type="email" id="email" name="email" required autocomplete="email">
            <button type="submit" class="auth-primary">Send Reset Link</button>
        </form>
        <p class="auth-footer"><a href="/login">Back to Login</a></p>
      </main>
    </body>
    </html>
    """, message=message)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    import hmac
    from itsdangerous import (
        URLSafeTimedSerializer,
        BadSignature,
        SignatureExpired
    )
    from flask import redirect

    serializer = URLSafeTimedSerializer(app.secret_key)

    try:
        user_id, original_hash = serializer.loads(
            token,
            salt="password-reset",
            max_age=1800
        )
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return Response(
            "Invalid or expired reset link.",
            status=400
        )

    user = db.session.get(User, user_id)

    if user is None or not hmac.compare_digest(
        user.password_hash, original_hash
    ):
        return Response(
            "This reset link is no longer valid.",
            status=400
        )

    error = ""
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        if not 12 <= len(password) <= 1024:
            error = "Password must be 12 to 1024 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            user.set_password(password)
            db.session.commit()
            return redirect(url_for("login"))

    return render_password_page("""
    <!doctype html>
    <html lang="en">
    <head>
        <meta charset="utf-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1">
        <title>New Password - Texas Parcel Mapper</title>
        {{ password_style|safe }}
    </head>
    <body>
      <main class="auth-card">
        <a class="auth-brand" href="/">Texas Parcel Mapper</a>
        <h1>Choose a New Password</h1>
        {% if error %}
        <div class="password-error" role="alert">{{ error }}</div>
        {% endif %}
        <form method="post" data-password-confirmation>
            <label for="password">New password</label>
            <div class="password-control">
                <input type="password" id="password" name="password" required minlength="12" maxlength="1024"
                       autocomplete="new-password" aria-describedby="password-hint">
                <button type="button" class="password-toggle" hidden
                        aria-controls="password" aria-label="Show new password"
                        data-password-label="new password">Show</button>
            </div>
            <p id="password-hint" class="password-hint">Use 12 to 1024 characters.</p>

            <label for="confirm">Confirm password</label>
            <div class="password-control">
                <input type="password" id="confirm" name="confirm" required
                       minlength="12" maxlength="1024" autocomplete="new-password"
                       aria-describedby="password-match">
                <button type="button" class="password-toggle" hidden
                        aria-controls="confirm" aria-label="Show confirmation password"
                        data-password-label="confirmation password">Show</button>
            </div>
            <p id="password-match" class="password-match" role="status" aria-live="polite"></p>

            <button type="submit" class="auth-primary">Reset Password</button>
        </form>
        <p class="auth-footer"><a href="/login">Back to Login</a></p>
      </main>
        {{ password_script|safe }}
    </body>
    </html>
    """, error=error), (400 if error else 200)
#----------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email).first()

        if user is None or not user.check_password(password):
            return redirect(url_for("login", error="invalid"))

        login_user(user)

        if app.config["FREE_ACCESS"]:
            return redirect(url_for("index"))

        return redirect(url_for("subscribe"))

    success_message = ""
    if request.args.get("error") == "invalid":
        success_message = """
        <div class="password-error" role="alert">
            <strong>Unable to sign in.</strong>
            <p style="margin-bottom:0;">
                Please check your email and password.
                If you don't have an account, click
                Create an Account below.
            </p>
        </div>
        """
    if request.args.get("registered") == "1":
        registered_message = (
            "Please sign in to start mapping for free."
            if app.config["FREE_ACCESS"]
            else "Please sign in to start your 7-day free trial."
        )
        success_message = f"""
        <div class="auth-notice" role="status">
            <strong>Account created successfully!</strong>
            <p style="margin-bottom:0;">
                {registered_message}
            </p>
        </div>
        """

    return render_password_page("""
    <!doctype html>
    <html lang="en">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Login - Texas Parcel Mapper</title>
        {{ password_style|safe }}
    </head>
    <body>
      <main class="auth-card">
        <a class="auth-brand" href="/">Texas Parcel Mapper</a>
        <h1>Customer Login</h1>
        {{ success_message|safe }}
        <form method="post" action="/login">
            <label for="email">Email address</label>
            <input type="email" id="email" name="email" required autocomplete="email">

            <label for="password">Password</label>
            <div class="password-control">
                <input type="password" id="password" name="password" required autocomplete="current-password">
                <button type="button" class="password-toggle" hidden
                        aria-controls="password" aria-label="Show password"
                        data-password-label="password">Show</button>
            </div>

            <button type="submit" class="auth-primary">Sign In</button>
        </form>

        <p class="auth-footer"><a href="/forgot-password">Forgot your password?</a></p>
        <div class="auth-separator">New to Texas Parcel Mapper?</div>
        <a href="/register" class="auth-secondary">Create an Account</a>
        {% if config["FREE_ACCESS"] %}
        <p class="auth-footer">Free for a limited time. No credit card required.</p>
        {% else %}
        <p class="auth-footer">Start your 7-day free trial</p>
        {% endif %}
        {% if not config.get('FREE_ACCESS', False) %}
        <section aria-labelledby="demo-heading" class="auth-demo">
            <h2 id="demo-heading">
                Watch a Demonstration
            </h2>
            <p>
                See how Texas Parcel Mapper identifies property ownership
                using your current location or a GPS-tagged photo.
            </p>
            <iframe
                src="https://www.youtube-nocookie.com/embed/8dVNDFuzJ_U"
                title="Texas Parcel Mapper Demonstration"
                width="420" height="640"
                loading="lazy"
                referrerpolicy="strict-origin-when-cross-origin"
                allow="encrypted-media; picture-in-picture; fullscreen"
                allowfullscreen>
            </iframe>
            <p>
                <a href="https://youtu.be/8dVNDFuzJ_U" target="_blank"
                   rel="noopener noreferrer">
                    Watch on YouTube
                </a>
            </p>
        </section>
        {% endif %}
      </main>
        {{ password_script|safe }}
    </body>
    </html>
    """, success_message=success_message)
#----------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        if not email or len(email) > 255 or "@" not in email:
            return register_form(email[:255], "Invalid email address.", 400)

        if len(password) < 12 or len(password) > 1024:
            return register_form(
                email, "Password must contain between 12 and 1024 characters.", 400
            )

        if password != confirm:
            return register_form(email, "Passwords do not match.", 400)

        if User.query.filter_by(email=email).first():
            return register_form(email, "Account already exists.", 409)

        user = User(email=email)
        user.set_password(password)

        try:
            db.session.add(user)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return register_form(email, "Account already exists.", 409)

        return redirect(url_for("login", registered="1"))
    return register_form()


def register_form(email="", error="", status=200):
    return render_password_page("""
    <!doctype html>
    <html lang="en">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Create Account - Texas Parcel Mapper</title>
        {{ password_style|safe }}
    </head>
    <body>
      <main class="auth-card">
        <a class="auth-brand" href="/">Texas Parcel Mapper</a>
        <h1>Create Your Account</h1>
        {% if config["FREE_ACCESS"] %}
        <p class="auth-intro">Create a free account. No credit card required.</p>
        {% else %}
        <p class="auth-intro">Start your 7-day free trial.</p>
        {% endif %}

        {% if error %}
        <div class="password-error" role="alert">{{ error }}</div>
        {% endif %}
        <form method="post" action="/register" data-password-confirmation>
            <label for="email">Email address</label>
            <input type="email" id="email" name="email" required maxlength="255" value="{{ email }}"
                   autocomplete="email">

            <label for="password">Password</label>
            <div class="password-control">
                <input type="password" id="password" name="password" required minlength="12" maxlength="1024"
                       autocomplete="new-password" aria-describedby="password-hint">
                <button type="button" class="password-toggle" hidden
                        aria-controls="password" aria-label="Show password"
                        data-password-label="password">Show</button>
            </div>
            <p id="password-hint" class="password-hint">Use 12 to 1024 characters.</p>

            <label for="confirm">Confirm password</label>
            <div class="password-control">
                <input type="password" id="confirm" name="confirm" required
                       minlength="12" maxlength="1024" autocomplete="new-password"
                       aria-describedby="password-match">
                <button type="button" class="password-toggle" hidden
                        aria-controls="confirm" aria-label="Show confirmation password"
                        data-password-label="confirmation password">Show</button>
            </div>
            <p id="password-match" class="password-match" role="status" aria-live="polite"></p>

            <button type="submit" class="auth-primary">Create Account</button>
        </form>
        <p class="auth-footer">Already have an account? <a href="/login">Sign In</a></p>
      </main>
        {{ password_script|safe }}
    </body>
    </html>
    """, email=email, error=error), status

#----------------------------------------------------------------------
PAGE = """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Texas Parcel Mapper</title>
<!-- Leaflet interactive mapping library -->
<link
  rel="stylesheet"
  href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@turf/turf@6.5.0/turf.min.js"></script>
<style>
:root{font-family:system-ui,-apple-system,sans-serif;color:#192a3b;background:#f2f5f8}
main{max-width:700px;margin:2rem auto;padding:1.5rem;background:white;border-radius:16px;box-shadow:0 3px 20px #0001}
h1{font-size:1.55rem}p{line-height:1.5}input{display:block;width:100%;margin:1rem 0;font-size:1rem}
button,.download{display:inline-block;border:0;border-radius:9px;background:#135e9a;color:white;padding:.85rem 1.15rem;font-weight:650;text-decoration:none;font-size:1rem;cursor:pointer}
.error{color:#a02020;background:#fff2f2;padding:1rem;border-radius:8px}.muted{color:#596a77;font-size:.92rem}
img{width:100%;height:auto;border-radius:9px;border:1px solid #ddd}
#interactive_map {
    width: 100%;
    height: 450px;
    border: 1px solid #ddd;
    border-radius: 9px;
    margin: 1rem 0;
}

#interactive_map {
    position: relative;
}

#center_dot {
    position: absolute;
    left: 50%;
    top: 50%;
    width: 14px;
    height: 14px;
    background: #0066ff;
    border: 3px solid white;
    border-radius: 50%;
    box-shadow: 0 0 0 2px #0066ff, 0 2px 8px #0005;
    transform: translate(-50%, -50%);
    z-index: 1000;
    pointer-events: none;
}

pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f6f8;padding:1rem;border-radius:8px}
.spinner{display:inline-block;width:18px;height:18px;border:3px solid #cbd5e1;border-top-color:#135e9a;border-radius:50%;animation:spin .8s linear infinite;vertical-align:middle}
@keyframes spin{to{transform:rotate(360deg)}}
#processing_status{margin-top:1rem;padding:1rem;background:#eef6fc;border-radius:9px}
#processing_status[hidden]{display:none}
button:disabled{opacity:.6;cursor:wait}
</style></head><body><main>
<h1>Texas Parcel Mapper</h1>
{% if config["FREE_ACCESS"] %}
<p style="background:#e8f5e9;padding:1rem;border-radius:9px">
    <strong>Free access for a limited time.</strong> Enjoy Texas Parcel Mapper without a subscription requirement.
</p>
{% endif %}
{% if not config["FREE_ACCESS"] or current_user.stripe_customer_id %}
<p>
    <a href="{{ url_for('billing') }}">Manage Subscription</a>
</p>
{% endif %}
<p>Upload a <strong>GPS-tagged photo</strong> or use your <strong>current location</strong>, then click <strong>Identify Parcel</strong> to generate a map showing the parcel and its ownership information.</p><form id="parcel_form" method="post" enctype="multipart/form-data">
<label for="photo"><strong>Select original photograph</strong></label>
<input id="photo" type="file" name="photo" accept="image/jpeg,image/heic,image/heif,image/tiff">
<input type="hidden" id="phone_lat" name="phone_lat">
<input type="hidden" id="phone_lon" name="phone_lon">
<input type="hidden" id="phone_accuracy" name="phone_accuracy">
<button type="button" id="location_button" onclick="usePhoneLocation()">Use My Current Location</button>
<p id="location_status" class="muted" role="status"></p>
<button type="submit" id="submit_button">Identify parcel</button>
<div id="processing_status" role="status" aria-live="polite" hidden>
  <p><span class="spinner"></span> <strong>Identifying parcel...</strong></p>
  <p id="processing_timer" class="muted">Elapsed time: 0 seconds</p>
  <p class="muted">Locating parcel records and generating your map. This may take a minute.</p>
</div>
</form>
<script>
document.getElementById("parcel_form").addEventListener("submit", function() {
    const button = document.getElementById("submit_button");
    const status = document.getElementById("processing_status");
    const timer = document.getElementById("processing_timer");
    // Clear previous errors before processing a new request.
    document.querySelectorAll(".error").forEach(function(element) {
        element.hidden = true;
    });
    status.hidden = false;
    button.disabled = true;
    button.textContent = "Processing...";

    const started = Date.now();
    setInterval(function() {
        const seconds = Math.floor((Date.now() - started) / 1000);
        timer.textContent = "Elapsed time: " + seconds + " seconds";
    }, 1000);
});

function usePhoneLocation() {
    const status = document.getElementById("location_status");
    const button = document.getElementById("location_button");

    if (!navigator.geolocation) {
        status.textContent = "Your browser does not support location services.";
        return;
    }

    button.disabled = true;
    status.textContent = "Requesting your phone's location...";

    navigator.geolocation.getCurrentPosition(
        function(position) {
            document.getElementById("phone_lat").value = position.coords.latitude;
            document.getElementById("phone_lon").value = position.coords.longitude;
            document.getElementById("phone_accuracy").value = position.coords.accuracy;
            status.textContent = "Phone GPS acquired. You can now identify the parcel.";
            button.disabled = false;
        },
        function(error) {
            document.getElementById("phone_lat").value = "";
            document.getElementById("phone_lon").value = "";
            document.getElementById("phone_accuracy").value = "";
            status.textContent = "Unable to get location: " + error.message;
            button.disabled = false;
        },
        {enableHighAccuracy: true, timeout: 15000, maximumAge: 0}
    );
}
window.addEventListener("pageshow", function() {
    document.getElementById("processing_status").hidden = true;

    const button = document.getElementById("submit_button");
    button.disabled = false;
    button.textContent = "Identify parcel";
});

</script>
{% if error %}<p class="error">{{ error }}</p>{% endif %}
{% if result %}
{% if result.match_type == "exact" %}
<p style="background:#e8f5e9;padding:1rem;border-radius:9px">
<strong>Exact parcel intersection</strong><br>
Your GPS point falls inside or on the boundary of this parcel.
</p>
{% elif result.match_type == "nearby" %}
<p style="background:#fff3cd;padding:1rem;border-radius:9px">
<strong>Nearby parcel — verify this result</strong><br>
Your GPS point falls outside this parcel.
The nearest parcel is {{ result.match_distance }} meters away.
This may not be the correct property.
</p>
{% else %}
<p class="muted">Parcel match method could not be determined.</p>
{% endif %}
<h2>GPS Location Acquired</h2>
<p class="muted">The GPS location is an initial estimate. Use the interactive map below to select and confirm the correct parcel.</p>
<p><strong>{{ result.gps_source }}:</strong> {{ result.lat }}, {{ result.lon }}</p>
{% if result.accuracy is not none %}
<p><strong>Reported GPS accuracy:</strong> ±{{ result.accuracy }} feet</p>
{% endif %}

<h2>Interactive Parcel Map</h2>
<p class="muted">Drag the map beneath the blue dot until it is positioned over the correct parcel. Review the ownership information, then click Confirm This Parcel.</p>
<div id="interactive_map"></div>
<p id="adjusted_coordinates" class="muted"></p>

<div id="selected_parcel_details">
    <p class="muted">Move the map to select a parcel.</p>
</div>

<button type="button" id="confirm_parcel" disabled>
    Confirm This Parcel
</button>

<button type="button" id="change_parcel" hidden>
    Change Selection
</button>

<p id="selection_status" class="muted"></p>

<script>
(function() {
    const lat = {{ result.lat | tojson }};
    const lon = {{ result.lon | tojson }};
    const geojsonUrl = {{ url_for('get_geojson', token=result.token) | tojson }};

    const map = L.map("interactive_map").setView(
        [Number(lat), Number(lon)], 17
    );

    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        attribution: '&copy; OpenStreetMap contributors',
        maxZoom: 19
    }).addTo(map);

    // Original GPS location, preserved for reference.
    const originalGps = L.latLng(Number(lat), Number(lon));

    // Fixed blue dot centered over the map.
    const centerDot = document.createElement("div");
    centerDot.id = "center_dot";
    centerDot.title = "Move the map to position this dot over a parcel";

    document.getElementById("interactive_map").appendChild(centerDot);

    // Track the geographic coordinates underneath the fixed dot.
    function updateCenterPosition() {
        const center = map.getCenter();

        document.getElementById("adjusted_coordinates").textContent =
            "Selected location: " +
            center.lat.toFixed(7) + ", " +
            center.lng.toFixed(7);
    }

    map.on("moveend", updateCenterPosition);
    updateCenterPosition();
    // ---------------------------------------------------------
        const detailsBox = document.getElementById("selected_parcel_details");
    const confirmButton = document.getElementById("confirm_parcel");
    const changeButton = document.getElementById("change_parcel");
    const selectionStatus = document.getElementById("selection_status");

    let selectedFeature = null;
    let selectedLayer = null;
    let selectionLocked = false;

    function updateSelectedParcel(data, parcels) {
        if (selectionLocked) return;

        const center = map.getCenter();
        const point = turf.point([center.lng, center.lat]);

        let matchedFeature = null;

        for (const feature of data.features) {
            if (!feature.geometry) continue;

            if (turf.booleanPointInPolygon(point, feature)) {
                matchedFeature = feature;
                break;
            }
        }

        if (selectedLayer) {
            parcels.resetStyle(selectedLayer);
            selectedLayer = null;
        }

        selectedFeature = matchedFeature;

        if (!matchedFeature) {
            detailsBox.textContent =
                "No parcel found beneath the blue dot. Move the map to another property.";
            confirmButton.disabled = true;
            selectionStatus.textContent = "";
            return;
        }

        const p = matchedFeature.properties || {};

        detailsBox.innerHTML =
            "<strong>Owner:</strong> " + escapeHtml(p.OWNER_NAME) +
            "<br><strong>Property ID:</strong> " + escapeHtml(p.PROP_ID) +
            "<br><strong>Geo ID:</strong> " + escapeHtml(p.GEO_ID) +
            "<br><strong>Address:</strong> " + escapeHtml(p.SITUS_ADDR);

        parcels.eachLayer(function(layer) {
            if (layer.feature === matchedFeature) {
                selectedLayer = layer;
                layer.setStyle({
                    color: "red",
                    weight: 3,
                    fillColor: "#fff5a5",
                    fillOpacity: 0.45
                });
            }
        });

        confirmButton.disabled = false;
        selectionStatus.textContent = "Move the map to change the selected parcel.";
    }

    fetch(geojsonUrl)
        .then(response => {
            if (!response.ok) throw new Error("GeoJSON request failed");
            return response.json();
        })
        .then(data => {
            const parcels = L.geoJSON(data, {
                style: {
                    color: "#555",
                    weight: 1,
                    fillColor: "#3388ff",
                    fillOpacity: 0.08
                },
                onEachFeature: function(feature, layer) {
                    const p = feature.properties || {};

                    layer.bindPopup(
                        "<strong>Owner:</strong> " + escapeHtml(p.OWNER_NAME) +
                        "<br><strong>Property ID:</strong> " + escapeHtml(p.PROP_ID) +
                        "<br><strong>Geo ID:</strong> " + escapeHtml(p.GEO_ID) +
                        "<br><strong>Address:</strong> " + escapeHtml(p.SITUS_ADDR)
                    );
                }
            }).addTo(map);

            // Keep the original GPS position centered initially.
            map.setView(originalGps, 17);

            map.on("moveend", function() {
                updateSelectedParcel(data, parcels);
            });

            updateSelectedParcel(data, parcels);

             confirmButton.addEventListener("click", async function() {
                if (!selectedFeature || selectionLocked) return;

                const center = map.getCenter();
                const propId = selectedFeature.properties.PROP_ID;

                confirmButton.disabled = true;
                selectionStatus.textContent =
                    "Generating final parcel report and PNG...";

                try {
                    const response = await fetch(
                        "{{ url_for('confirm_parcel', token=result.token) }}",
                        {
                            method: "POST",
                            headers: {
                                "Content-Type": "application/json"
                            },
                            body: JSON.stringify({
                                lat: center.lat,
                                lon: center.lng,
                                prop_id: String(propId)
                            })
                        }
                    );

                    const result = await response.json();

                    if (!response.ok || !result.success) {
                        throw new Error(
                            result.error || "Parcel confirmation failed."
                        );
                    }

                    selectionLocked = true;

                    map.dragging.disable();
                    map.touchZoom.disable();
                    map.doubleClickZoom.disable();
                    map.scrollWheelZoom.disable();
                    map.boxZoom.disable();
                    map.keyboard.disable();

                    confirmButton.hidden = true;
                    changeButton.hidden = false;

                    const finalDetails =
                        document.getElementById("final_parcel_details");

                    finalDetails.textContent = result.details;

                    const finalMap =
                        document.getElementById("final_parcel_map");

                    const finalDownload =
                        document.getElementById("final_map_download");

                    const refreshedUrl =
                        result.map_url + "?v=" + Date.now();

                    finalMap.src = refreshedUrl;
                    finalDownload.href = refreshedUrl;

                    document.getElementById(
                        "final_parcel_result"
                    ).hidden = false;

                    selectionStatus.textContent =
                        "Parcel confirmed. Final report and PNG generated.";

                } catch (error) {
                    console.error("Confirmation error:", error);
                    selectionStatus.textContent =
                        "Confirmation failed: " + error.message;
                } finally {
                    if (!selectionLocked) {
                        confirmButton.disabled = false;
                    }
                }
            });

            changeButton.addEventListener("click", function() {
                selectionLocked = false;

                map.dragging.enable();
                map.touchZoom.enable();
                map.doubleClickZoom.enable();
                map.scrollWheelZoom.enable();
                map.boxZoom.enable();
                map.keyboard.enable();

                confirmButton.hidden = false;
                changeButton.hidden = true;

                updateSelectedParcel(data, parcels);
            });
        })
        .catch(error => {
            console.error("Interactive map error:", error);
            detailsBox.textContent =
                "Unable to load parcel boundaries. Please try again.";
        });
    //------------------------------------------------
    function escapeHtml(value) {
        const div = document.createElement("div");
        div.textContent = value == null ? "" : String(value);
        return div.innerHTML;
    }
})();
</script>

<div id="final_parcel_result" hidden>
    <h2>Confirmed Parcel Report</h2>

    <pre id="final_parcel_details"></pre>

    <h2>Final Parcel Map</h2>

    <a
        id="final_map_download"
        class="download"
        href="#"
        download="parcel_map.png"
    >
        Save parcel map (PNG)
    </a>

    <p>
        <img
            id="final_parcel_map"
            alt="Confirmed parcel ownership map"
        >
    </p>
</div>
{% endif %}
<p class="muted">GPS identifies the camera's location, which may differ from the photographed property. Parcel boundaries and ownership information are based on appraisal/GIS records and should be independently verified. This service does not provide a title opinion.</p></main></body></html>"""


def purge_old_results():
    now = time.time()
    for token, item in list(results.items()):
        if now - item["timestamp"] > RESULT_TTL:
            results.pop(token, None)


def parcel_details_from_output(output: str, png: Path) -> str:
    """Extract the fields already printed by the existing mapping script."""
    fields = ("OWNER_NAME", "PROP_ID", "GEO_ID", "LEGAL_AREA", "LEGAL_DESC", "SITUS_ADDR")
    found = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip() in fields:
            found[key.strip()] = value.strip()
    if found:
        return "\n".join(f"{field}: {found[field]}" for field in fields if field in found)
    return f"Map: {png.name}"


@app.errorhandler(RequestEntityTooLarge)
def too_large(_):
    return render_template_string(PAGE, error="File exceeds 25 MB. Please choose a smaller original photo.", result=None), 413


@app.route("/")
def home():
    return render_template("home.html")

@app.route("/robots.txt")
def robots_txt():
    return Response(
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /app\n"
        "Disallow: /map/\n"
        "Disallow: /geojson/\n"
        "Disallow: /billing\n"
        "Disallow: /checkout-success\n"
        "Sitemap: https://texasparcelmapper.com/sitemap.xml\n",
        mimetype="text/plain"
    )

@app.route("/sitemap.xml")
def sitemap_xml():
    return Response(
        """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>https://texasparcelmapper.com/</loc>
    </url>
</urlset>""",
        mimetype="application/xml"
    )

@app.route("/app", methods=["GET", "POST"])
def index():
    purge_old_results()
    if request.method == "GET":
        return render_template_string(PAGE, error=None, result=None)

    uploaded = request.files.get("photo")
    has_photo = bool(uploaded and uploaded.filename)

    phone_lat = request.form.get("phone_lat", "").strip()
    phone_lon = request.form.get("phone_lon", "").strip()
    phone_accuracy = request.form.get("phone_accuracy", "").strip()

    if not has_photo and not (phone_lat and phone_lon):
        return render_template_string(
            PAGE,
            error="Select a photograph or tap 'Use My Current Location'.",
            result=None,
        ), 400

    suffix = ""
    if has_photo:
        suffix = Path(secure_filename(uploaded.filename)).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".heic", ".heif", ".tif", ".tiff"}:
            return render_template_string(
                PAGE,
                error="Please upload a JPEG, HEIC, HEIF, or TIFF photograph.",
                result=None,
            ), 400

    try:
        with TemporaryDirectory(prefix="parcel_photo_") as tmp:
            gps_source = "Phone GPS"

            if has_photo:
                photo_path = Path(tmp) / ("upload" + suffix)
                uploaded.save(photo_path)

                try:
                    lat, lon = extract_coordinates(photo_path)
                    gps_source = "Photo GPS"
                except ValueError:
                    if not (phone_lat and phone_lon):
                        raise ValueError(
                            "This photograph has no GPS coordinates. "
                            "Tap 'Use My Current Location' and try again."
                        )

            if gps_source == "Phone GPS":
                try:
                    lat = float(phone_lat)
                    lon = float(phone_lon)
                except ValueError:
                    raise ValueError("Invalid phone GPS coordinates.")

                import math
                if not (
                    math.isfinite(lat)
                    and math.isfinite(lon)
                    and -90 <= lat <= 90
                    and -180 <= lon <= 180
                ):
                    raise ValueError("Invalid phone GPS coordinates.")

            if not map_lock.acquire(blocking=False):
                return render_template_string(PAGE, error="Another map is being generated. Please try again shortly.", result=None), 429
            try:
                log = io.StringIO()
                with contextlib.redirect_stdout(log):
                    map_path, geojson_path = run_mapper(
                        lat, lon, include_geojson=True
                    )
                output = log.getvalue()
                app.logger.info("Map generation completed: %s", map_path.name)
                # The existing mapper overwrites maps for the same parcel. Make a
                # separate snapshot per request so links remain stable.
                token = secrets.token_urlsafe(24)
                snapshot_dir = BASE / "web_results"
                snapshot_dir.mkdir(exist_ok=True)
                snapshot = snapshot_dir / f"{token}.png"
                import shutil
                shutil.copy2(map_path, snapshot)

                geojson_snapshot = snapshot_dir / f"{token}.geojson"
                shutil.copy2(geojson_path, geojson_snapshot)

                results[token] = {
                    "path": snapshot,
                    "geojson_path": geojson_snapshot,
                    "timestamp": time.time(),
                }
            finally:
                map_lock.release()
        import re
        match_type = "unknown"
        match_distance = None

        if "Exact parcel match found." in output:
            match_type = "exact"
        else:
            match = re.search(
                r"Nearest parcel distance: ([0-9.]+) meters",
                output
            )
            if match:
                match_type = "nearby"
                match_distance = match.group(1)

        accuracy_display = None
        if gps_source == "Phone GPS" and phone_accuracy:
            try:
                import math
                accuracy_value = float(phone_accuracy)
                if math.isfinite(accuracy_value) and accuracy_value >= 0:
                    accuracy_display = f"{accuracy_value * 3.28084:.1f}"
            except ValueError:
                pass

        result = {"accuracy": accuracy_display, "match_type": match_type, "match_distance": match_distance, "lat": f"{lat:.7f}", "lon": f"{lon:.7f}", "gps_source": gps_source, "details": parcel_details_from_output(output, map_path), "token": token}
        return render_template_string(PAGE, error=None, result=result)
    except (RuntimeError, OSError, ValueError):
        app.logger.exception("Photo processing failed")
        return render_template_string(
            PAGE,
            error=(
                "We couldn't identify a parcel at this location. "
                "This may occur on public property, roads, or areas "
                "without available parcel records. "
                "Please try another location."
            ),
            result=None
        ), 400

@app.route("/confirm/<token>", methods=["POST"])
def confirm_parcel(token):
    purge_old_results()

    item = results.get(token)
    if item is None:
        abort(404)

    data = request.get_json(silent=True) or {}

    try:
        lat = float(data["lat"])
        lon = float(data["lon"])
        prop_id = str(data["prop_id"])

        import math
        if not (
            math.isfinite(lat)
            and math.isfinite(lon)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
            and prop_id.strip()
        ):
            raise ValueError("Invalid confirmed parcel selection.")

        if not map_lock.acquire(blocking=False):
            return {"error": "Another map is being generated. Please try again."}, 429

        try:
            log = io.StringIO()

            with contextlib.redirect_stdout(log):
                map_path = run_mapper(
                    lat,
                    lon,
                    exact_only=True,
                    prop_id=prop_id,
                )

            output = log.getvalue()

            import shutil
            shutil.copy2(map_path, item["path"])

            item["details"] = parcel_details_from_output(
                output, map_path
            )
            item["confirmed"] = True

        finally:
            map_lock.release()

        return {
            "success": True,
            "details": item["details"],
            "map_url": f"/map/{token}",
        }

    except (KeyError, ValueError, RuntimeError, OSError):
        app.logger.exception("Parcel confirmation failed")
        return {
            "error": (
                "We couldn't identify a parcel at this location. "
                "Please select another location and try again."
            )
        }, 400
@app.route("/map/<token>")
def get_map(token):
    purge_old_results()
    item = results.get(token)
    if item is None or not item["path"].is_file():
        abort(404)
    return send_file(item["path"], mimetype="image/png", as_attachment=False, download_name="parcel_map.png")

@app.route("/geojson/<token>")
def get_geojson(token):
    purge_old_results()

    item = results.get(token)

    if item is None:
        abort(404)

    geojson_path = item.get("geojson_path")

    if geojson_path is None or not geojson_path.is_file():
        abort(404)

    return send_file(
        geojson_path,
        mimetype="application/geo+json",
        as_attachment=False
    )

if __name__ == "__main__":
    print("Photo-to-parcel web app running on port 5000")
    print("Open http://<your-debian-computer-LAN-IP>:5000 on your phone")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
