import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import sessionmaker

import api.playlists as api_playlists
import db.database as db_database
import db.models  # noqa: F401 - ensures ORM models register on Base.metadata
import services.storage as storage_service
from core.config import settings
from db.database import Base, get_db
from main import app


def _build_test_database_url() -> URL:
    """Resolve the test PostgreSQL URL and enforce a strict *_test safety guard."""
    override_uri = os.getenv("TEST_POSTGRES_URI")

    if override_uri:
        url = make_url(override_uri)
    else:
        if not settings.POSTGRES_URI:
            raise RuntimeError(
                "POSTGRES_URI or TEST_POSTGRES_URI must be configured to run tests."
            )
        url = make_url(settings.POSTGRES_URI).set(database="spotify_cms_test")

    if not url.database or not url.database.endswith("_test"):
        raise RuntimeError(
            f"Safety abort: refusing to run tests against database '{url.database}'. "
            "Test database name must end with '_test'."
        )

    return url


def _truncate_all_tables(engine) -> None:
    """Clear all ORM tables atomically while keeping the schema intact."""
    table_names = ", ".join(
        f'"{table.name}"' for table in reversed(Base.metadata.sorted_tables)
    )
    if not table_names:
        return

    with engine.begin() as connection:
        connection.execute(
            text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE")
        )


@pytest.fixture(scope="session")
def test_engine():
    """Create the schema in spotify_cms_test once per test session."""
    test_url = _build_test_database_url()
    engine = create_engine(test_url, pool_pre_ping=True)

    # Reset schema cleanly in case a previous run was interrupted.
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    try:
        yield engine
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture(scope="session")
def test_session_factory(test_engine):
    """Session factory bound exclusively to the isolated test PostgreSQL engine."""
    return sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(scope="function")
def db_session(test_engine, test_session_factory):
    """Provide a clean PostgreSQL session for each test with full table reset."""
    _truncate_all_tables(test_engine)
    session = test_session_factory()
    try:
        yield session
    finally:
        session.close()
        _truncate_all_tables(test_engine)


@pytest.fixture(scope="function")
def test_uploads_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect local BLOB storage to a temporary folder for each test."""
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(storage_service, "STORAGE_DIR", uploads_dir)
    monkeypatch.setattr(api_playlists, "STORAGE_DIR", uploads_dir)

    return uploads_dir


@pytest.fixture(scope="function")
def client(
    db_session,
    test_session_factory,
    test_uploads_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """
    FastAPI TestClient wired exclusively to spotify_cms_test and temp storage.
    Overrides both Depends(get_db) and direct SessionLocal() helpers.
    """
    def override_get_db():
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(db_database, "SessionLocal", test_session_factory)
    monkeypatch.setattr(api_playlists, "SessionLocal", test_session_factory)

    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        