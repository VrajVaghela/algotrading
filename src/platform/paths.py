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
    preferred = project_root() / "uploads"
    if _can_write_dir(preferred):
        return preferred
    fallback = Path(tempfile.gettempdir()) / "algotrading-uploads"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def normalize_database_url(url: str) -> str:
    """SQLAlchemy expects postgresql://; some hosts still emit postgres://."""
    url = (url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


def resolve_database_url() -> str:
    env = normalize_database_url(os.environ.get("DATABASE_URL", ""))
    if env:
        return env
    db_path = writable_data_dir() / "algotrading.db"
    return f"sqlite:///{db_path}"
