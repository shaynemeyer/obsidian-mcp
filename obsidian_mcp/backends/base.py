"""The contract both backends implement.

Operations Obsidian itself must be running to serve (active note, opening files,
running commands) raise :class:`UnsupportedOperationError` on the filesystem
backend rather than being absent, so the router can produce one clear message.
"""

from __future__ import annotations

import posixpath
import re
from abc import ABC, abstractmethod
from typing import Any

from ..errors import InvalidPathError, UnsupportedOperationError
from ..models import Backend, Note, NoteSummary, PatchOperation, PatchTargetType, SearchHit


def normalize_vault_path(path: str, *, default_extension: str = ".md") -> str:
    """Normalise a vault-relative path and reject anything that escapes the vault.

    Appends ``.md`` when the path has no extension. Absolute paths and ``..``
    traversal are rejected rather than coerced: silently rewriting ``/etc/passwd``
    into ``etc/passwd.md`` would be safe but misleading, and the caller should
    learn that only vault-relative paths are accepted.
    """
    if not path or not path.strip():
        raise InvalidPathError(
            "Path cannot be empty. Provide a vault-relative path like 'Inbox/Idea.md'."
        )

    cleaned = path.strip().replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:/", cleaned):
        raise InvalidPathError(
            f"'{path}' is an absolute path. Paths must be relative to the vault root "
            f"(e.g. 'Projects/NicheFinder.md'), not absolute filesystem paths."
        )
    normalised = posixpath.normpath(cleaned)

    if normalised in {".", "", ".."} or normalised.startswith("../"):
        raise InvalidPathError(
            f"Path '{path}' resolves outside the vault. "
            "Use a vault-relative path with no '..' segments."
        )
    if default_extension and not posixpath.splitext(normalised)[1]:
        normalised += default_extension
    return normalised


class VaultBackend(ABC):
    """Read/write access to a single Obsidian vault."""

    kind: Backend

    # --- availability -------------------------------------------------
    @abstractmethod
    async def health_check(self) -> bool:
        """Return True when this backend can currently serve requests."""

    # --- reads --------------------------------------------------------
    @abstractmethod
    async def list_notes(self, folder: str = "", recursive: bool = False) -> list[NoteSummary]: ...

    @abstractmethod
    async def read_note(self, path: str) -> Note: ...

    @abstractmethod
    async def search_notes(
        self, query: str, context_length: int = 100, limit: int = 20
    ) -> list[SearchHit]: ...

    @abstractmethod
    async def list_tags(self) -> dict[str, int]:
        """Map tag name (no leading '#') to the number of notes using it."""

    # --- writes -------------------------------------------------------
    @abstractmethod
    async def write_note(self, path: str, content: str) -> None:
        """Create or fully replace a note."""

    @abstractmethod
    async def append_note(self, path: str, content: str) -> None:
        """Append to a note, creating it if absent."""

    @abstractmethod
    async def patch_note(
        self,
        path: str,
        target_type: PatchTargetType,
        target: str,
        content: str,
        operation: PatchOperation = PatchOperation.APPEND,
    ) -> None:
        """Insert content relative to a heading, block reference, or frontmatter key."""

    @abstractmethod
    async def delete_note(self, path: str) -> None: ...

    @abstractmethod
    async def note_exists(self, path: str) -> bool: ...

    async def trash_note(self, path: str) -> str:
        """Move a note into the vault's ``.trash`` folder instead of deleting it.

        Only the filesystem backend can do this; the router relies on that
        backend being present before calling it. REST inherits this default
        because its DELETE is unconditional and unrecoverable.
        """
        raise UnsupportedOperationError(
            "trash a note",
            f"the {self.kind.value} backend has no recoverable trash. "
            "This is only available through the filesystem backend.",
        )

    # --- Obsidian-app-only operations ---------------------------------
    async def get_active_note(self) -> Note:
        raise UnsupportedOperationError(
            "read the active note", self._app_only_reason("the currently open note")
        )

    async def open_note(self, path: str) -> None:
        raise UnsupportedOperationError(
            "open a note in the Obsidian UI", self._app_only_reason("the Obsidian window")
        )

    async def list_commands(self) -> list[dict[str, Any]]:
        raise UnsupportedOperationError(
            "list Obsidian commands", self._app_only_reason("the command palette")
        )

    async def run_command(self, command_id: str) -> None:
        raise UnsupportedOperationError(
            f"run command '{command_id}'", self._app_only_reason("the command palette")
        )

    @staticmethod
    def _app_only_reason(what: str) -> str:
        return (
            f"this needs {what}, which only exists while Obsidian is running with the "
            f"Local REST API plugin enabled. Start Obsidian and confirm the plugin is on, "
            f"then retry. Reading and editing files still works without it."
        )

    # --- optional ------------------------------------------------------
    async def move_note(self, source: str, destination: str, overwrite: bool = False) -> None:
        """Default implementation: copy content to the new path, then delete the old one."""
        note = await self.read_note(source)
        if not overwrite and await self.note_exists(destination):
            from ..errors import NoteExistsError

            raise NoteExistsError(destination)
        await self.write_note(destination, note.content)
        await self.delete_note(source)

    async def close(self) -> None:  # pragma: no cover - trivial
        return None

    def describe(self) -> dict[str, str | None]:
        return {"backend": self.kind.value}
