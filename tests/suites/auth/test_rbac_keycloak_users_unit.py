"""
Unit tests for ``rbac_keycloak_users`` realm-user provisioning (issue #1229).

RHBK v26 regression guards for the Keycloak Admin API helper. Designed to
run with no cluster (``requests`` is fully mocked): it is replaced at the
``rbac_keycloak_users.requests`` module attribute with a scripted fake, so
the full Admin API call sequence (policy profile GET/PUT, user POST/PUT,
reset-password, verify GET) is both controlled and inspectable. A clusterless
run has not itself been exercised — all runs so far hit the lab via the
autouse session fixtures.
"""

from __future__ import annotations

import json

import pytest

import rbac_keycloak_users
from rbac_keycloak_users import ensure_realm_user_with_password


BASE = "https://keycloak.test.example.com"
REALM = "cost-management"
ADMIN_TOKEN = "test-admin-token"
USER_ID = "11111111-2222-3333-4444-555555555555"

PROFILE_URL = f"{BASE}/admin/realms/{REALM}/users/profile"
USERS_URL = f"{BASE}/admin/realms/{REALM}/users"
USER_URL = f"{USERS_URL}/{USER_ID}"
RESET_PW_URL = f"{USER_URL}/reset-password"


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        if text:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data)
        else:
            self.text = ""

    def json(self):
        if self._json_data is None:
            raise ValueError("no JSON body scripted for this response")
        return self._json_data


class FakeKeycloakAdmin:
    """Fake ``requests`` module dispatching scripted responses per (method, URL).

    Responses queue per key: repeated calls to the same endpoint pop scripted
    responses in order. A call without a scripted response raises, so tests
    fail on any unexpected Admin API traffic (e.g. an unconditional profile
    PUT when the policy is already ``ADMIN_EDIT``).
    """

    def __init__(self):
        self._scripted: dict = {}
        self.calls: list = []  # (method, url, json body or None), in call order

    def add(self, method, url, *responses):
        self._scripted.setdefault((method, url), []).extend(responses)

    def _dispatch(self, method, url, body=None):
        self.calls.append((method, url, body))
        queue = self._scripted.get((method, url))
        if not queue:
            raise AssertionError(
                f"unexpected {method} {url}; calls so far: {self.calls!r}"
            )
        return queue.pop(0)

    def get(self, url, **kwargs):
        return self._dispatch("GET", url)

    def post(self, url, **kwargs):
        return self._dispatch("POST", url, kwargs.get("json"))

    def put(self, url, **kwargs):
        return self._dispatch("PUT", url, kwargs.get("json"))

    def index_of(self, method, url) -> int:
        for i, (m, u, _body) in enumerate(self.calls):
            if (m, u) == (method, url):
                return i
        raise AssertionError(f"no {method} {url} call recorded; calls: {self.calls!r}")

    def body_for(self, method, url):
        for m, u, body in self.calls:
            if (m, u) == (method, url):
                return body
        raise AssertionError(f"no {method} {url} call recorded; calls: {self.calls!r}")


@pytest.fixture
def fake_keycloak(monkeypatch):
    """Install the scripted fake as ``rbac_keycloak_users.requests``."""
    fake = FakeKeycloakAdmin()
    monkeypatch.setattr(rbac_keycloak_users, "requests", fake)
    return fake


def _user_rep(attributes=None, names=True):
    """Keycloak user representation as the verify GET returns it."""
    rep = {
        "id": USER_ID,
        "username": "alice",
        "enabled": True,
        "email": "alice@rbac-gateway.test",
    }
    if names:
        rep["firstName"] = "Alice"
        rep["lastName"] = "User"
    if attributes is None:
        attributes = {"org_id": ["1234567"], "account_number": ["7890123"]}
    rep["attributes"] = attributes
    return rep


def _script_profile(fake, policy="ADMIN_EDIT"):
    """Script the users/profile policy GET (PUT only needed when not ADMIN_EDIT)."""
    profile = {"attributes": [{"name": "username"}]}
    if policy is not None:
        profile["unmanagedAttributePolicy"] = policy
    fake.add("GET", PROFILE_URL, FakeResponse(200, profile))


def _call(username="alice", org_id="1234567", account_number="7890123"):
    ensure_realm_user_with_password(
        keycloak_base_url=BASE,
        realm=REALM,
        admin_token=ADMIN_TOKEN,
        username=username,
        password="s3cret-password!",
        org_id=org_id,
        account_number=account_number,
        email=f"{username}@rbac-gateway.test",
    )


@pytest.mark.auth
@pytest.mark.component
class TestEnsureRealmUserWithPassword:
    """RHBK v26-safe provisioning of realm users (issue #1229)."""

    def test_silent_attribute_drop_raises(self, fake_keycloak):
        """POST succeeds (201) but the verify GET shows org_id dropped ⇒ RuntimeError.

        RHBK v26 silently drops unmanaged attributes on write while still
        returning 2xx — the helper must catch this by reading the user back.
        """
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, []))
        fake_keycloak.add("POST", USERS_URL, FakeResponse(201))
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        # Keycloak accepted the write but org_id vanished (unmanaged attr drop).
        fake_keycloak.add(
            "GET", USER_URL, FakeResponse(200, _user_rep(attributes={"account_number": ["7890123"]}))
        )

        with pytest.raises(RuntimeError, match="org_id"):
            _call()

    def test_payload_includes_names(self, fake_keycloak):
        """Create (POST) and update (PUT) bodies carry non-empty firstName/lastName."""
        # Create path
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, []))
        fake_keycloak.add("POST", USERS_URL, FakeResponse(201))
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        fake_keycloak.add("GET", USER_URL, FakeResponse(200, _user_rep()))
        _call(username="alice")

        post_body = fake_keycloak.body_for("POST", USERS_URL)
        assert post_body.get("firstName") == "Alice", (
            f"POST body firstName missing/wrong: {post_body!r}"
        )
        assert post_body.get("lastName") == "User", (
            f"POST body lastName missing/wrong: {post_body!r}"
        )

        # Update path (existing user)
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", USER_URL, FakeResponse(204))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        fake_keycloak.add("GET", USER_URL, FakeResponse(200, _user_rep()))
        _call(username="nobody-unassigned")

        put_body = fake_keycloak.body_for("PUT", USER_URL)
        assert put_body.get("firstName") == "Nobody-unassigned", (
            f"PUT body firstName missing/wrong: {put_body!r}"
        )
        assert put_body.get("lastName") == "User", (
            f"PUT body lastName missing/wrong: {put_body!r}"
        )

    def test_policy_ensured_before_user_creation(self, fake_keycloak):
        """Profile without ADMIN_EDIT ⇒ profile PUT (policy set) precedes the user POST."""
        # Policy absent: RHBK default is to reject unmanaged attributes.
        _script_profile(fake_keycloak, policy=None)
        fake_keycloak.add("PUT", PROFILE_URL, FakeResponse(204))
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, []))
        fake_keycloak.add("POST", USERS_URL, FakeResponse(201))
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        fake_keycloak.add("GET", USER_URL, FakeResponse(200, _user_rep()))

        _call()

        profile_put = fake_keycloak.body_for("PUT", PROFILE_URL)
        assert profile_put.get("unmanagedAttributePolicy") == "ADMIN_EDIT", (
            f"profile PUT must set unmanagedAttributePolicy=ADMIN_EDIT: {profile_put!r}"
        )
        # GET-modify-PUT: the rest of the profile must survive.
        assert profile_put.get("attributes") == [{"name": "username"}], (
            f"profile PUT must preserve existing profile fields: {profile_put!r}"
        )

        put_idx = fake_keycloak.index_of("PUT", PROFILE_URL)
        post_idx = fake_keycloak.index_of("POST", USERS_URL)
        assert put_idx < post_idx, (
            "ADMIN_EDIT profile PUT must be issued before the user POST "
            f"(profile PUT at call {put_idx}, user POST at call {post_idx})"
        )

    def test_org_id_never_org_prefixed(self, fake_keycloak):
        """A caller-supplied 'org'-prefixed org_id is written bare (orgorg bug guard).

        Koku prepends ``org`` to the JWT ``org_id`` claim to form the tenant
        schema: ``org1234567`` would become ``orgorg1234567`` and break
        source/manifest matching. The choke point must never write a
        prefixed value.
        """
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, []))
        fake_keycloak.add("POST", USERS_URL, FakeResponse(201))
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        fake_keycloak.add("GET", USER_URL, FakeResponse(200, _user_rep()))

        _call(org_id="org1234567")

        post_body = fake_keycloak.body_for("POST", USERS_URL)
        assert post_body["attributes"]["org_id"] == ["1234567"], (
            "org_id must be written bare (Koku prepends 'org' to form the "
            f"tenant schema); got {post_body['attributes']['org_id']!r}"
        )

        # Read-back guard: a stored prefixed org_id also fails verification.
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID}]))
        fake_keycloak.add("PUT", USER_URL, FakeResponse(204))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        fake_keycloak.add(
            "GET",
            USER_URL,
            FakeResponse(
                200,
                _user_rep(attributes={"org_id": ["org1234567"], "account_number": ["7890123"]}),
            ),
        )

        with pytest.raises(RuntimeError, match="org_id"):
            _call()

    def test_update_path_verifies(self, fake_keycloak):
        """Existing user (PUT path) is also verified by a GET after reset-password."""
        _script_profile(fake_keycloak)
        fake_keycloak.add("GET", USERS_URL, FakeResponse(200, [{"id": USER_ID, "username": "bob"}]))
        fake_keycloak.add("PUT", USER_URL, FakeResponse(204))
        fake_keycloak.add("PUT", RESET_PW_URL, FakeResponse(204))
        # account_number silently dropped on the update path.
        fake_keycloak.add(
            "GET", USER_URL, FakeResponse(200, _user_rep(attributes={"org_id": ["1234567"]}))
        )

        with pytest.raises(RuntimeError, match="account_number"):
            _call(username="bob")
