"""Read-only BI credentials: issue, list, authenticate, expire and revoke.

Authenticating a real request needs a real ClickHouse -- `CoverageView` runs a
`TenantQuery` -- so this borrows the throwaway-database harness
`test_analytics_clickhouse.py` and `test_role_sweep.py` already use, rather
than mocking the one thing a mock would give false confidence about.
"""

from __future__ import annotations

from datetime import timedelta

import clickhouse_connect
import pytest
from django.conf import settings
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import POSITIVE_TTL, ReadApiKeyAuthentication
from accounts.models import ReadApiKey, Role
from analytics import guard
from tests import test_analytics_clickhouse as harness

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    """Point the guarded ClickHouse reader at this test's throwaway database.

    Empty is enough: `CoverageView` only needs the table to exist, not to hold
    rows -- this test is about who may reach it, not what it reports.
    """
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


@pytest.fixture
def owner(store, make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    return user


@pytest.fixture
def admin_member(store, make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    return user


@pytest.fixture
def plain_member(store, make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


@pytest.fixture
def owner_key(tenant_a, owner):
    """A key issued directly through the model, for the `authenticate()` unit
    tests below that have no reason to go through HTTP to get one."""
    return ReadApiKey.issue(tenant_a, "Direct", created_by=owner)


API_KEYS_URL = "/api/v1/orgs/acme/settings/api-keys"
COVERAGE_URL = "/api/v1/orgs/acme/coverage"


def test_the_raw_key_is_shown_once_and_never_again(client, tenant_a, owner):
    client.force_login(owner)

    created = client.post(API_KEYS_URL, {"label": "Metabase"}, content_type="application/json")
    assert created.status_code == 201
    body = created.json()
    assert body["raw"].startswith(ReadApiKey.PREFIX)
    assert "key_hash" not in body["key"]

    listed = client.get(API_KEYS_URL).json()
    assert len(listed["keys"]) == 1
    assert listed["keys"][0]["label"] == "Metabase"
    assert "raw" not in listed["keys"][0]
    assert "key_hash" not in listed["keys"][0]
    assert body["raw"] not in str(listed)


def test_the_raw_key_authenticates_a_read_request(client, tenant_a, owner):
    client.force_login(owner)
    raw = client.post(API_KEYS_URL, {"label": "Metabase"}, content_type="application/json").json()[
        "raw"
    ]
    # The test client still carries owner's session cookie -- without logging
    # out, SessionAuthentication (tried first) would authenticate the request
    # on its own, and the Bearer header below would never be consulted at
    # all, making this pass for a reason that has nothing to do with the key.
    client.logout()

    response = client.get(COVERAGE_URL, headers={"Authorization": f"Bearer {raw}"})

    assert response.status_code == 200


def test_revoking_bites_on_the_very_next_request(client, tenant_a, owner):
    client.force_login(owner)
    created = client.post(
        API_KEYS_URL, {"label": "Metabase"}, content_type="application/json"
    ).json()
    raw = created["raw"]
    key_id = created["key"]["id"]
    auth_header = {"Authorization": f"Bearer {raw}"}
    client.logout()

    # Populate the positive cache before revoking, so a pass here proves the
    # revoke evicted it -- not merely that the key had never been cached.
    assert client.get(COVERAGE_URL, headers=auth_header).status_code == 200

    client.force_login(owner)
    revoked = client.delete(f"{API_KEYS_URL}/{key_id}")
    assert revoked.status_code == 204
    client.logout()

    response = client.get(COVERAGE_URL, headers=auth_header)
    # Not a clean 401: `REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]` (out
    # of this plan's scope) lists SessionAuthentication first, and DRF's
    # `APIView.handle_exception` always asks *that* authenticator for a
    # WWW-Authenticate challenge regardless of which one actually failed --
    # SessionAuthentication has none, so DRF coerces the response to 403.
    # `test_focus.py`, `test_policy_settings.py` and `test_tenant_isolation.py`
    # already accept this ambiguity the same way. What actually matters -- the
    # key stops authenticating on this exact request, no window -- is what
    # this asserts; `test_a_revoked_key_fails_authenticate_directly` below
    # pins the precise `AuthenticationFailed` this ambiguity is hiding.
    assert response.status_code in (401, 403)


def test_an_expired_key_is_rejected(client, tenant_a, owner):
    client.force_login(owner)
    raw = client.post(
        API_KEYS_URL, {"label": "Metabase", "expires_in_days": 1}, content_type="application/json"
    ).json()["raw"]
    client.logout()

    # Backdate it directly -- issuing an already-expired key is not a shape
    # the API offers, but an old one that has since expired is exactly the
    # case this test needs.
    ReadApiKey.objects.filter(tenant=tenant_a).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    response = client.get(COVERAGE_URL, headers={"Authorization": f"Bearer {raw}"})

    # See the comment in test_revoking_bites_on_the_very_next_request for why
    # this is not a clean 401.
    assert response.status_code in (401, 403)


def _authenticate(raw: str):
    """Call `ReadApiKeyAuthentication` directly, bypassing the view and DRF's
    exception-handling layer -- which is what actually decides 401 vs. 403,
    not this authenticator. This is the precise assertion on the code Step 3
    of the plan changed; the HTTP-level tests above are the integration check
    that the whole stack still denies the request one way or another."""
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {raw}")
    return ReadApiKeyAuthentication().authenticate(request)


def test_a_revoked_key_fails_authenticate_directly(tenant_a, owner_key):
    key, raw = owner_key
    key.revoke()

    with pytest.raises(AuthenticationFailed):
        _authenticate(raw)


def test_an_expired_key_fails_authenticate_directly(tenant_a, owner_key):
    key, raw = owner_key
    ReadApiKey.objects.filter(pk=key.pk).update(expires_at=timezone.now() - timedelta(seconds=1))

    with pytest.raises(AuthenticationFailed):
        _authenticate(raw)


def test_the_cached_ttl_never_outlives_the_keys_own_expiry(client, tenant_a, owner, monkeypatch):
    """A key that expires sooner than POSITIVE_TTL must not be cached past its
    own expiry -- otherwise a short-lived key would keep authenticating for up
    to POSITIVE_TTL after the row says it should not.

    The cache backend in front of this project (Django's built-in Redis
    backend) has no portable way to read a key's remaining TTL back out, so
    this asserts on the `ttl` argument `authenticate()` actually passed to
    `cache.set` rather than on backend state.
    """
    from accounts import authentication

    client.force_login(owner)
    raw = client.post(
        API_KEYS_URL,
        {"label": "Contractor", "expires_in_days": 1},
        content_type="application/json",
    ).json()["raw"]
    client.logout()
    # Backdated to expire sooner than POSITIVE_TTL (60s) -- the interesting
    # branch of the bound is `min`, which a same-day expiry would never
    # exercise (POSITIVE_TTL is always the smaller side there).
    ReadApiKey.objects.filter(tenant=tenant_a).update(
        expires_at=timezone.now() + timedelta(seconds=30)
    )

    calls: list[int] = []
    original_set = authentication.cache.set

    def recording_set(key, value, ttl=None):
        if value is not False:  # the negative-cache call has no ttl to check
            calls.append(ttl)
        return original_set(key, value, ttl)

    monkeypatch.setattr(authentication.cache, "set", recording_set)

    response = client.get(COVERAGE_URL, headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 200

    assert calls, "authenticate() never reached the DB lookup -- was it cached already?"
    # Backdated to 30s left, POSITIVE_TTL is 60s -- the key's own expiry is
    # the smaller bound here, which is the branch that regresses silently if
    # someone simplifies the `min()` back to a bare `cache.set(..., POSITIVE_TTL)`.
    assert calls[0] <= POSITIVE_TTL
    remaining = (
        ReadApiKey.objects.get(tenant=tenant_a).expires_at - timezone.now()
    ).total_seconds()
    assert calls[0] == pytest.approx(min(POSITIVE_TTL, remaining), abs=2)


def test_an_admin_cannot_issue_a_key(client, tenant_a, admin_member):
    client.force_login(admin_member)

    response = client.post(API_KEYS_URL, {"label": "Metabase"}, content_type="application/json")

    assert response.status_code == 403


def test_a_member_cannot_list_keys(client, tenant_a, plain_member):
    client.force_login(plain_member)

    assert client.get(API_KEYS_URL).status_code == 403


def test_foreign_tenant_gets_404(client, tenant_a, tenant_b, user_b, owner):
    client.force_login(owner)
    key_id = client.post(
        API_KEYS_URL, {"label": "Metabase"}, content_type="application/json"
    ).json()["key"]["id"]

    client.force_login(user_b)
    assert client.get(API_KEYS_URL).status_code == 404
    created = client.post(API_KEYS_URL, {"label": "x"}, content_type="application/json")
    assert created.status_code == 404
    assert client.delete(f"{API_KEYS_URL}/{key_id}").status_code == 404


def test_the_feature_flag_hides_the_whole_surface(client, tenant_a, owner, settings):
    settings.TOKENOMICS_FEATURES = {**settings.TOKENOMICS_FEATURES, "organizations:api-keys": False}
    client.force_login(owner)

    assert client.get(API_KEYS_URL).status_code == 404
    created = client.post(API_KEYS_URL, {"label": "x"}, content_type="application/json")
    assert created.status_code == 404
