"""Routes each call to REST when Obsidian is up, filesystem when it isn't.

The rules:

* Health is probed once and cached for ``health_ttl_seconds`` so that a closed
  Obsidian doesn't cost a failed connection on every single call.
* If a REST call fails with :class:`BackendUnavailableError` mid-flight, the
  cached health is invalidated and the call is retried on the filesystem. Errors
  that mean "you asked for something impossible" (missing note, bad path) are
  *not* retried — falling back would just produce the same failure more slowly.
* Operations only Obsidian can serve (active note, opening files, commands) do
  not fall back; they raise a message explaining that Obsidian must be running.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from ..config import Settings, VaultConfig
from ..errors import (
    BackendUnavailableError,
    ObsidianError,
    ReadOnlyError,
    UnsupportedOperationError,
)
from ..models import Backend, Note, NoteSummary, PatchOperation, PatchTargetType, SearchHit
from .base import VaultBackend
from .filesystem import FilesystemBackend
from .rest import RestBackend

logger = logging.getLogger(__name__)
T = TypeVar("T")


class VaultRouter:
    """Presents one backend-shaped surface over both implementations."""

    def __init__(self, vault: VaultConfig, settings: Settings) -> None:
        self.vault = vault
        self.settings = settings
        self.rest: RestBackend | None = (
            RestBackend(vault, settings) if vault.rest_configured else None
        )
        self.filesystem: FilesystemBackend | None = (
            FilesystemBackend(vault, settings) if vault.fs_configured else None
        )
        self._rest_healthy: bool | None = None
        self._probed_at: float = 0.0

    # --- health -----------------------------------------------------------
    async def rest_available(self, force: bool = False) -> bool:
        if self.rest is None:
            return False
        age = time.monotonic() - self._probed_at
        if not force and self._rest_healthy is not None and age < self.settings.health_ttl_seconds:
            return self._rest_healthy

        self._rest_healthy = await self.rest.health_check()
        self._probed_at = time.monotonic()
        return self._rest_healthy

    def _invalidate_health(self) -> None:
        self._rest_healthy = False
        self._probed_at = time.monotonic()

    async def active_backend(self) -> VaultBackend:
        """The backend that would service the next general-purpose call."""
        if self.settings.prefer_rest and await self.rest_available():
            return self.rest  # type: ignore[return-value]
        if self.filesystem is not None:
            return self.filesystem
        if self.rest is not None:
            return self.rest
        raise BackendUnavailableError("No backend is configured.")

    async def status(self) -> dict[str, Any]:
        rest_up = await self.rest_available(force=True)
        return {
            "vault": self.vault.name,
            "description": self.vault.description or None,
            "rest_configured": self.rest is not None,
            "rest_reachable": rest_up,
            "rest_base_url": self.rest.describe().get("base_url") if self.rest else None,
            "filesystem_configured": self.filesystem is not None,
            "vault_path": str(self.vault.path) if self.vault.path else None,
            "active_backend": (await self.active_backend()).kind.value,
            "obsidian_only_features_available": rest_up,
            "read_only": self.settings.read_only,
        }

    async def verify_identity(self) -> dict[str, Any]:
        """Check that the REST endpoint is really serving the vault we think it is.

        Only meaningful when a vault has both backends configured. Ports are
        per-vault and easy to mix up, so this compares the root-level entries the
        two backends report. A mismatch means the configured port belongs to a
        different vault.
        """
        if self.rest is None or self.filesystem is None:
            return {
                "vault": self.vault.name,
                "checked": False,
                "reason": "needs both a path and a REST endpoint to cross-check",
            }
        if not await self.rest_available(force=True):
            return {"vault": self.vault.name, "checked": False, "reason": "REST not reachable"}

        try:
            rest_entries = {e.path.rstrip("/") for e in await self.rest.list_notes()}
            fs_entries = {e.path.rstrip("/") for e in await self.filesystem.list_notes()}
        except ObsidianError as exc:
            return {"vault": self.vault.name, "checked": False, "reason": str(exc)}

        overlap = rest_entries & fs_entries
        union = rest_entries | fs_entries
        similarity = len(overlap) / len(union) if union else 1.0
        matches = similarity >= 0.5

        result: dict[str, Any] = {
            "vault": self.vault.name,
            "checked": True,
            "matches": matches,
            "similarity": round(similarity, 2),
            "rest_base_url": self.rest.describe().get("base_url"),
            "vault_path": str(self.vault.path),
        }
        if not matches:
            result["warning"] = (
                f"The REST endpoint at {self.rest.describe().get('base_url')} does not appear to be serving "
                f"{self.vault.path}. Each vault's Local REST API defaults to port 27124, so "
                f"two open vaults will collide — give each one a unique port under the "
                f"plugin's Advanced Settings, and check this vault's key and port."
            )
        return result

    # --- dispatch ----------------------------------------------------------
    async def _dispatch(
        self,
        operation: str,
        call: Callable[[VaultBackend], Awaitable[T]],
        *,
        mutating: bool = False,
    ) -> tuple[T, Backend]:
        if mutating and self.settings.read_only:
            raise ReadOnlyError()

        prefer_rest = self.settings.prefer_rest and self.rest is not None
        if prefer_rest and await self.rest_available():
            try:
                return await call(self.rest), Backend.REST  # type: ignore[arg-type]
            except BackendUnavailableError:
                self._invalidate_health()
                if self.filesystem is None:
                    raise
                logger.warning(
                    "REST dropped during %s on vault '%s'; falling back to filesystem",
                    operation,
                    self.vault.name,
                )

        if self.filesystem is not None:
            return await call(self.filesystem), Backend.FILESYSTEM

        if self.rest is not None:
            return await call(self.rest), Backend.REST

        raise BackendUnavailableError(
            f"Cannot {operation}: vault '{self.vault.name}' has no usable backend configured."
        )

    async def _rest_only(
        self, operation: str, call: Callable[[RestBackend], Awaitable[T]]
    ) -> T:
        if self.rest is None:
            raise UnsupportedOperationError(
                operation,
                f"vault '{self.vault.name}' has no REST endpoint configured. Give it a "
                f"rest_base_url and api_key, and make sure Obsidian has that vault open with "
                f"the Local REST API plugin enabled.",
            )
        if not await self.rest_available():
            raise UnsupportedOperationError(
                operation,
                f"Obsidian is not reachable for vault '{self.vault.name}', and this operation "
                f"needs the running app. Open that vault in Obsidian with the Local REST API "
                f"plugin enabled and retry. File reads and edits still work in the meantime.",
            )
        return await call(self.rest)

    # --- reads --------------------------------------------------------------
    async def list_notes(self, folder: str, recursive: bool) -> tuple[list[NoteSummary], Backend]:
        return await self._dispatch("list notes", lambda b: b.list_notes(folder, recursive))

    async def read_note(self, path: str) -> tuple[Note, Backend]:
        return await self._dispatch("read note", lambda b: b.read_note(path))

    async def search_notes(
        self, query: str, context_length: int, limit: int
    ) -> tuple[list[SearchHit], Backend]:
        return await self._dispatch(
            "search notes", lambda b: b.search_notes(query, context_length, limit)
        )

    async def list_tags(self) -> tuple[dict[str, int], Backend]:
        return await self._dispatch("list tags", lambda b: b.list_tags())

    async def note_exists(self, path: str) -> bool:
        exists, _ = await self._dispatch("check note", lambda b: b.note_exists(path))
        return exists

    # --- writes --------------------------------------------------------------
    async def write_note(self, path: str, content: str) -> tuple[None, Backend]:
        return await self._dispatch(
            "write note", lambda b: b.write_note(path, content), mutating=True
        )

    async def append_note(self, path: str, content: str) -> tuple[None, Backend]:
        return await self._dispatch(
            "append to note", lambda b: b.append_note(path, content), mutating=True
        )

    async def patch_note(
        self,
        path: str,
        target_type: PatchTargetType,
        target: str,
        content: str,
        operation: PatchOperation,
    ) -> tuple[None, Backend]:
        return await self._dispatch(
            "patch note",
            lambda b: b.patch_note(path, target_type, target, content, operation),
            mutating=True,
        )

    async def move_note(
        self, source: str, destination: str, overwrite: bool
    ) -> tuple[None, Backend]:
        return await self._dispatch(
            "move note", lambda b: b.move_note(source, destination, overwrite), mutating=True
        )

    async def delete_note(self, path: str, permanent: bool) -> tuple[str, Backend]:
        """Delete a note, preferring recoverable trash when the filesystem is available.

        The REST plugin's DELETE is unconditional, so a non-permanent delete is
        routed to the filesystem backend when there is one — the note lands in the
        vault's ``.trash`` and stays recoverable from inside Obsidian.
        """
        if self.settings.read_only:
            raise ReadOnlyError()

        if not permanent and self.filesystem is not None:
            trashed = await self.filesystem.trash_note(path)
            return trashed, Backend.FILESYSTEM

        if not permanent and self.filesystem is None:
            raise ObsidianError(
                f"Trashing needs filesystem access so the note can be moved into the vault's "
                f".trash folder. Give vault '{self.vault.name}' a path, or pass permanent=true "
                f"to delete through the REST API instead."
            )

        _, backend = await self._dispatch(
            "delete note", lambda b: b.delete_note(path), mutating=True
        )
        return path, backend

    # --- Obsidian-app-only ------------------------------------------------------
    async def get_active_note(self) -> Note:
        return await self._rest_only("read the active note", lambda b: b.get_active_note())

    async def open_note(self, path: str) -> None:
        return await self._rest_only(
            "open a note in the Obsidian UI", lambda b: b.open_note(path)
        )

    async def list_commands(self) -> list[dict[str, Any]]:
        return await self._rest_only("list Obsidian commands", lambda b: b.list_commands())

    async def run_command(self, command_id: str) -> None:
        if self.settings.read_only:
            raise ReadOnlyError()
        return await self._rest_only(
            f"run command '{command_id}'", lambda b: b.run_command(command_id)
        )

    async def close(self) -> None:
        for backend in (self.rest, self.filesystem):
            if backend is not None:
                await backend.close()
