import asyncio
import io
import re
from pathlib import Path

import pytest
from fastapi import UploadFile
from PIL import Image
from starlette.datastructures import Headers

import api.playlists as api_playlists
from core.config import settings
from core.exceptions import APIException
from core.security import create_access_token
from db.models import MultimediaAsset, Playlist, PlaylistAccess, User
from services.storage import LocalStorageManager


VALID_PLAYLIST_URI = "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"
VALID_ORIGIN_HEADERS = {"Origin": settings.FRONTEND_ORIGIN}


def _make_image_bytes(image_format: str, size: tuple[int, int] = (16, 16)) -> bytes:
    """Synthesize valid in-memory image bytes using Pillow."""
    image = Image.new("RGB", size, color=(30, 215, 96))
    buffer = io.BytesIO()
    image.save(buffer, format=image_format)
    return buffer.getvalue()


def _make_animated_webp_bytes() -> bytes:
    """Synthesize a 2-frame animated WebP to verify animated-image rejection."""
    frame_1 = Image.new("RGB", (8, 8), color=(255, 0, 0))
    frame_2 = Image.new("RGB", (8, 8), color=(0, 0, 255))
    buffer = io.BytesIO()
    frame_1.save(
        buffer,
        format="WEBP",
        save_all=True,
        append_images=[frame_2],
        duration=100,
    )
    return buffer.getvalue()


def _make_upload_file(
    content: bytes,
    filename: str,
    content_type: str,
    size: int | None = None,
) -> UploadFile:
    """Construct a FastAPI UploadFile with explicit MIME headers."""
    return UploadFile(
        file=io.BytesIO(content),
        filename=filename,
        size=len(content) if size is None else size,
        headers=Headers({"content-type": content_type}),
    )


def _create_user(db_session, spotify_id: str) -> User:
    user = User(spotify_id=spotify_id)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_playlist(
    db_session, owner: User, spotify_uri: str = VALID_PLAYLIST_URI
) -> Playlist:
    playlist = Playlist(spotify_uri=spotify_uri, owner_id=owner.id)
    db_session.add(playlist)
    db_session.commit()
    db_session.refresh(playlist)
    return playlist


def _grant_role(db_session, playlist: Playlist, user: User, role: str) -> PlaylistAccess:
    access = PlaylistAccess(playlist_id=playlist.id, user_id=user.id, role=role)
    db_session.add(access)
    db_session.commit()
    db_session.refresh(access)
    return access


def _authenticate(client, user: User) -> None:
    token = create_access_token({"sub": str(user.id)})
    client.cookies.set("cms_access_token", token)


# ---------------------------------------------------------------------------
# 1. LocalStorageManager Unit Tests (services/storage.py)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("image_format", "content_type", "expected_ext"),
    [
        ("PNG", "image/png", ".png"),
        ("JPEG", "image/jpeg", ".jpg"),
        ("WEBP", "image/webp", ".webp"),
    ],
)
def test_storage_saves_valid_images_with_server_generated_names(
    test_uploads_dir: Path, image_format: str, content_type: str, expected_ext: str
):
    payload = _make_image_bytes(image_format)
    upload = _make_upload_file(
        content=payload,
        filename="../../evil_traversal.exe",
        content_type=content_type,
    )

    relative_url = asyncio.run(
        LocalStorageManager.validate_and_save(file=upload, asset_type="image")
    )

    assert re.fullmatch(
        rf"/static/uploads/[0-9a-f]{{32}}{re.escape(expected_ext)}",
        relative_url,
    )

    saved_files = list(test_uploads_dir.iterdir())
    assert len(saved_files) == 1
    assert saved_files[0].name == Path(relative_url).name
    assert saved_files[0].read_bytes() == payload


def test_storage_saves_valid_utf8_markdown(test_uploads_dir: Path):
    markdown_bytes = "# Liner Notes\n\nCurated tracklist story — café.\n".encode("utf-8")
    upload = _make_upload_file(
        content=markdown_bytes,
        filename="../notes.txt",
        content_type="text/markdown",
    )

    relative_url = asyncio.run(
        LocalStorageManager.validate_and_save(file=upload, asset_type="markdown")
    )

    assert re.fullmatch(r"/static/uploads/[0-9a-f]{32}\.md", relative_url)

    saved_files = list(test_uploads_dir.iterdir())
    assert len(saved_files) == 1
    assert saved_files[0].read_bytes() == markdown_bytes


def test_storage_rejects_image_mime_signature_mismatch(test_uploads_dir: Path):
    png_bytes = _make_image_bytes("PNG")
    upload = _make_upload_file(
        content=png_bytes,
        filename="spoofed.jpg",
        content_type="image/jpeg",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="image")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_corrupted_image_and_cleans_temp_file(test_uploads_dir: Path):
    corrupted_png = b"\x89PNG\r\n\x1a\n" + b"not-valid-png-chunks"
    upload = _make_upload_file(
        content=corrupted_png,
        filename="broken.png",
        content_type="image/png",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="image")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_animated_webp(test_uploads_dir: Path):
    animated_webp = _make_animated_webp_bytes()
    upload = _make_upload_file(
        content=animated_webp,
        filename="animated.webp",
        content_type="image/webp",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="image")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_empty_file(test_uploads_dir: Path):
    upload = _make_upload_file(
        content=b"",
        filename="empty.md",
        content_type="text/markdown",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="markdown")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_invalid_utf8_markdown(test_uploads_dir: Path):
    upload = _make_upload_file(
        content=b"\xff\xfe\xfd-invalid-utf8",
        filename="bad.md",
        content_type="text/markdown",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="markdown")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_null_bytes_in_markdown(test_uploads_dir: Path):
    upload = _make_upload_file(
        content=b"# Title\x00hidden",
        filename="nullbyte.md",
        content_type="text/plain",
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="markdown")
        )

    assert exc_info.value.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_storage_rejects_oversized_file_streaming(test_uploads_dir: Path):
    oversized_bytes = b"a" * (LocalStorageManager.MAX_FILE_SIZE_BYTES + 1)
    # Pass size=None to verify streaming enforcement even if client omits size.
    upload = UploadFile(
        file=io.BytesIO(oversized_bytes),
        filename="huge.md",
        size=None,
        headers=Headers({"content-type": "text/markdown"}),
    )

    with pytest.raises(APIException) as exc_info:
        asyncio.run(
            LocalStorageManager.validate_and_save(file=upload, asset_type="markdown")
        )

    assert exc_info.value.status_code == 413
    assert list(test_uploads_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 2. Upload Endpoint Security, RBAC & Rollback (POST /playlists/{uri}/assets)
# ---------------------------------------------------------------------------

def test_upload_rejects_unauthenticated_request(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "owner_unauth_check")
    _create_playlist(db_session, owner)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Hello", "text/markdown")},
    )

    assert response.status_code == 401
    assert list(test_uploads_dir.iterdir()) == []


def test_upload_rejects_disallowed_or_missing_origin(
    client, db_session, test_uploads_dir
):
    owner = _create_user(db_session, "owner_origin_check")
    _create_playlist(db_session, owner)
    _authenticate(client, owner)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers={"Origin": "https://evil.example.com"},
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Hello", "text/markdown")},
    )

    assert response.status_code == 403
    assert response.json()["error"] is True
    assert list(test_uploads_dir.iterdir()) == []


def test_upload_rejects_invalid_spotify_uri(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "owner_uri_check")
    _authenticate(client, owner)

    response = client.post(
        "/api/v1/playlists/spotify:track:notAPlaylist/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Hello", "text/markdown")},
    )

    assert response.status_code == 400
    assert list(test_uploads_dir.iterdir()) == []


def test_upload_returns_404_for_unregistered_playlist(
    client, db_session, test_uploads_dir
):
    user = _create_user(db_session, "user_unregistered_playlist")
    _authenticate(client, user)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Hello", "text/markdown")},
    )

    assert response.status_code == 404
    assert list(test_uploads_dir.iterdir()) == []


def test_owner_can_upload_image_asset(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "playlist_owner_01")
    playlist = _create_playlist(db_session, owner)
    _authenticate(client, owner)

    png_bytes = _make_image_bytes("PNG")
    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "image"},
        files={"file": ("cover.png", png_bytes, "image/png")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["playlist_id"] == str(playlist.id)
    assert body["created_by"] == str(owner.id)
    assert body["asset_type"] == "image"
    assert body["storage_url"].startswith("/static/uploads/")
    assert body["storage_url"].endswith(".png")

    # Verify both PostgreSQL row and isolated physical file exist.
    db_session.expire_all()
    assets = db_session.query(MultimediaAsset).all()
    assert len(assets) == 1
    assert str(assets[0].id) == body["id"]

    saved_file = test_uploads_dir / Path(body["storage_url"]).name
    assert saved_file.exists()
    assert saved_file.read_bytes() == png_bytes


def test_editor_can_upload_markdown_asset(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "playlist_owner_02")
    editor = _create_user(db_session, "playlist_editor_02")
    playlist = _create_playlist(db_session, owner)
    _grant_role(db_session, playlist, editor, "editor")
    _authenticate(client, editor)

    md_bytes = b"# Editorial Notes\n\nTrack context."
    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("editorial.md", md_bytes, "text/markdown")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["created_by"] == str(editor.id)
    assert body["asset_type"] == "markdown"
    assert body["storage_url"].endswith(".md")

    saved_file = test_uploads_dir / Path(body["storage_url"]).name
    assert saved_file.exists()
    assert saved_file.read_bytes() == md_bytes


def test_viewer_cannot_upload_asset(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "playlist_owner_03")
    viewer = _create_user(db_session, "playlist_viewer_03")
    playlist = _create_playlist(db_session, owner)
    _grant_role(db_session, playlist, viewer, "viewer")
    _authenticate(client, viewer)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Viewer attempt", "text/markdown")},
    )

    assert response.status_code == 403
    assert db_session.query(MultimediaAsset).count() == 0
    assert list(test_uploads_dir.iterdir()) == []


def test_unrelated_user_cannot_upload_asset(client, db_session, test_uploads_dir):
    owner = _create_user(db_session, "playlist_owner_04")
    stranger = _create_user(db_session, "playlist_stranger_04")
    _create_playlist(db_session, owner)
    _authenticate(client, stranger)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "markdown"},
        files={"file": ("notes.md", b"# Stranger attempt", "text/markdown")},
    )

    assert response.status_code == 403
    assert db_session.query(MultimediaAsset).count() == 0
    assert list(test_uploads_dir.iterdir()) == []


def test_upload_purges_orphaned_file_when_db_persistence_fails(
    client, db_session, test_uploads_dir, monkeypatch
):
    owner = _create_user(db_session, "playlist_owner_rollback")
    _create_playlist(db_session, owner)
    _authenticate(client, owner)

    written_paths: list[Path] = []
    original_save = LocalStorageManager.validate_and_save

    async def spy_save(file, asset_type):
        relative_url = await original_save(file=file, asset_type=asset_type)
        saved_path = test_uploads_dir / Path(relative_url).name
        assert saved_path.exists()
        written_paths.append(saved_path)
        return relative_url

    def fail_persistence(*args, **kwargs):
        raise RuntimeError("Simulated PostgreSQL commit failure")

    monkeypatch.setattr(LocalStorageManager, "validate_and_save", spy_save)
    monkeypatch.setattr(api_playlists, "persist_asset_metadata", fail_persistence)

    response = client.post(
        f"/api/v1/playlists/{VALID_PLAYLIST_URI}/assets",
        headers=VALID_ORIGIN_HEADERS,
        data={"asset_type": "image"},
        files={"file": ("rollback.png", _make_image_bytes("PNG"), "image/png")},
    )

    assert response.status_code == 500
    assert response.json()["error"] is True
    assert len(written_paths) == 1
    assert not written_paths[0].exists()
    assert list(test_uploads_dir.iterdir()) == []
    assert db_session.query(MultimediaAsset).count() == 0