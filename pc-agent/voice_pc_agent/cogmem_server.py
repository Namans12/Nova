"""NOVA's memory server: the notes in notes.py, as tools behind the gate.

It keeps cogmem's database, ranking, graph and step library (`cogmem-llm`, the
owner's own repo, a git submodule), but not cogmem's chat loop: Pi already does
the reasoning. Which of these tools the model may use is decided in policy.py
(OWNER_ONLY_TOOLS).

Vectors come from Ollama on this PC. When it isn't running, notes are still
saved and found, by words instead of meaning.

Run: python -m voice_pc_agent.cogmem_server (stdio, started by gate/server.py).
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import httpx
from fastmcp import FastMCP

from .notes import DEFAULT_MODEL, EmbedFailed, EmbedRefused, NoteStore

_MEMORY_TYPES = ("episodic", "semantic", "reflective", "affective", "action")


def _model() -> str:
    return os.environ.get("OLLAMA_EMBED_MODEL") or DEFAULT_MODEL


def ollama_embed(text: str, timeout: float) -> list[float]:
    url = os.environ.get("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
    # The older endpoint names its input and output differently.
    legacy = url.rstrip("/").endswith("/api/embeddings")
    response = httpx.post(
        url,
        json={
            "model": _model(),
            "prompt" if legacy else "input": text,
            "keep_alive": "30m",
        },
        timeout=timeout,
        trust_env=False,  # Windows' proxy settings must not get to see notes
    )
    if response.status_code == 400:
        raise EmbedRefused(response.text[:200])
    if response.status_code >= 500:
        raise EmbedFailed(response.text[:200])
    response.raise_for_status()  # 404 means the model still has to be pulled
    try:
        payload = response.json()
        return payload["embedding"] if legacy else payload["embeddings"][0]
    except (ValueError, LookupError, TypeError) as error:
        raise EmbedFailed("no vector in the answer") from error


def make_server(store: NoteStore) -> FastMCP:
    mcp = FastMCP("cogmem")

    @mcp.tool
    def recall(query: str, k: int = 5, project: str | None = None) -> dict:
        """Search the owner's notes for what is relevant to query. `similarity`
        says how close a note's meaning is; `score` also counts age and
        importance. A note of kind "unconfirmed" was not saved by the owner and
        may be wrong. An explicit project limits it to that project's notes plus
        general ones."""
        return {"results": store.recall(query, k, project)}

    @mcp.tool
    def read_graph(limit: int = 100) -> dict:
        """List the people and things mentioned in the notes, and how they are
        connected."""
        return store.graph(limit)

    @mcp.tool
    def stats() -> dict:
        """How many notes there are, by type, and the current project."""
        with store.lock:
            counts = {mtype: store.agent.store.count(mtype=mtype, status="active") for mtype in _MEMORY_TYPES}
            return {
                "total": store.agent.store.count(status="active"), "counts": counts,
                "active_project": store.agent.active_project or "(global)",
            }

    @mcp.tool
    def set_project(project: str | None) -> dict:
        """Switch the current project. Notes saved from now on are tagged with
        it. Empty goes back to general notes."""
        with store.lock:
            store.agent.set_project(project)
            return {"active_project": store.agent.active_project or "(global)"}

    @mcp.tool
    def remember(text: str, kind: str = "fact") -> dict:
        """Save a note. Always stored; the same note again gets today's date."""
        return {"memory_id": store.remember(text, kind)}

    @mcp.tool
    def find_notes(
        text: str, min_similarity: float, limit: int = 5, owner_asks: bool = False, notes: bool = True, steps: bool = False,
    ) -> dict:
        """The notes and saved steps close to a request, for NOVA itself."""
        return store.find(text, min_similarity, limit, owner_asks=owner_asks, notes=notes, steps=steps)

    @mcp.tool
    def forget(text: str, min_similarity: float, steps: bool = False) -> dict:
        """Hide the closest note, or the closest saved steps, and say which."""
        return {"forgotten": store.forget(text, min_similarity, steps=steps)}

    @mcp.tool
    def save_steps(request: str, steps: list[str]) -> dict:
        """Keep how a request was done."""
        return {"steps_id": store.save_steps(request, steps)}

    @mcp.tool
    def consolidate() -> dict:
        """Maintenance: join related older memories into summaries. Not in use
        until a local model writes the summaries: the offline one cuts them at
        400 characters."""
        return {"created": store.consolidate()}

    @mcp.tool
    def forget_old() -> dict:
        """Maintenance: hide memories that have faded with time. Notes the
        owner asked for are never among them."""
        return {"forgotten": store.fade()}

    @mcp.tool
    def reset_memory() -> dict:
        """Wipe ALL memory: every note, the graph and all saved steps.
        Irreversible."""
        store.wipe()
        return {"reset": True}

    return mcp


def open_store() -> NoteStore:
    """Open the notes and start looking after them in the background."""
    path = os.environ.get("COGMEM_DB") or Path(__file__).resolve().parents[1] / "cogmem-memory.sqlite"
    store = NoteStore(path, ollama_embed, model=_model())
    try:
        store.repair()
    except Exception:
        logging.exception("Could not replace the old vectors; trying again later")
    threading.Thread(target=store.run_worker, name="nova-notes", daemon=True).start()
    return store


if __name__ == "__main__":
    make_server(open_store()).run()
