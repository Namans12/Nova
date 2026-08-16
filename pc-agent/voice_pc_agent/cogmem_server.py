"""NOVA's durable-memory MCP server: wraps `cogmem-llm` (the owner's own
repo, vendored as a git submodule at pc-agent/cogmem-llm) so it can be
mounted as a gate upstream exactly like Desktop Commander/Windows-MCP.

Deliberately bypasses cogmem's own CognitiveAgent.chat()/handle() -- those
call the configured LLM backend to *generate a reply*, which isn't what NOVA
needs (Pi/Codex/Claude already does the reasoning). Only the memory
read/write primitives (perceive, recall, the graph, maintenance) are
exposed; cogmem's own LLM backend is used solely for importance scoring and
entity extraction on write, same as its own server.py. With no
GEMINI_API_KEY/GROQ_API_KEY/AZURE_OPENAI_API_KEY set, that backend is the
deterministic offline stub (cogmem/llm/offline_stub.py) -- fully local, no
new API key required, matching every other upstream already in the gate.
That choice is deliberate and UNCHANGED by the embedding fix below --
reasoning (complete()) stays the offline stub; only embed() is upgraded.

**Real embeddings, not the hashed stand-in.** `LLMClient.embed()`'s own
default (cogmem/llm/local_embed.py) is a deterministic hashed character-
trigram vector, not real semantic search, on EVERY backend in the vendored
submodule (confirmed by reading it: the module docstring says so plainly,
though the top-level README's retrieval description doesn't surface this).
Rather than editing the submodule (a separate repo the owner owns) or
switching it to the `improved` branch (a much larger change -- Neo4j graph
option, RL/bandit skill feedback, file ingestion, large rewrites across
five core files, none of it needed just to fix this one method), this
overrides ONLY `embed()` on the already-constructed client instance, in
place, with a call to a locally-running Ollama server. `complete()` --
reasoning -- is untouched. Falls back to the original hashed embedder if
Ollama isn't reachable (model not pulled, service not running), so a
missing Ollama install degrades semantic quality, it never breaks memory
read/write.

Run: python -m voice_pc_agent.cogmem_server (stdio transport, spawned by
gate/server.py exactly like Desktop Commander/Windows-MCP are).
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import types
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cogmem-llm"))

from cogmem import CognitiveAgent, MemoryStore  # noqa: E402
from cogmem.llm.base import LLMClient  # noqa: E402
from cogmem.loops.maintenance import DecayConfig, apply_decay  # noqa: E402
from cogmem.loops.consolidation import consolidate  # noqa: E402
from cogmem.memory.retrieval import NO_FILTER  # noqa: E402
from fastmcp import FastMCP  # noqa: E402

DB_PATH = os.environ.get(
    "COGMEM_DB", str(Path(__file__).resolve().parents[1] / "cogmem-memory.sqlite")
)
OLLAMA_EMBED_URL = os.environ.get("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
OLLAMA_EMBED_MODEL = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text")
OLLAMA_EMBED_DIM = int(os.environ.get("OLLAMA_EMBED_DIM", "768"))
_OLLAMA_TIMEOUT_SEC = float(os.environ.get("OLLAMA_EMBED_TIMEOUT_SEC", "60"))


def _fallback_embedding(text: str) -> list[float]:
    """Return the deterministic fallback at the same width as Nomic.

    cogmem's bundled fallback is 256-dimensional while Nomic is 768-
    dimensional. Padding the fallback keeps a temporary Ollama outage from
    writing mixed-width vectors that would make a later matrix search fail.
    """
    from cogmem.llm.local_embed import embed_text

    fallback = embed_text(text)
    if len(fallback) < OLLAMA_EMBED_DIM:
        return fallback + [0.0] * (OLLAMA_EMBED_DIM - len(fallback))
    return fallback[:OLLAMA_EMBED_DIM]


def _ollama_embed(self: LLMClient, text: str) -> list[float]:
    """Bound onto the constructed client's `embed` in place of the default
    hashed fallback (see module docstring). `self` is the LLMClient instance
    this gets attached to via types.MethodType -- not used directly, kept
    only so the signature matches what it's replacing."""
    try:
        # `/api/embed` is Ollama's current batch embedding endpoint. Keep the
        # response parser tolerant of the older singular `/api/embeddings`
        # shape too, so an existing custom OLLAMA_EMBED_URL remains valid.
        is_legacy_endpoint = OLLAMA_EMBED_URL.rstrip("/").endswith("/api/embeddings")
        request_body = {
            "model": OLLAMA_EMBED_MODEL,
            "prompt" if is_legacy_endpoint else "input": text,
        }
        response = requests.post(OLLAMA_EMBED_URL, json=request_body, timeout=_OLLAMA_TIMEOUT_SEC)
        response.raise_for_status()
        payload = response.json()
        if payload.get("embeddings"):
            embedding = payload["embeddings"][0]
        else:
            embedding = payload.get("embedding")
        if not embedding:
            raise ValueError("Ollama returned an empty embedding")
        return embedding
    except Exception:
        logging.warning(
            "Ollama embedding call failed (model=%r, url=%r) -- falling back to the hashed "
            "local embedder for this call; memory read/write still works, just less precisely",
            OLLAMA_EMBED_MODEL, OLLAMA_EMBED_URL, exc_info=True,
        )
        return _fallback_embedding(text)


_lock = threading.Lock()
_agent = CognitiveAgent(store=MemoryStore(DB_PATH, check_same_thread=False))
_agent.llm.embed = types.MethodType(_ollama_embed, _agent.llm)

mcp = FastMCP("cogmem")


@mcp.tool
def remember(text: str, project: str | None = None, mtype_hint: str | None = None) -> dict:
    """Store an observation/fact in durable memory. Cogmem itself decides
    whether it's worth keeping (pure questions with no durable fact are
    dropped) and what type it is (episodic/semantic/reflective), unless
    mtype_hint overrides the type. Leaving project unset tags it with
    whatever project set_project() last activated (global if none); pass an
    explicit project name to override that for just this one call."""
    with _lock:
        memory_id = _agent.perceive(
            text, project=project if project else "__active__", source="nova", mtype_hint=mtype_hint,
        )
    return {"stored": memory_id is not None, "memory_id": memory_id}


@mcp.tool
def recall(query: str, k: int = 5, project: str | None = None) -> dict:
    """Search durable memory for what's relevant to query. Leaving project
    unset searches everything (global + every project); pass an explicit
    project name to scope to that project's memories plus global ones."""
    with _lock:
        hits = _agent.controller.recall(query, k=k, project=project if project else NO_FILTER)
    return {
        "results": [
            {"text": mem.text, "score": round(score, 3), "mtype": mem.mtype,
             "importance": mem.importance, "project": mem.project or "global"}
            for mem, score in hits
        ]
    }


@mcp.tool
def read_graph(limit: int = 100) -> dict:
    """List the entities and relationships cogmem has extracted from
    everything remembered so far (who/what is connected to what)."""
    with _lock:
        conn = _agent.store.conn
        entities = [
            {"name": r["name"], "etype": r["etype"]}
            for r in conn.execute("SELECT name, etype FROM entities LIMIT ?", (limit,))
        ]
        edges = [
            {"src": r["src"], "rel": r["rel"], "dst": r["dst"]}
            for r in conn.execute(
                "SELECT e.rel, s.name src, d.name dst FROM edges e "
                "JOIN entities s ON e.src = s.id JOIN entities d ON e.dst = d.id LIMIT ?",
                (limit,),
            )
        ]
    return {"entities": entities, "relations": edges}


@mcp.tool
def set_project(project: str | None) -> dict:
    """Switch cogmem's active project scope. Memories written after this
    call are tagged with this project; recall sees global memories plus this
    project's. Pass null/empty to go back to global-only scope."""
    with _lock:
        _agent.set_project(project)
    return {"active_project": _agent.active_project or "(global)"}


@mcp.tool
def stats() -> dict:
    """Memory counts by type, and the current active project."""
    with _lock:
        counts = {
            mtype: _agent.store.count(mtype=mtype)
            for mtype in ("episodic", "semantic", "reflective", "affective")
        }
        total = _agent.store.count()
        active_project = _agent.active_project or "(global)"
    return {"total": total, "counts": counts, "active_project": active_project}


@mcp.tool
def consolidate() -> dict:
    """Maintenance: cluster related episodic memories and promote a
    summary to semantic memory. Additive only -- source episodes are
    archived with back-links, never deleted."""
    with _lock:
        created = consolidate(_agent.controller, min_cluster=2, sim_threshold=0.35)
    return {"created": len(created)}


@mcp.tool
def forget_old() -> dict:
    """Maintenance: apply time-based decay and mark memories that have
    decayed past the forgetting threshold. Bounded, but does reduce what's
    recallable -- shielded by importance/access per cogmem's own decay
    config, not a blunt delete."""
    with _lock:
        forgotten = apply_decay(_agent.store, DecayConfig())
    return {"forgotten": len(forgotten)}


@mcp.tool
def reset_memory() -> dict:
    """Wipe ALL memory -- every episodic/semantic/reflective/affective
    memory, the entire entity graph, and all learned skills. Irreversible.
    Mirrors cogmem's own web UI, which gates this same action behind a
    confirm() dialog -- this tool is gated the same way, at the NOVA gate
    level instead."""
    with _lock:
        conn = _agent.store.conn
        conn.executescript(
            "DELETE FROM memories; DELETE FROM vectors; DELETE FROM entities; "
            "DELETE FROM edges; DELETE FROM skills;"
        )
        conn.commit()
    return {"reset": True}


if __name__ == "__main__":
    mcp.run()
