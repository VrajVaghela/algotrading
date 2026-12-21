"""Flask and static hosting must ship the same Studio."""

import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/static.db")

from src.api_server import app

ROOT = Path(__file__).resolve().parents[1]


class StaticSync(unittest.TestCase):
    def test_mirror_and_served_files(self):
        def files(directory):
            return {p.relative_to(directory) for p in directory.rglob("*") if p.is_file()}

        source, static = ROOT / "frontend", ROOT / "public"
        self.assertEqual(files(source), files(static))
        client = app.test_client()
        for path in files(source):
            with self.subTest(path=path):
                expected = (source / path).read_bytes()
                self.assertEqual((static / path).read_bytes(), expected)
                with client.get("/" if str(path) == "index.html" else f"/{path}") as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, expected)
        with client.get("/") as response:
            for control in ("paperExecMode", "paperConfirmLive", "brokerStatusText"):
                self.assertIn(f'id="{control}"', response.text)
