"""Writable paths for local disk vs read-only serverless hosts (e.g. Vercel)."""

from __future__ import annotations

import os
import tempfile
from functools import lru_cache
from pathlib import Path


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _can_write_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


@lru_cache(maxsize=1)
def writable_data_dir() -> Path:
    """Prefer <repo>/data; fall back to /tmp on read-only filesystems."""
    preferred = project_root() / "data"
    if _can_write_dir(preferred):
        return preferred
    fallback = Path(tempfile.gettempdir()) / "algotrading-data"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


@lru_cache(maxsize=1)
def writable_uploads_dir() -> Path:
    """Always store uploads outside the shipped project tree.

    Hosting may expose any non-route path under the project as a static file, so
    user CSVs must never land under ``uploads/`` in the repo.
    """
    override = (os.environ.get("UPLOAD_DIR") or "").strip()
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    fallback = Path(tempfile.gettempdir()) / "algotrading-uploads"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def normalize_database_url(url: str) -> str:
    """Normalize host DATABASE_URL for SQLAlchemy + psycopg2.

    Grok Build / Vercel often set ``postgres://`` or ``postgresql://``.
    SQLAlchemy 2.1+ treats bare ``postgresql://`` as the psycopg *v3* driver
    (``import psycopg``), which we do not ship. Force ``postgresql+psycopg2://``
    so ``psycopg2-binary`` works and platform auth routes can import.
    """
    url = (url or "").strip()
    if not url:
        return url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql+psycopg2://"):
        return url
    if url.startswith("postgresql+psycopg://"):
        return "postgresql+psycopg2://" + url[len("postgresql+psycopg://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://") :]
    return url


def resolve_database_url() -> str:
    env = normalize_database_url(os.environ.get("DATABASE_URL", ""))
    if env:
        return env
    db_path = writable_data_dir() / "algotrading.db"
    return f"sqlite:///{db_path}"
