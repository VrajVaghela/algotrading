"""Top-level Flask entrypoint for Grok Build / Vercel.

Hosts that scan the project root (or miss ``[tool.vercel] entrypoint``)
resolve ``app`` here. ``main.py`` also re-exports the same object.
"""

from src.api_server import app

__all__ = ["app"]
