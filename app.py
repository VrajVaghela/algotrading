"""Top-level Flask entrypoint for Grok Build / Vercel."""

from src.api_server import app as _flask_app

# Explicit assignment so host AST detectors resolve a top-level `app`.
app = _flask_app

__all__ = ["app"]
