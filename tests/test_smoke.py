from sqlalchemy import text

import api.playlists as api_playlists
import services.storage as storage_service


def test_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "operational"


def test_db_session_targets_test_database(db_session):
    db_name = db_session.execute(text("SELECT current_database();")).scalar()
    assert db_name == "spotify_cms_test"


def test_playlist_session_factory_targets_test_database(client):
    session = api_playlists.SessionLocal()
    try:
        db_name = session.execute(text("SELECT current_database();")).scalar()
    finally:
        session.close()

    assert db_name == "spotify_cms_test"


def test_storage_directory_is_isolated(client, test_uploads_dir):
    assert storage_service.STORAGE_DIR == test_uploads_dir
    assert api_playlists.STORAGE_DIR == test_uploads_dir
    assert test_uploads_dir.exists()