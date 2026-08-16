"""Direct filesystem access to the vault.

Works whether or not Obsidian is running, which is the whole point of having it
as a fallback. It reimplements search, tag collection, and heading-aware patching
that the plugin would otherwise provide.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import anyio

from ..config import Settings, VaultConfig
from ..errors import InvalidPathError, NoteNotFoundError, ObsidianError
from ..models import (
    Backend,
    Note,
    NoteSummary,
    PatchOperation,
    PatchTargetType,
    SearchHit,
    extract_links,
    extract_tags,
    split_frontmatter,
)
from .base import VaultBackend, normalize_vault_path

SKIP_DIRS = {".obsidian", ".trash", ".git", "node_modules", ".stfolder"}
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
BLOCK_REF_RE = re.compile(r"\s\^([\w-]+)\s*$")


class FilesystemBackend(VaultBackend):
    kind = Backend.FILESYSTEM

    def __init__(self, vault: VaultConfig, settings: Settings) -> None:
        if vault.path is None:
            raise ObsidianError(
                f"Vault '{vault.name}' has no filesystem path configured."
            )
        self.vault = vault
        self.root: Path = vault.path
        self.max_file_bytes = settings.max_file_bytes

    # --- path safety ---------------------------------------------------
    def _resolve(self, path: str, *, default_extension: str = ".md") -> Path:
        relative = normalize_vault_path(path, default_extension=default_extension)
        candidate = (self.root / relative).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise InvalidPathError(
                f"Path '{path}' resolves outside the vault root ({self.root}). "
                f"Only vault-relative paths are allowed."
            ) from exc
        return candidate

    def _relative(self, target: Path) -> str:
        return target.relative_to(self.root).as_posix()

    def _iter_markdown(self) -> list[Path]:
        return [
            p
            for p in self.root.rglob("*.md")
            if not SKIP_DIRS.intersection(p.relative_to(self.root).parts[:-1])
        ]

    # --- availability ---------------------------------------------------
    async def health_check(self) -> bool:
        return await anyio.to_thread.run_sync(self.root.is_dir)

    # --- reads ------------------------------------------------------------
    async def list_notes(self, folder: str = "", recursive: bool = False) -> list[NoteSummary]:
        return await anyio.to_thread.run_sync(self._list_notes_sync, folder, recursive)

    def _list_notes_sync(self, folder: str, recursive: bool) -> list[NoteSummary]:
        base = self.root if not folder.strip() else self._resolve(folder, default_extension="")
        if not base.is_dir():
            raise NoteNotFoundError(folder or "/")

        entries = base.rglob("*") if recursive else base.glob("*")
        results: list[NoteSummary] = []
        for entry in entries:
            parts = entry.relative_to(self.root).parts
            if SKIP_DIRS.intersection(parts):
                continue
            if entry.is_dir():
                results.append(NoteSummary(path=self._relative(entry), is_folder=True))
            elif entry.suffix.lower() == ".md":
                stat = entry.stat()
                results.append(
                    NoteSummary(
                        path=self._relative(entry),
                        is_folder=False,
                        size_bytes=stat.st_size,
                        modified_at=_iso(stat.st_mtime),
                    )
                )
        return sorted(results, key=lambda item: (not item.is_folder, item.path.lower()))

    async def read_note(self, path: str) -> Note:
        return await anyio.to_thread.run_sync(self._read_note_sync, path)

    def _read_note_sync(self, path: str) -> Note:
        target = self._resolve(path)
        if not target.is_file():
            raise NoteNotFoundError(normalize_vault_path(path))
        stat = target.stat()
        if stat.st_size > self.max_file_bytes:
            raise ObsidianError(
                f"'{self._relative(target)}' is {stat.st_size:,} bytes, over the "
                f"{self.max_file_bytes:,} byte limit. Raise OBSIDIAN_MAX_FILE_BYTES or read "
                f"a smaller note."
            )
        content = target.read_text(encoding="utf-8", errors="replace")
        frontmatter, _ = split_frontmatter(content)
        return Note(
            path=self._relative(target),
            content=content,
            frontmatter=frontmatter,
            tags=extract_tags(content),
            links=extract_links(content),
            size_bytes=stat.st_size,
            modified_at=_iso(stat.st_mtime),
            source=self.kind,
        )

    async def search_notes(
        self, query: str, context_length: int = 100, limit: int = 20
    ) -> list[SearchHit]:
        return await anyio.to_thread.run_sync(self._search_sync, query, context_length, limit)

    def _search_sync(self, query: str, context_length: int, limit: int) -> list[SearchHit]:
        terms = [term for term in re.split(r"\s+", query.strip().lower()) if term]
        if not terms:
            return []

        hits: list[SearchHit] = []
        for note_path in self._iter_markdown():
            try:
                content = note_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            lowered = content.lower()
            if not all(term in lowered for term in terms):
                continue

            contexts: list[str] = []
            score = 0.0
            for term in terms:
                start = 0
                while len(contexts) < 5:
                    index = lowered.find(term, start)
                    if index == -1:
                        break
                    score += 1.0
                    contexts.append(_snippet(content, index, len(term), context_length))
                    start = index + len(term)
            # Title matches are what people usually mean; weight them heavily.
            if any(term in note_path.stem.lower() for term in terms):
                score += 10.0

            hits.append(
                SearchHit(path=self._relative(note_path), score=score, context=contexts[:5])
            )

        hits.sort(key=lambda hit: (-(hit.score or 0), hit.path.lower()))
        return hits[:limit]

    async def list_tags(self) -> dict[str, int]:
        return await anyio.to_thread.run_sync(self._list_tags_sync)

    def _list_tags_sync(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for note_path in self._iter_markdown():
            try:
                content = note_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for tag in set(extract_tags(content)):
                counts[tag] = counts.get(tag, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))

    async def note_exists(self, path: str) -> bool:
        target = self._resolve(path)
        return await anyio.to_thread.run_sync(target.is_file)

    # --- writes ---------------------------------------------------------
    async def write_note(self, path: str, content: str) -> None:
        await anyio.to_thread.run_sync(self._write_sync, path, content)

    def _write_sync(self, path: str, content: str) -> None:
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    async def append_note(self, path: str, content: str) -> None:
        await anyio.to_thread.run_sync(self._append_sync, path, content)

    def _append_sync(self, path: str, content: str) -> None:
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        separator = "" if not existing or existing.endswith("\n") else "\n"
        target.write_text(existing + separator + content.rstrip("\n") + "\n", encoding="utf-8")

    async def patch_note(
        self,
        path: str,
        target_type: PatchTargetType,
        target: str,
        content: str,
        operation: PatchOperation = PatchOperation.APPEND,
    ) -> None:
        await anyio.to_thread.run_sync(
            self._patch_sync, path, target_type, target, content, operation
        )

    def _patch_sync(
        self,
        path: str,
        target_type: PatchTargetType,
        target: str,
        content: str,
        operation: PatchOperation,
    ) -> None:
        file_path = self._resolve(path)
        if not file_path.is_file():
            raise NoteNotFoundError(normalize_vault_path(path))
        original = file_path.read_text(encoding="utf-8")

        if target_type is PatchTargetType.FRONTMATTER:
            updated = _patch_frontmatter(original, target, content, operation)
        elif target_type is PatchTargetType.HEADING:
            updated = _patch_heading(original, target, content, operation)
        else:
            updated = _patch_block(original, target, content, operation)

        file_path.write_text(updated, encoding="utf-8")

    async def delete_note(self, path: str) -> None:
        await anyio.to_thread.run_sync(self._delete_sync, path)

    def _delete_sync(self, path: str) -> None:
        target = self._resolve(path)
        if not target.is_file():
            raise NoteNotFoundError(normalize_vault_path(path))
        target.unlink()

    async def trash_note(self, path: str) -> str:
        """Move a note into the vault's ``.trash`` folder instead of deleting it.

        This is what Obsidian's own 'move to trash' does, and it means a mistaken
        delete stays recoverable from inside the app.
        """
        return await anyio.to_thread.run_sync(self._trash_sync, path)

    def _trash_sync(self, path: str) -> str:
        source = self._resolve(path)
        if not source.is_file():
            raise NoteNotFoundError(normalize_vault_path(path))
        trash_dir = self.root / ".trash"
        trash_dir.mkdir(exist_ok=True)

        destination = trash_dir / source.name
        if destination.exists():
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            destination = trash_dir / f"{source.stem}-{stamp}{source.suffix}"
        source.rename(destination)
        return self._relative(destination)

    async def move_note(self, source: str, destination: str, overwrite: bool = False) -> None:
        await anyio.to_thread.run_sync(self._move_sync, source, destination, overwrite)

    def _move_sync(self, source: str, destination: str, overwrite: bool) -> None:
        src = self._resolve(source)
        dst = self._resolve(destination)
        if not src.is_file():
            raise NoteNotFoundError(normalize_vault_path(source))
        if dst.exists() and not overwrite:
            from ..errors import NoteExistsError

            raise NoteExistsError(self._relative(dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)

    def describe(self) -> dict[str, str | None]:
        return {
            "backend": self.kind.value,
            "vault": self.vault.name,
            "vault_path": str(self.root),
        }


# --- patch helpers -------------------------------------------------------


def _patch_frontmatter(
    content: str, key: str, value: str, operation: PatchOperation
) -> str:
    import yaml

    frontmatter, body = split_frontmatter(content)
    parsed_value: object = value
    try:
        loaded = yaml.safe_load(value)
        if loaded is not None:
            parsed_value = loaded
    except yaml.YAMLError:
        pass

    existing = frontmatter.get(key)
    if operation is PatchOperation.REPLACE or existing is None:
        frontmatter[key] = parsed_value
    elif isinstance(existing, list):
        additions = parsed_value if isinstance(parsed_value, list) else [parsed_value]
        frontmatter[key] = (
            additions + existing if operation is PatchOperation.PREPEND else existing + additions
        )
    else:
        pieces = [str(existing), str(parsed_value)]
        if operation is PatchOperation.PREPEND:
            pieces.reverse()
        frontmatter[key] = " ".join(pieces)

    rendered = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).rstrip("\n")
    return f"---\n{rendered}\n---\n{body.lstrip(chr(10))}"


def _patch_heading(content: str, heading: str, addition: str, operation: PatchOperation) -> str:
    """Insert relative to a heading, treating ``Parent::Child`` as a nested path."""
    wanted = [part.strip().lower() for part in heading.split("::") if part.strip()]
    if not wanted:
        raise ObsidianError("Heading target cannot be empty.")

    lines = content.splitlines()
    stack: list[str] = []
    start: int | None = None
    level = 0

    for index, line in enumerate(lines):
        match = HEADING_RE.match(line)
        if not match:
            continue
        depth = len(match.group(1))
        title = match.group(2).strip()
        stack = stack[: depth - 1] + [title.lower()]
        if stack[-len(wanted) :] == wanted:
            start, level = index, depth
            break

    if start is None:
        raise ObsidianError(
            f"Heading '{heading}' not found. Headings are matched by text; use '::' for "
            f"nesting (e.g. 'Log::Today'). Read the note first to see its headings."
        )

    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = HEADING_RE.match(lines[index])
        if match and len(match.group(1)) <= level:
            end = index
            break

    section = lines[start + 1 : end]
    new_lines = addition.rstrip("\n").split("\n")

    if operation is PatchOperation.REPLACE:
        section = new_lines
    elif operation is PatchOperation.PREPEND:
        section = new_lines + section
    else:
        while section and not section[-1].strip():
            section.pop()
        section = section + new_lines

    return "\n".join(lines[: start + 1] + section + [""] + lines[end:]).rstrip("\n") + "\n"


def _patch_block(content: str, block_id: str, addition: str, operation: PatchOperation) -> str:
    """Insert relative to a ``^block-id`` reference."""
    wanted = block_id.lstrip("^")
    lines = content.splitlines()
    for index, line in enumerate(lines):
        match = BLOCK_REF_RE.search(line)
        if match and match.group(1) == wanted:
            new_lines = addition.rstrip("\n").split("\n")
            if operation is PatchOperation.REPLACE:
                lines[index : index + 1] = new_lines
            elif operation is PatchOperation.PREPEND:
                lines[index:index] = new_lines
            else:
                lines[index + 1 : index + 1] = new_lines
            return "\n".join(lines).rstrip("\n") + "\n"

    raise ObsidianError(
        f"Block reference '^{wanted}' not found in this note. Block IDs appear at the end of "
        f"a line as '^some-id'. Read the note first to confirm the ID."
    )


def _snippet(content: str, index: int, match_length: int, context_length: int) -> str:
    half = max(context_length // 2, 10)
    start = max(0, index - half)
    end = min(len(content), index + match_length + half)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    return f"{prefix}{content[start:end].strip()}{suffix}".replace("\n", " ")


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")
