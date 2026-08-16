"""Error types shared across backends.

Every message is written to tell the calling agent what to do next, not just
what went wrong.
"""

from __future__ import annotations


class ObsidianError(Exception):
    """Base class for all recoverable server errors."""


class NoteNotFoundError(ObsidianError):
    def __init__(self, path: str) -> None:
        super().__init__(
            f"Note not found: '{path}'. Paths are vault-relative and case-sensitive "
            f"(e.g. 'Projects/NicheFinder.md'). Use obsidian_search_notes or "
            f"obsidian_list_notes to find the correct path."
        )
        self.path = path


class NoteExistsError(ObsidianError):
    def __init__(self, path: str) -> None:
        super().__init__(
            f"Note already exists: '{path}'. Pass overwrite=true to replace it, or use "
            f"obsidian_append_to_note to add content without losing the existing note."
        )
        self.path = path


class UnknownVaultError(ObsidianError):
    def __init__(self, name: str | None, known: list[str]) -> None:
        listed = ", ".join(f"'{v}'" for v in sorted(known)) or "(none)"
        super().__init__(
            f"Unknown vault '{name}'. Configured vaults: {listed}. Call obsidian_list_vaults "
            f"to see them with their paths."
        )
        self.name = name


class InvalidPathError(ObsidianError):
    """Raised when a path escapes the vault or is otherwise unusable."""


class ReadOnlyError(ObsidianError):
    def __init__(self) -> None:
        super().__init__(
            "This server is running in read-only mode. Unset OBSIDIAN_READ_ONLY to allow writes."
        )


class BackendUnavailableError(ObsidianError):
    """Neither backend could service the request."""


class UnsupportedOperationError(ObsidianError):
    """The active backend cannot perform this operation."""

    def __init__(self, operation: str, reason: str) -> None:
        super().__init__(f"Cannot {operation}: {reason}")
        self.operation = operation
