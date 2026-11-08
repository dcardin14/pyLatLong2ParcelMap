"""Tests for the Stripe Checkout recovery flow in parcel_web.

Covers the current checkout helpers: has_open_stripe_subscription,
reset_expired_checkout, recover_missing_checkout, prepare_canceled_checkout,
and the /subscribe route's session reuse and recovery behavior.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import User
from parcel_web import (
    app,
    checkout_attempt_needs_recovery,
    has_open_stripe_subscription,
    prepare_canceled_checkout,
    recover_missing_checkout,
    reset_expired_checkout,
)


def make_session(user_id="123", expires_in=1800, **overrides):
    session = SimpleNamespace(
        id="cs_test",
        client_reference_id=user_id,
        customer="cus_test_123",
        subscription=None,
        status="open",
        url="https://checkout.stripe.com/test",
        expires_at=int(datetime.now(timezone.utc).timestamp()) + expires_in,
    )
    for key, value in overrides.items():
        setattr(session, key, value)
    return session


def make_user(**overrides):
    defaults = dict(
        id=123,
        email="customer@example.com",
        password_hash="test_hash",
        subscription_status="inactive",
        stripe_customer_id="cus_test_123",
        stripe_subscription_id=None,
        stripe_checkout_session_id=None,
        stripe_checkout_attempt_id=None,
        stripe_checkout_attempt_started_at=None,
        trial_used=False,
    )
    defaults.update(overrides)
    return User(**defaults)


# ----------------------------------------------------------------------
# has_open_stripe_subscription
# ----------------------------------------------------------------------

def test_open_subscription_detected():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_1", status="active")
    ])

    assert has_open_stripe_subscription(client, "cus_test_123")


def test_trialing_subscription_is_open():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_1", status="trialing")
    ])

    assert has_open_stripe_subscription(client, "cus_test_123")


def test_no_open_subscription_when_all_canceled():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_1", status="canceled"),
        SimpleNamespace(id="sub_2", status="canceled"),
    ])

    assert not has_open_stripe_subscription(client, "cus_test_123")


def test_no_open_subscription_when_none_exist():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([])

    assert not has_open_stripe_subscription(client, "cus_test_123")


# ----------------------------------------------------------------------
# checkout_attempt_needs_recovery
# ----------------------------------------------------------------------

def test_fresh_attempt_does_not_need_recovery():
    assert not checkout_attempt_needs_recovery(datetime.now(timezone.utc))


def test_old_attempt_needs_recovery():
    old = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - 300, timezone.utc
    )
    assert checkout_attempt_needs_recovery(old)


def test_missing_attempt_timestamp_needs_recovery():
    assert checkout_attempt_needs_recovery(None)


def test_naive_attempt_timestamp_is_treated_as_utc():
    naive = datetime.now(timezone.utc).replace(tzinfo=None)
    assert not checkout_attempt_needs_recovery(naive)


# ----------------------------------------------------------------------
# reset_expired_checkout
# ----------------------------------------------------------------------

def test_reset_rejects_non_expired_session():
    client = MagicMock()
    user = make_user(stripe_checkout_session_id="cs_test")

    session = make_session(status="open")

    assert not reset_expired_checkout(client, user, session)
    client.v1.subscriptions.list.assert_not_called()


def test_reset_rejects_session_with_subscription():
    client = MagicMock()
    user = make_user(stripe_checkout_session_id="cs_test")

    session = make_session(status="expired", subscription="sub_existing")

    assert not reset_expired_checkout(client, user, session)


def test_reset_rejects_when_open_subscription_exists():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_1", status="active")
    ])
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([])

    user = make_user(stripe_checkout_session_id="cs_test")
    session = make_session(status="expired")

    assert not reset_expired_checkout(client, user, session)


def test_reset_rejects_when_another_open_session_exists():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([])

    other_open = make_session(expires_in=3600)
    other_open.id = "cs_other_open"
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        other_open
    ])

    user = make_user(stripe_checkout_session_id="cs_test")
    session = make_session(status="expired")

    assert not reset_expired_checkout(client, user, session)


def test_reset_clears_expired_session_with_compare_and_swap():
    engine = create_engine("sqlite://")
    User.__table__.create(engine)

    try:
        with Session(engine) as db_session:
            db_session.add(make_user(
                stripe_checkout_session_id="cs_expired",
                stripe_checkout_attempt_id="attempt_old",
                stripe_checkout_attempt_started_at=datetime.now(timezone.utc),
            ))
            db_session.commit()

        user = make_user(
            stripe_checkout_session_id="cs_expired",
            stripe_checkout_attempt_id="attempt_old",
        )

        client = MagicMock()
        client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([])
        client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([])

        expired = make_session(status="expired")
        expired.id = "cs_expired"

        with app.app_context():
            with (
                patch("parcel_web.db.session") as mock_db_session,
            ):
                # Route the compare-and-swap to the throwaway database.
                mock_db_session.execute.side_effect = Session(engine).execute
                mock_db_session.commit.side_effect = lambda: None
                mock_db_session.refresh.side_effect = lambda u: None

                result = reset_expired_checkout(client, user, expired)

        assert result is True

        with Session(engine) as db_session:
            row = db_session.get(User, 123)
            assert row.stripe_checkout_session_id is None
            assert row.stripe_checkout_attempt_id is None
            assert row.stripe_checkout_attempt_started_at is None
    finally:
        engine.dispose()


# ----------------------------------------------------------------------
# recover_missing_checkout
# ----------------------------------------------------------------------

def test_recover_returns_none_without_customer():
    client = MagicMock()
    user = make_user(stripe_customer_id=None)

    assert recover_missing_checkout(client, user) is None
    client.v1.checkout.sessions.list.assert_not_called()


def test_recover_finds_single_open_session():
    client = MagicMock()
    open_session = make_session(status="open")
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        open_session
    ])

    user = make_user()

    assert recover_missing_checkout(client, user) is open_session


def test_recover_ignores_other_users_sessions():
    client = MagicMock()
    other = make_session(user_id="456", status="open")
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        other
    ])

    user = make_user()

    assert recover_missing_checkout(client, user) is None


def test_recover_returns_none_with_multiple_open_sessions():
    client = MagicMock()
    first = make_session(status="open")
    first.id = "cs_first"
    second = make_session(status="open")
    second.id = "cs_second"
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        first, second
    ])

    user = make_user()

    assert recover_missing_checkout(client, user) is None


def test_recover_returns_none_when_no_open_sessions():
    client = MagicMock()
    expired = make_session(status="expired")
    client.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        expired
    ])

    user = make_user()

    assert recover_missing_checkout(client, user) is None


# ----------------------------------------------------------------------
# prepare_canceled_checkout
# ----------------------------------------------------------------------

def test_prepare_rejects_non_canceled_user():
    client = MagicMock()
    user = make_user(subscription_status="active")

    assert not prepare_canceled_checkout(client, user)


def test_prepare_rejects_when_subscription_still_open():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_old", status="active")
    ])

    user = make_user(
        subscription_status="canceled",
        trial_used=True,
        stripe_subscription_id="sub_old",
    )

    assert not prepare_canceled_checkout(client, user)


def test_prepare_rejects_when_saved_subscription_not_canceled_in_stripe():
    client = MagicMock()
    client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_other", status="canceled")
    ])

    user = make_user(
        subscription_status="canceled",
        trial_used=True,
        stripe_subscription_id="sub_old",
    )

    assert not prepare_canceled_checkout(client, user)


def test_prepare_allows_resubscribe_after_cancellation():
    engine = create_engine("sqlite://")
    User.__table__.create(engine)

    try:
        with Session(engine) as db_session:
            db_session.add(make_user(
                subscription_status="canceled",
                trial_used=True,
                stripe_subscription_id="sub_old",
                stripe_checkout_session_id="cs_old",
                stripe_checkout_attempt_id="attempt_old",
                stripe_checkout_attempt_started_at=datetime.now(timezone.utc),
            ))
            db_session.commit()

        client = MagicMock()
        client.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
            SimpleNamespace(id="sub_old", status="canceled")
        ])
        client.v1.checkout.sessions.retrieve.return_value = make_session(
            status="complete", subscription="sub_old"
        )
        client.v1.checkout.sessions.retrieve.return_value.id = "cs_old"

        user = make_user(
            subscription_status="canceled",
            trial_used=True,
            stripe_subscription_id="sub_old",
            stripe_checkout_session_id="cs_old",
            stripe_checkout_attempt_id="attempt_old",
        )

        with app.app_context():
            with patch("parcel_web.db.session") as mock_db_session:
                real_session = Session(engine)
                mock_db_session.execute.side_effect = real_session.execute
                mock_db_session.commit.side_effect = real_session.commit
                mock_db_session.refresh.side_effect = lambda u: None

                result = prepare_canceled_checkout(client, user)

        assert result is True

        with Session(engine) as db_session:
            row = db_session.get(User, 123)
            assert row.stripe_checkout_session_id is None
            assert row.stripe_checkout_attempt_id is None
    finally:
        engine.dispose()


# ----------------------------------------------------------------------
# /subscribe route
# ----------------------------------------------------------------------

def subscribe_client(user, mock_stripe):
    client = app.test_client()
    client.__enter__()
    patches = [
        patch("parcel_web.login_manager._user_callback", return_value=user),
        patch("parcel_web.stripe.StripeClient", mock_stripe),
        patch.dict("parcel_web.os.environ", {
            "STRIPE_SECRET_KEY": "sk_test_mock",
            "STRIPE_PRICE_ID": "price_test_mock",
        }),
    ]
    for p in patches:
        p.start()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    return client, patches


def test_subscribe_requires_login():
    with app.test_client() as client:
        response = client.post("/subscribe")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_existing_subscriber_cannot_subscribe_again():
    user = make_user(
        subscription_status="active",
        stripe_subscription_id="sub_existing_123",
    )

    client, patches = subscribe_client(user, MagicMock())
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409


def test_subscribe_reuses_open_checkout_session():
    user = make_user(stripe_checkout_session_id="cs_test_existing")

    existing = make_session(status="open")
    existing.id = "cs_test_existing"

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.checkout.sessions.retrieve.return_value = existing

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 303
    assert response.headers["Location"] == existing.url
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_rejects_another_users_checkout():
    user = make_user(stripe_checkout_session_id="cs_test_other_user")

    other_session = make_session(user_id="456", status="open")
    other_session.id = "cs_test_other_user"

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.checkout.sessions.retrieve.return_value = other_session

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_rejects_completed_checkout_pending_sync():
    user = make_user(stripe_checkout_session_id="cs_completed")

    completed = make_session(status="complete", subscription="sub_new")
    completed.id = "cs_completed"

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.checkout.sessions.retrieve.return_value = completed

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_blocks_when_open_stripe_subscription_exists():
    user = make_user()  # has stripe_customer_id, no local subscription

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([
        SimpleNamespace(id="sub_existing", status="active")
    ])

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_waits_for_fresh_checkout_attempt():
    user = make_user(
        stripe_checkout_attempt_id="attempt_pending",
        stripe_checkout_attempt_started_at=datetime.now(timezone.utc),
    )

    mock_stripe = MagicMock()

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409
    assert b"retry shortly" in response.data
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_recovers_open_session_for_stale_attempt():
    stale = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - 300, timezone.utc
    )
    user = make_user(
        stripe_checkout_attempt_id="attempt_stale",
        stripe_checkout_attempt_started_at=stale,
    )

    recovered = make_session(status="open")
    recovered.id = "cs_recovered"
    recovered.url = "https://checkout.stripe.com/c/pay/test-recovered"

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([])
    mock_stripe.return_value.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([
        recovered
    ])

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 303
    assert response.headers["Location"] == recovered.url
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()


def test_subscribe_fails_closed_when_stale_attempt_unrecoverable():
    stale = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - 300, timezone.utc
    )
    user = make_user(
        stripe_checkout_attempt_id="attempt_stale",
        stripe_checkout_attempt_started_at=stale,
    )

    mock_stripe = MagicMock()
    mock_stripe.return_value.v1.subscriptions.list.return_value.auto_paging_iter.return_value = iter([])
    mock_stripe.return_value.v1.checkout.sessions.list.return_value.auto_paging_iter.return_value = iter([])

    client, patches = subscribe_client(user, mock_stripe)
    try:
        response = client.post("/subscribe")
    finally:
        for p in patches:
            p.stop()
        client.__exit__(None, None, None)

    assert response.status_code == 409
    assert b"contact support" in response.data
    mock_stripe.return_value.v1.checkout.sessions.create.assert_not_called()
