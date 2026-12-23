from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import jwt
import pytest
from starlette.requests import Request

import api.auth as api_auth
from api.dependencies import get_current_user
from core.config import settings
from core.exceptions import APIException
from core.security import ALGORITHM, create_access_token, verify_access_token
from db.models import User


def _get_set_cookie_header(response, cookie_name: str) -> str | None:
    """Find the Set-Cookie header matching a specific cookie name."""
    prefix = f"{cookie_name}="
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


def _make_request(cookie_value: str | None = None) -> Request:
    """Build a minimal Starlette Request for unit-testing get_current_user."""
    headers = []
    if cookie_value is not None:
        headers.append(
            (b"cookie", f"cms_access_token={cookie_value}".encode("ascii"))
        )

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/protected-check",
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# 1. Internal JWT Security (core/security.py)
# ---------------------------------------------------------------------------

def test_jwt_create_and_verify_round_trip():
    user_id = uuid4()
    token = create_access_token({"sub": str(user_id)})

    decoded_user_id = verify_access_token(token)
    assert isinstance(decoded_user_id, UUID)
    assert decoded_user_id == user_id


def test_jwt_create_rejects_short_secret(monkeypatch):
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "too-short")

    with pytest.raises(APIException) as exc_info:
        create_access_token({"sub": str(uuid4())})

    assert exc_info.value.status_code == 500


def test_jwt_create_rejects_missing_subject():
    with pytest.raises(APIException) as exc_info:
        create_access_token({})

    assert exc_info.value.status_code == 500


def test_jwt_verify_rejects_expired_token():
    now = datetime.now(timezone.utc)
    expired_token = jwt.encode(
        {
            "sub": str(uuid4()),
            "iat": now - timedelta(hours=2),
            "exp": now - timedelta(hours=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=ALGORITHM,
    )

    with pytest.raises(APIException) as exc_info:
        verify_access_token(expired_token)

    assert exc_info.value.status_code == 401


def test_jwt_verify_rejects_invalid_signature():
    now = datetime.now(timezone.utc)
    forged_token = jwt.encode(
        {
            "sub": str(uuid4()),
            "iat": now,
            "exp": now + timedelta(hours=1),
        },
        "a-completely-different-secret-key-at-least-32-bytes",
        algorithm=ALGORITHM,
    )

    with pytest.raises(APIException) as exc_info:
        verify_access_token(forged_token)

    assert exc_info.value.status_code == 401


def test_jwt_verify_rejects_missing_required_claims():
    now = datetime.now(timezone.utc)
    missing_iat_token = jwt.encode(
        {
            "sub": str(uuid4()),
            "exp": now + timedelta(hours=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=ALGORITHM,
    )

    with pytest.raises(APIException) as exc_info:
        verify_access_token(missing_iat_token)

    assert exc_info.value.status_code == 401


def test_jwt_verify_rejects_non_uuid_subject():
    token = create_access_token({"sub": "not-a-valid-uuid"})

    with pytest.raises(APIException) as exc_info:
        verify_access_token(token)

    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# 2. OAuth Login Endpoint (GET /api/v1/auth/login)
# ---------------------------------------------------------------------------

def test_login_redirects_to_spotify_and_sets_state_cookie(client):
    response = client.get("/api/v1/auth/login", follow_redirects=False)

    assert response.status_code == 302

    location = response.headers["location"]
    parsed = urlparse(location)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "accounts.spotify.com"
    assert parsed.path == "/authorize"
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [api_auth.REDIRECT_URI]
    assert query["show_dialog"] == ["true"]
    assert "state" in query and len(query["state"][0]) >= 16

    state_cookie_header = _get_set_cookie_header(response, "spotify_auth_state")
    assert state_cookie_header is not None
    assert f"spotify_auth_state={query['state'][0]}" in state_cookie_header
    assert "httponly" in state_cookie_header.lower()
    assert "samesite=lax" in state_cookie_header.lower()
    assert "path=/api/v1/auth" in state_cookie_header.lower()
    assert "max-age=600" in state_cookie_header.lower()


# ---------------------------------------------------------------------------
# 3. OAuth Callback Endpoint (GET /api/v1/auth/callback)
# ---------------------------------------------------------------------------

def test_callback_rejects_missing_state_query_param(client):
    response = client.get("/api/v1/auth/callback", params={"code": "abc"})

    assert response.status_code == 400
    assert response.json()["error"] is True
    cleared = _get_set_cookie_header(response, "spotify_auth_state")
    assert cleared is not None and "max-age=0" in cleared.lower()


def test_callback_rejects_missing_state_cookie(client):
    response = client.get(
        "/api/v1/auth/callback",
        params={"code": "abc", "state": "some-state"},
    )

    assert response.status_code == 401
    assert response.json()["error"] is True


def test_callback_rejects_mismatched_state_before_calling_spotify(
    client, monkeypatch
):
    mock_exchange = AsyncMock()
    monkeypatch.setattr(
        api_auth.spotify_client, "exchange_code_for_token", mock_exchange
    )

    client.cookies.set("spotify_auth_state", "expected-state-value")
    response = client.get(
        "/api/v1/auth/callback",
        params={"code": "abc", "state": "tampered-state-value"},
    )

    assert response.status_code == 403
    assert response.json()["error"] is True
    mock_exchange.assert_not_awaited()
    cleared = _get_set_cookie_header(response, "spotify_auth_state")
    assert cleared is not None and "max-age=0" in cleared.lower()


def test_callback_handles_user_authorization_denial(client, monkeypatch):
    mock_exchange = AsyncMock()
    monkeypatch.setattr(
        api_auth.spotify_client, "exchange_code_for_token", mock_exchange
    )

    client.cookies.set("spotify_auth_state", "valid-state")
    response = client.get(
        "/api/v1/auth/callback",
        params={"error": "access_denied", "state": "valid-state"},
    )

    assert response.status_code == 403
    assert response.json()["error"] is True
    mock_exchange.assert_not_awaited()


def test_callback_rejects_missing_code_with_valid_state(client):
    client.cookies.set("spotify_auth_state", "valid-state")
    response = client.get(
        "/api/v1/auth/callback",
        params={"state": "valid-state"},
    )

    assert response.status_code == 400
    assert response.json()["error"] is True


def test_callback_creates_user_issues_jwt_and_never_exposes_spotify_tokens(
    client, db_session, monkeypatch
):
    secret_access_token = "sp-access-secret-do-not-leak"
    secret_refresh_token = "sp-refresh-secret-do-not-leak"

    mock_exchange = AsyncMock(
        return_value={
            "access_token": secret_access_token,
            "refresh_token": secret_refresh_token,
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    mock_profile = AsyncMock(return_value={"id": "spotify_user_001"})

    monkeypatch.setattr(
        api_auth.spotify_client, "exchange_code_for_token", mock_exchange
    )
    monkeypatch.setattr(
        api_auth.spotify_client, "get_user_profile", mock_profile
    )

    # Full handoff: start at /login so TestClient stores the scoped state cookie.
    login_response = client.get("/api/v1/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login_response.headers["location"]).query)["state"][0]

    callback_response = client.get(
        "/api/v1/auth/callback",
        params={"code": "valid-auth-code", "state": state},
    )

    assert callback_response.status_code == 200
    body = callback_response.json()
    assert body["status"] == "success"

    # Verify Spotify tokens never leak in body or headers.
    raw_headers = " ".join(callback_response.headers.values())
    assert secret_access_token not in callback_response.text
    assert secret_refresh_token not in callback_response.text
    assert secret_access_token not in raw_headers
    assert secret_refresh_token not in raw_headers

    # Verify user row persisted in PostgreSQL.
    db_session.expire_all()
    user = db_session.query(User).filter(User.spotify_id == "spotify_user_001").first()
    assert user is not None
    assert body["internal_user_id"] == str(user.id)

    # Verify state cookie cleared and JWT cookie issued with security flags.
    cleared_state = _get_set_cookie_header(callback_response, "spotify_auth_state")
    assert cleared_state is not None and "max-age=0" in cleared_state.lower()

    jwt_cookie_header = _get_set_cookie_header(callback_response, "cms_access_token")
    assert jwt_cookie_header is not None
    assert "httponly" in jwt_cookie_header.lower()
    assert "samesite=lax" in jwt_cookie_header.lower()
    assert "path=/" in jwt_cookie_header.lower()
    assert "max-age=86400" in jwt_cookie_header.lower()

    issued_jwt = callback_response.cookies.get("cms_access_token")
    assert issued_jwt is not None
    assert verify_access_token(issued_jwt) == user.id


def test_callback_reuses_existing_user_without_duplicating(
    client, db_session, monkeypatch
):
    existing_user = User(spotify_id="spotify_returning_user")
    db_session.add(existing_user)
    db_session.commit()
    db_session.refresh(existing_user)

    monkeypatch.setattr(
        api_auth.spotify_client,
        "exchange_code_for_token",
        AsyncMock(return_value={"access_token": "sp-token"}),
    )
    monkeypatch.setattr(
        api_auth.spotify_client,
        "get_user_profile",
        AsyncMock(return_value={"id": "spotify_returning_user"}),
    )

    client.cookies.set("spotify_auth_state", "returning-state")
    response = client.get(
        "/api/v1/auth/callback",
        params={"code": "returning-code", "state": "returning-state"},
    )

    assert response.status_code == 200
    assert response.json()["internal_user_id"] == str(existing_user.id)

    db_session.expire_all()
    count = (
        db_session.query(User)
        .filter(User.spotify_id == "spotify_returning_user")
        .count()
    )
    assert count == 1


def test_callback_propagates_upstream_spotify_failure(
    client, db_session, monkeypatch
):
    monkeypatch.setattr(
        api_auth.spotify_client,
        "exchange_code_for_token",
        AsyncMock(side_effect=APIException("Spotify timed out.", status_code=504)),
    )

    client.cookies.set("spotify_auth_state", "timeout-state")
    response = client.get(
        "/api/v1/auth/callback",
        params={"code": "some-code", "state": "timeout-state"},
    )

    assert response.status_code == 504
    assert response.json()["error"] is True
    assert db_session.query(User).count() == 0
    cleared_state = _get_set_cookie_header(response, "spotify_auth_state")
    assert cleared_state is not None and "max-age=0" in cleared_state.lower()


# ---------------------------------------------------------------------------
# 4. Authenticated User Dependency (api/dependencies.py)
# ---------------------------------------------------------------------------

def test_get_current_user_returns_authenticated_user(db_session):
    user = User(spotify_id="spotify_dep_user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    token = create_access_token({"sub": str(user.id)})
    request = _make_request(cookie_value=token)

    authenticated = get_current_user(request=request, db=db_session)
    assert authenticated.id == user.id
    assert authenticated.spotify_id == "spotify_dep_user"


def test_get_current_user_rejects_missing_cookie(db_session):
    request = _make_request(cookie_value=None)

    with pytest.raises(APIException) as exc_info:
        get_current_user(request=request, db=db_session)

    assert exc_info.value.status_code == 401


def test_get_current_user_rejects_invalid_jwt_cookie(db_session):
    request = _make_request(cookie_value="invalid.jwt.value")

    with pytest.raises(APIException) as exc_info:
        get_current_user(request=request, db=db_session)

    assert exc_info.value.status_code == 401


def test_get_current_user_rejects_nonexistent_user(db_session):
    orphan_token = create_access_token({"sub": str(uuid4())})
    request = _make_request(cookie_value=orphan_token)

    with pytest.raises(APIException) as exc_info:
        get_current_user(request=request, db=db_session)

    assert exc_info.value.status_code == 401