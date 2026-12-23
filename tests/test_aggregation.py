import asyncio
import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

import api.playlists as api_playlists
import services.spotify_client as spotify_client_module
from core.config import settings
from core.exceptions import APIException
from db.models import MultimediaAsset, Playlist, User
from services.spotify_client import SpotifyOAuthClient


VALID_PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"
VALID_PLAYLIST_URI = f"spotify:playlist:{VALID_PLAYLIST_ID}"

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _make_spotify_client(monkeypatch: pytest.MonkeyPatch) -> SpotifyOAuthClient:
    """Create a SpotifyOAuthClient using deterministic test credentials."""
    monkeypatch.setattr(settings, "SPOTIFY_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(settings, "SPOTIFY_CLIENT_SECRET", "test-client-secret")
    return SpotifyOAuthClient(
        redirect_uri="http://127.0.0.1:8000/api/v1/auth/callback"
    )


def _patch_spotify_http(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route httpx.AsyncClient calls inside spotify_client through MockTransport."""
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(spotify_client_module.httpx, "AsyncClient", client_factory)


# ---------------------------------------------------------------------------
# 1. SpotifyOAuthClient Unit Tests (Client Credentials & Playlist Metadata)
# ---------------------------------------------------------------------------

def test_client_credentials_token_sends_basic_auth_and_returns_token(monkeypatch):
    client = _make_spotify_client(monkeypatch)
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"access_token": "app-token-123"})

    _patch_spotify_http(monkeypatch, handler)

    token = asyncio.run(client.get_client_credentials_token())

    expected_basic = base64.b64encode(
        b"test-client-id:test-client-secret"
    ).decode("ascii")

    assert token == "app-token-123"
    assert captured["method"] == "POST"
    assert captured["url"] == SpotifyOAuthClient.TOKEN_URL
    assert captured["auth"] == f"Basic {expected_basic}"
    assert captured["body"] == "grant_type=client_credentials"


def test_client_credentials_maps_non_200_to_502(monkeypatch):
    client = _make_spotify_client(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.get_client_credentials_token())

    assert exc_info.value.status_code == 502


def test_client_credentials_maps_timeout_to_504(monkeypatch):
    client = _make_spotify_client(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Spotify token endpoint timed out")

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.get_client_credentials_token())

    assert exc_info.value.status_code == 504


def test_client_credentials_maps_missing_token_to_502(monkeypatch):
    client = _make_spotify_client(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "Bearer"})

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.get_client_credentials_token())

    assert exc_info.value.status_code == 502


def test_fetch_playlist_metadata_success_and_fields_filter(monkeypatch):
    client = _make_spotify_client(monkeypatch)
    monkeypatch.setattr(
        client,
        "get_client_credentials_token",
        AsyncMock(return_value="app-token-xyz"),
    )
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "name": "Today's Top Hits",
                "description": None,
                "external_urls": {
                    "spotify": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}"
                },
            },
        )

    _patch_spotify_http(monkeypatch, handler)

    metadata = asyncio.run(client.fetch_playlist_metadata(VALID_PLAYLIST_URI))

    assert captured["auth"] == "Bearer app-token-xyz"
    assert f"/v1/playlists/{VALID_PLAYLIST_ID}" in captured["url"]
    assert "fields=name%2Cdescription%2Cexternal_urls.spotify" in captured["url"]
    assert metadata == {
        "name": "Today's Top Hits",
        "description": None,
        "external_url": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}",
    }


def test_fetch_playlist_metadata_rejects_invalid_uri_before_network(monkeypatch):
    client = _make_spotify_client(monkeypatch)
    mock_token = AsyncMock()
    monkeypatch.setattr(client, "get_client_credentials_token", mock_token)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.fetch_playlist_metadata("spotify:album:12345"))

    assert exc_info.value.status_code == 400
    mock_token.assert_not_awaited()


@pytest.mark.parametrize(
    ("upstream_status", "expected_status"),
    [
        (404, 404),
        (403, 403),
        (429, 503),
        (500, 502),
    ],
)
def test_fetch_playlist_metadata_maps_upstream_status_codes(
    monkeypatch, upstream_status: int, expected_status: int
):
    client = _make_spotify_client(monkeypatch)
    monkeypatch.setattr(
        client,
        "get_client_credentials_token",
        AsyncMock(return_value="app-token-xyz"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(upstream_status, json={"error": {"status": upstream_status}})

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.fetch_playlist_metadata(VALID_PLAYLIST_URI))

    assert exc_info.value.status_code == expected_status


def test_fetch_playlist_metadata_maps_incomplete_payload_to_502(monkeypatch):
    client = _make_spotify_client(monkeypatch)
    monkeypatch.setattr(
        client,
        "get_client_credentials_token",
        AsyncMock(return_value="app-token-xyz"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"name": "Missing URL Playlist"})

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.fetch_playlist_metadata(VALID_PLAYLIST_URI))

    assert exc_info.value.status_code == 502


@pytest.mark.parametrize(
    ("raised_error", "expected_status"),
    [
        (httpx.ReadTimeout("timed out"), 504),
        (httpx.ConnectError("network unreachable"), 502),
    ],
)
def test_fetch_playlist_metadata_maps_timeout_and_network_error(
    monkeypatch, raised_error: Exception, expected_status: int
):
    client = _make_spotify_client(monkeypatch)
    monkeypatch.setattr(
        client,
        "get_client_credentials_token",
        AsyncMock(return_value="app-token-xyz"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise raised_error

    _patch_spotify_http(monkeypatch, handler)

    with pytest.raises(APIException) as exc_info:
        asyncio.run(client.fetch_playlist_metadata(VALID_PLAYLIST_URI))

    assert exc_info.value.status_code == expected_status


# ---------------------------------------------------------------------------
# 2. Unified Aggregation Endpoint (GET /api/v1/playlists/{spotify_uri})
# ---------------------------------------------------------------------------

def test_aggregation_rejects_invalid_uri_without_calling_spotify(client, monkeypatch):
    mock_fetch = AsyncMock()
    monkeypatch.setattr(
        api_playlists.spotify_client, "fetch_playlist_metadata", mock_fetch
    )

    response = client.get("/api/v1/playlists/spotify:track:invalid123")

    assert response.status_code == 400
    assert response.json()["error"] is True
    mock_fetch.assert_not_awaited()


def test_aggregation_public_unregistered_playlist_returns_empty_cms_assets(
    client, monkeypatch
):
    monkeypatch.setattr(
        api_playlists.spotify_client,
        "fetch_playlist_metadata",
        AsyncMock(
            return_value={
                "name": "Unregistered Public Playlist",
                "description": None,
                "external_url": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}",
            }
        ),
    )

    # No session cookies set: confirms public read access.
    response = client.get(f"/api/v1/playlists/{VALID_PLAYLIST_URI}")

    assert response.status_code == 200
    assert response.json() == {
        "spotify_uri": VALID_PLAYLIST_URI,
        "spotify_name": "Unregistered Public Playlist",
        "spotify_description": None,
        "spotify_external_url": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}",
        "internal_cms_assets": [],
    }


def test_aggregation_merges_spotify_metadata_with_ordered_cms_assets(
    client, db_session, monkeypatch
):
    owner = User(spotify_id="agg_playlist_owner")
    db_session.add(owner)
    db_session.commit()
    db_session.refresh(owner)

    playlist = Playlist(spotify_uri=VALID_PLAYLIST_URI, owner_id=owner.id)
    db_session.add(playlist)
    db_session.commit()
    db_session.refresh(playlist)

    t_earlier = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    t_later = t_earlier + timedelta(minutes=15)

    # Insert out of chronological order to prove created_at ASC sorting.
    newer_markdown = MultimediaAsset(
        playlist_id=playlist.id,
        asset_type="markdown",
        storage_url="/static/uploads/notes002.md",
        metadata_payload={"markdown_excerpt": "Behind the playlist"},
        created_by=owner.id,
        created_at=t_later,
    )
    older_image = MultimediaAsset(
        playlist_id=playlist.id,
        asset_type="image",
        storage_url="/static/uploads/cover001.png",
        metadata_payload={"alt_text": "Cover artwork", "width": 800, "height": 800},
        created_by=owner.id,
        created_at=t_earlier,
    )
    db_session.add_all([newer_markdown, older_image])
    db_session.commit()
    db_session.refresh(older_image)
    db_session.refresh(newer_markdown)

    monkeypatch.setattr(
        api_playlists.spotify_client,
        "fetch_playlist_metadata",
        AsyncMock(
            return_value={
                "name": "Late Night Lo-Fi",
                "description": "Curated beats with editorial notes",
                "external_url": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}",
            }
        ),
    )

    response = client.get(f"/api/v1/playlists/{VALID_PLAYLIST_URI}")

    assert response.status_code == 200
    body = response.json()
    assert body["spotify_uri"] == VALID_PLAYLIST_URI
    assert body["spotify_name"] == "Late Night Lo-Fi"
    assert body["spotify_description"] == "Curated beats with editorial notes"
    assert (
        body["spotify_external_url"]
        == f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}"
    )

    assets = body["internal_cms_assets"]
    assert len(assets) == 2

    # First item must be the older image asset.
    assert assets[0]["id"] == str(older_image.id)
    assert assets[0]["asset_type"] == "image"
    assert assets[0]["storage_url"] == "/static/uploads/cover001.png"
    assert assets[0]["metadata_payload"]["alt_text"] == "Cover artwork"
    assert assets[0]["metadata_payload"]["width"] == 800
    assert assets[0]["metadata_payload"]["height"] == 800

    # Second item must be the newer markdown asset.
    assert assets[1]["id"] == str(newer_markdown.id)
    assert assets[1]["asset_type"] == "markdown"
    assert assets[1]["storage_url"] == "/static/uploads/notes002.md"
    assert assets[1]["metadata_payload"]["markdown_excerpt"] == "Behind the playlist"


@pytest.mark.parametrize("status_code", [404, 403, 503, 504])
def test_aggregation_propagates_spotify_upstream_errors(
    client, monkeypatch, status_code: int
):
    monkeypatch.setattr(
        api_playlists.spotify_client,
        "fetch_playlist_metadata",
        AsyncMock(side_effect=APIException("Upstream Spotify error.", status_code=status_code)),
    )

    response = client.get(f"/api/v1/playlists/{VALID_PLAYLIST_URI}")

    assert response.status_code == status_code
    assert response.json()["error"] is True


def test_aggregation_returns_503_when_database_fails(client, monkeypatch):
    monkeypatch.setattr(
        api_playlists.spotify_client,
        "fetch_playlist_metadata",
        AsyncMock(
            return_value={
                "name": "Playlist During DB Outage",
                "description": "",
                "external_url": f"https://open.spotify.com/playlist/{VALID_PLAYLIST_ID}",
            }
        ),
    )

    session_state = {"closed": False}

    class FailingSession:
        def query(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("connection lost"))

        def close(self):
            session_state["closed"] = True

    monkeypatch.setattr(api_playlists, "SessionLocal", lambda: FailingSession())

    response = client.get(f"/api/v1/playlists/{VALID_PLAYLIST_URI}")

    assert response.status_code == 503
    assert response.json()["error"] is True
    assert session_state["closed"] is True