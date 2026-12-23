"""The memory server's start, and what it makes of Ollama's answers."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_notes import FakeOllama  # noqa: E402
from voice_pc_agent import cogmem_server  # noqa: E402
from voice_pc_agent.gate.server import _build_upstream_servers  # noqa: E402
from voice_pc_agent.notes import EmbedFailed, EmbedRefused, Memory, NoteStore  # noqa: E402


class StartTests(unittest.TestCase):
    def test_old_vectors_are_replaced_and_new_notes_get_theirs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notes.sqlite"
            old = NoteStore(path, FakeOllama())
            old.agent.store.add(Memory(text="I live in Delhi", source="owner"), vector=[1.0] + [0.0] * 767)
            old.close()
            with patch.dict(os.environ, {"COGMEM_DB": str(path)}), patch.object(cogmem_server, "ollama_embed", FakeOllama()):
                store = cogmem_server.open_store()
            try:
                self.assertTrue(list(Path(directory).glob("*before-repair*")))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not store.find("weather at home", 0.6)["notes"]:
                    time.sleep(0.01)
                self.assertEqual(store.find("weather at home", 0.6)["notes"][0]["text"], "I live in Delhi")
            finally:
                store.close()

    def test_settings_reach_the_memory_process(self) -> None:
        names = ("OLLAMA_EMBED_URL", "OLLAMA_EMBED_MODEL", "COGMEM_DB")
        with patch.dict(os.environ, {name: name.lower() for name in names}):
            env = _build_upstream_servers(searxng_url="x")["mcpServers"]["cogmem"]["env"]
        self.assertEqual(env, {name: name.lower() for name in names})


class OllamaTests(unittest.TestCase):
    def setUp(self) -> None:
        case = self

        class Answer(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["content-length"]))
                status, body = case.answer
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/embed"

    def ask(self, status: int, body: bytes, **env: str) -> list[float]:
        self.answer = (status, body)
        with patch.dict(os.environ, {"OLLAMA_EMBED_URL": self.url, **env}):
            return cogmem_server.ollama_embed("hello", 5)

    def test_answers(self) -> None:
        self.assertEqual(self.ask(200, b'{"embeddings": [[1, 2]]}'), [1, 2])
        self.assertEqual(self.ask(200, b'{"embedding": [1]}', OLLAMA_EMBED_URL=self.url.replace("embed", "embeddings")), [1])
        for status, body, error in (
            (400, b"too long", EmbedRefused), (500, b"no", EmbedFailed), (200, b'{"embeddings": []}', EmbedFailed),
            (200, b"oops", EmbedFailed),
        ):
            with self.subTest(status=status, body=body), self.assertRaises(error):
                self.ask(status, body)
        with self.assertRaises(Exception) as missing:  # the model isn't pulled: no text will work
            self.ask(404, b"no such model")
        self.assertNotIsInstance(missing.exception, (EmbedRefused, EmbedFailed))

    def test_notes_never_go_through_a_proxy(self) -> None:
        dead = "http://127.0.0.1:9"
        self.assertEqual(self.ask(200, b'{"embeddings": [[1]]}', HTTP_PROXY=dead, http_proxy=dead, ALL_PROXY=dead, NO_PROXY="", no_proxy=""), [1])


if __name__ == "__main__":
    unittest.main()
