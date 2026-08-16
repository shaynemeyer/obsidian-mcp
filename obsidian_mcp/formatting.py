"""Shared response formatting so every tool returns consistent shapes."""

from __future__ import annotations

import json
from typing import Any

from .errors import ObsidianError
from .models import Backend, Note, NoteSummary, ResponseFormat, SearchHit


def as_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, default=str)


def handle_error(exc: Exception) -> str:
    """Turn any exception into a single actionable line for the calling agent."""
    if isinstance(exc, ObsidianError):
        return f"Error: {exc}"
    if isinstance(exc, (PermissionError, OSError)):
        return (
            f"Error: filesystem access failed ({exc}). Check that the vault path is readable "
            f"and not held open by another process."
        )
    return f"Error: unexpected {type(exc).__name__}: {exc}"


def format_listing(
    entries: list[NoteSummary], folder: str, backend: Backend, fmt: ResponseFormat
) -> str:
    label = folder or "(vault root)"
    if not entries:
        return f"No notes or folders found in '{label}'."

    if fmt is ResponseFormat.JSON:
        return as_json(
            {
                "folder": folder,
                "count": len(entries),
                "backend": backend.value,
                "entries": [entry.model_dump(exclude_none=True) for entry in entries],
            }
        )

    lines = [f"# {label}", "", f"{len(entries)} entries (via {backend.value})", ""]
    for entry in entries:
        if entry.is_folder:
            lines.append(f"- 📁 `{entry.path}/`")
        else:
            size = f" — {entry.size_bytes:,} B" if entry.size_bytes else ""
            lines.append(f"- 📄 `{entry.path}`{size}")
    return "\n".join(lines)


def format_note(note: Note, fmt: ResponseFormat, include_content: bool = True) -> str:
    if fmt is ResponseFormat.JSON:
        payload = note.model_dump(exclude_none=True)
        if not include_content:
            payload.pop("content", None)
        return as_json(payload)

    lines = [f"# {note.path}", ""]
    meta: list[str] = [f"**Source**: {note.source.value}"]
    if note.modified_at:
        meta.append(f"**Modified**: {note.modified_at}")
    if note.size_bytes:
        meta.append(f"**Size**: {note.size_bytes:,} B")
    lines.append(" · ".join(meta))

    if note.tags:
        lines += ["", "**Tags**: " + ", ".join(f"#{tag}" for tag in note.tags)]
    if note.frontmatter:
        lines += ["", "**Frontmatter**:"]
        lines += [f"- `{key}`: {value}" for key, value in note.frontmatter.items()]
    if note.links:
        lines += ["", f"**Links out** ({len(note.links)}): " + ", ".join(note.links[:25])]
    if note.backlinks:
        lines += ["", f"**Backlinks** ({len(note.backlinks)}): " + ", ".join(note.backlinks[:25])]

    if include_content:
        lines += ["", "---", "", note.content]
    return "\n".join(lines)


def format_search(
    hits: list[SearchHit], query: str, backend: Backend, fmt: ResponseFormat
) -> str:
    if not hits:
        return (
            f"No notes matched '{query}' (searched via {backend.value}). Try fewer or broader "
            f"terms, or use obsidian_list_notes to browse."
        )

    if fmt is ResponseFormat.JSON:
        return as_json(
            {
                "query": query,
                "count": len(hits),
                "backend": backend.value,
                "results": [hit.model_dump(exclude_none=True) for hit in hits],
            }
        )

    lines = [f"# Search: '{query}'", "", f"{len(hits)} matching notes (via {backend.value})", ""]
    for hit in hits:
        lines.append(f"## `{hit.path}`")
        for snippet in hit.context:
            lines.append(f"> {snippet}")
        lines.append("")
    return "\n".join(lines).rstrip()


def format_write_result(action: str, path: str, backend: Backend, note: str = "") -> str:
    payload = {"status": "ok", "action": action, "path": path, "backend": backend.value}
    if note:
        payload["note"] = note
    return as_json(payload)
