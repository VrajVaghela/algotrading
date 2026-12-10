"""Vercel / Grok Build WSGI entrypoint (conventional app.py)."""

from src.api_server import app

__all__ = ["app"]
