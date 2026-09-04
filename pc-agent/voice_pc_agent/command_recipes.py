"""Small, local recipe memory for safe, repeatable NOVA actions.

Recipes are deliberately not a general LLM cache. We store only successful
calls to NOVA's narrow Tier-0 action tools, never arbitrary shell/process
commands, web answers, credentials, or Codex text. A replay re-evaluates the
current policy and calls the same implementation again, so removing an app or
changing policy cannot silently turn an old answer into a new capability.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .policy import NOVA_ACTIONS_PREFIX

_MAX_KEY_CHARS = 300
_MAX_ARGUMENT_CHARS = 300
_KNOWN_FOLDERS = frozenset({"downloads", "documents", "desktop", "pictures", "music", "videos"})
_SAFE_BROWSER_URLS = frozenset({
    "https://www.youtube.com",
    "https://www.google.com",
    "https://github.com",
    "https://mail.google.com",
    "https://chatgpt.com",
})
_CACHEABLE_ACTIONS = frozenset({
    f"{NOVA_ACTIONS_PREFIX}launch_app",
    f"{NOVA_ACTIONS_PREFIX}open_folder",
    f"{NOVA_ACTIONS_PREFIX}lock",
    f"{NOVA_ACTIONS_PREFIX}get_time",
})


@dataclass(frozen=True)
class CommandRecipe:
    key: str
    action: str
    arguments: dict
    use_count: int


def normalize_command(utterance: str) -> str:
    """Make exact repeats insensitive to case, whitespace, and final speech punctuation."""
    text = re.sub(r"[.!?]+$", "", utterance.strip()).casefold()
    return re.sub(r"\s+", " ", text)[:_MAX_KEY_CHARS]


def command_key(utterance: str) -> str:
    """Return an opaque stable key without retaining the spoken text.

    The recipe database only needs exact-repeat matching. A digest gives us
    that property while ensuring a voice phrase (which may contain a name,
    path, or accidental secret) is not recoverable from the SQLite primary
    key during normal inspection.
    """
    normalized = normalize_command(utterance)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_cacheable_recipe(action: str, arguments: dict) -> bool:
    """Allow only the narrow action surface and bounded arguments."""
    if action not in _CACHEABLE_ACTIONS or not isinstance(arguments, dict):
        return False
    if len(json.dumps(arguments, ensure_ascii=False, default=str)) > _MAX_ARGUMENT_CHARS:
        return False
    if action.endswith("_lock") or action.endswith("_get_time"):
        return not arguments
    if action.endswith("_launch_app"):
        name = arguments.get("name")
        if not (isinstance(name, str) and bool(name.strip()) and "\n" not in name and "\r" not in name):
            return False
        extra = set(arguments) - {"name", "url"}
        if extra:
            return False
        url = arguments.get("url")
        if url is None:
            return "url" not in arguments
        return name.strip().casefold() in {"chrome", "google chrome"} and url in _SAFE_BROWSER_URLS
    if action.endswith("_open_folder"):
        path = arguments.get("path")
        return isinstance(path, str) and path.strip().casefold() in _KNOWN_FOLDERS
    return False


class CommandRecipeStore:
    """Async wrapper around a small SQLite command-recipe database."""

    def __init__(self, db_path: Path, *, max_entries: int = 100) -> None:
        self.db_path = db_path
        self.max_entries = max(1, max_entries)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS command_recipes ("
                    "key TEXT PRIMARY KEY, action TEXT NOT NULL, arguments TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, last_used_at TEXT NOT NULL, use_count INTEGER NOT NULL DEFAULT 0)"
                )
                # 2925c19 stored normalized speech as the key. Upgrade those
                # rows in place so an existing database gains the privacy
                # guarantee without losing learned recipes.
                rows = connection.execute("SELECT key FROM command_recipes").fetchall()
                for (old_key,) in rows:
                    if not isinstance(old_key, str) or re.fullmatch(r"[0-9a-f]{64}", old_key):
                        continue
                    new_key = command_key(old_key)
                    if not new_key:
                        connection.execute("DELETE FROM command_recipes WHERE key = ?", (old_key,))
                        continue
                    collision = connection.execute(
                        "SELECT 1 FROM command_recipes WHERE key = ?", (new_key,)
                    ).fetchone()
                    if collision:
                        connection.execute("DELETE FROM command_recipes WHERE key = ?", (old_key,))
                    else:
                        connection.execute(
                            "UPDATE command_recipes SET key = ? WHERE key = ?", (new_key, old_key)
                        )
        finally:
            connection.close()

    async def lookup(self, utterance: str) -> CommandRecipe | None:
        key = command_key(utterance)
        if not key:
            return None
        return await asyncio.to_thread(self._lookup_sync, key)

    def _lookup_sync(self, key: str) -> CommandRecipe | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT key, action, arguments, use_count FROM command_recipes WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            try:
                arguments = json.loads(row[2])
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            if not is_cacheable_recipe(row[1], arguments):
                return None
            return CommandRecipe(row[0], row[1], arguments, int(row[3]))
        finally:
            connection.close()

    async def save(self, utterance: str, action: str, arguments: dict) -> bool:
        key = command_key(utterance)
        if not key or not is_cacheable_recipe(action, arguments):
            return False
        return await asyncio.to_thread(self._save_sync, key, action, arguments)

    def _save_sync(self, key: str, action: str, arguments: dict) -> bool:
        now = datetime.now(UTC).isoformat()
        rendered = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO command_recipes(key, action, arguments, created_at, last_used_at, use_count) "
                    "VALUES (?, ?, ?, ?, ?, 0) "
                    "ON CONFLICT(key) DO UPDATE SET action=excluded.action, arguments=excluded.arguments, "
                    "last_used_at=excluded.last_used_at",
                    (key, action, rendered, now, now),
                )
                keys = [row[0] for row in connection.execute(
                    "SELECT key FROM command_recipes ORDER BY last_used_at DESC"
                ).fetchall()]
                for stale_key in keys[self.max_entries:]:
                    connection.execute("DELETE FROM command_recipes WHERE key = ?", (stale_key,))
            return True
        finally:
            connection.close()

    async def touch(self, key: str) -> None:
        await asyncio.to_thread(self._touch_sync, key)

    def _touch_sync(self, key: str) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "UPDATE command_recipes SET last_used_at = ?, use_count = use_count + 1 WHERE key = ?",
                    (datetime.now(UTC).isoformat(), key),
                )
        finally:
            connection.close()

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._delete_sync, key)

    def _delete_sync(self, key: str) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.execute("DELETE FROM command_recipes WHERE key = ?", (key,))
        finally:
            connection.close()
