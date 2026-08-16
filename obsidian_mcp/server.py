#!/usr/bin/env python3
"""FastMCP server for Obsidian vaults.

Prefers the Obsidian Local REST API plugin (real search index, resolved links and
backlinks, command palette) and falls back to direct filesystem access whenever
Obsidian isn't running. Every tool reports which backend served it, so the caller
always knows whether it is seeing Obsidian's view or the raw files.
"""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ._sdk import Server, annotations
from .backends.router import VaultRouter
from .config import Settings, get_settings
from .errors import NoteExistsError
from .formatting import (
    as_json,
    format_listing,
    format_note,
    format_search,
    format_write_result,
    handle_error,
)
from .models import PatchOperation, PatchTargetType, ResponseFormat
from .registry import VaultRegistry

logging.basicConfig(
    level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("obsidian_mcp")

mcp = Server("obsidian_mcp")

_registry: VaultRegistry | None = None


def get_registry() -> VaultRegistry:
    """Lazily build the registry so import never fails on missing configuration."""
    global _registry
    if _registry is None:
        _registry = VaultRegistry(get_settings())
    return _registry


def set_registry(registry: VaultRegistry) -> None:
    """Injection point for tests."""
    global _registry
    _registry = registry


def get_router(vault: str | None = None) -> VaultRouter:
    """Router for the named vault, or the session's current vault."""
    return get_registry().router(vault)


# --------------------------------------------------------------------------
# Input models
# --------------------------------------------------------------------------

STRICT = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")


class VaultOnlyInput(BaseModel):
    """For tools whose only parameter is which vault to act on."""

    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault.",
        max_length=100,
    )


VAULT_ONLY_INPUT = VaultOnlyInput()


class StatusInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="One vault to check. Omit to check every configured vault.",
        max_length=100,
    )
    verify: bool = Field(
        default=False,
        description="Cross-check that each vault's REST port really serves the vault at its "
        "configured path. Costs an extra listing per vault.",
    )
    response_format: ResponseFormat = ResponseFormat.JSON


STATUS_INPUT = StatusInput()


class SwitchVaultInput(BaseModel):
    model_config = STRICT

    vault: str = Field(
        description="Name of the vault to make current, from obsidian_list_vaults",
        min_length=1,
        max_length=100,
    )


class ListNotesInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    folder: str = Field(
        default="",
        description="Vault-relative folder to list, e.g. 'Projects' or 'Projects/Active'. "
        "Empty string lists the vault root.",
        max_length=500,
    )
    recursive: bool = Field(default=False, description="Include every nested subfolder")
    response_format: ResponseFormat = ResponseFormat.MARKDOWN


class ReadNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(
        description="Vault-relative note path, e.g. 'Projects/NicheFinder.md'. The '.md' "
        "extension is added automatically if omitted.",
        min_length=1,
        max_length=500,
    )
    include_content: bool = Field(
        default=True,
        description="Set false for metadata only (tags, frontmatter, links) without the body",
    )
    response_format: ResponseFormat = ResponseFormat.MARKDOWN


class SearchNotesInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    query: str = Field(
        description="Text to search for, e.g. 'bedrock inference profile'. All terms must "
        "appear in a note for it to match.",
        min_length=1,
        max_length=500,
    )
    context_length: int = Field(
        default=100, description="Characters of surrounding context per match", ge=10, le=1000
    )
    limit: int = Field(default=20, description="Maximum notes to return", ge=1, le=100)
    response_format: ResponseFormat = ResponseFormat.MARKDOWN

    @field_validator("query")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Query cannot be empty or whitespace only")
        return value.strip()


class WriteNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(
        description="Vault-relative path to create or replace", min_length=1, max_length=500
    )
    content: str = Field(description="Full markdown content, including any YAML frontmatter")
    overwrite: bool = Field(
        default=False,
        description="Required to replace an existing note. Without it, an existing note is "
        "left untouched and an error is returned.",
    )


class AppendNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(
        description="Vault-relative path; created if it does not exist",
        min_length=1,
        max_length=500,
    )
    content: str = Field(description="Markdown to append at the end of the note", min_length=1)


class PatchNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(
        description="Vault-relative path to an existing note", min_length=1, max_length=500
    )
    target_type: PatchTargetType = Field(
        description="'heading' to target a section, 'block' for a '^block-id', "
        "'frontmatter' for a YAML key"
    )
    target: str = Field(
        description="The heading text (use '::' for nesting, e.g. 'Log::2026-08-16'), the "
        "block ID without '^', or the frontmatter key",
        min_length=1,
        max_length=300,
    )
    content: str = Field(description="Markdown to insert, or the value for a frontmatter key")
    operation: PatchOperation = Field(
        default=PatchOperation.APPEND, description="Where to place the content at the target"
    )


class MoveNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    source: str = Field(description="Current vault-relative path", min_length=1, max_length=500)
    destination: str = Field(description="New vault-relative path", min_length=1, max_length=500)
    overwrite: bool = Field(default=False, description="Replace the destination if it exists")


class DeleteNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(description="Vault-relative path to delete", min_length=1, max_length=500)
    permanent: bool = Field(
        default=False,
        description="False (default) moves the note to the vault's .trash folder so it stays "
        "recoverable from Obsidian. True deletes it outright and cannot be undone.",
    )


class DailyNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    content: str = Field(description="Markdown to append to the daily note", min_length=1)
    day: str | None = Field(
        default=None,
        description="ISO date (YYYY-MM-DD) for a specific day. Defaults to today.",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    )
    heading: str | None = Field(
        default=None,
        description="Append under this heading instead of the end of the note. The heading "
        "must already exist.",
        max_length=300,
    )


class OpenNoteInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    path: str = Field(
        description="Vault-relative path to open in Obsidian", min_length=1, max_length=500
    )


class RunCommandInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )

    command_id: str = Field(
        description="Command ID from obsidian_list_commands, e.g. 'editor:toggle-fold'",
        min_length=1,
        max_length=200,
    )


class EmptyInput(BaseModel):
    model_config = STRICT

    vault: str | None = Field(
        default=None,
        description="Which vault to target, e.g. 'work'. Omit to use the current vault "
        "(see obsidian_list_vaults).",
        max_length=100,
    )
    response_format: ResponseFormat = ResponseFormat.MARKDOWN


EMPTY_INPUT = EmptyInput()



# --------------------------------------------------------------------------
# Vault selection
# --------------------------------------------------------------------------


@mcp.tool(
    name="obsidian_list_vaults",
    annotations=annotations(
        title="List Configured Vaults",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_list_vaults() -> str:
    """List every configured vault, showing which one unqualified calls will hit.

    Reads configuration only — it does not contact Obsidian, so it is cheap and
    safe to call first when you are unsure which vaults exist. For live
    reachability, use obsidian_backend_status.

    Returns:
        str: JSON of the shape
        {"current_vault": str, "count": int,
         "vaults": [{"name": str, "description": str|null, "path": str|null,
                     "rest_base_url": str|null, "backends": ["rest"|"filesystem"],
                     "is_current": bool, "is_default": bool}]}
        On failure: "Error: <actionable message>"
    """
    try:
        registry = get_registry()
        vaults = registry.list_vaults()
        return as_json(
            {"current_vault": registry.current_vault, "count": len(vaults), "vaults": vaults}
        )
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_switch_vault",
    annotations=annotations(
        title="Switch Current Vault",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_switch_vault(params: SwitchVaultInput) -> str:
    """Change which vault subsequent unqualified tool calls target.

    Changes this server session only — nothing in any vault is modified, and
    Obsidian's own open vault is unaffected. Prefer passing `vault` directly on a
    tool call for one-off access; switch when a long stretch of work lives in one
    vault. A `vault` argument on an individual call always overrides this.

    Args:
        params (SwitchVaultInput):
            - vault (str): Name of the vault to make current

    Returns:
        str: JSON of the shape
        {"status": "ok", "current_vault": str, "previous_vault": str,
         "path": str|null, "rest_base_url": str|null,
         "backends": ["rest"|"filesystem"]}
        On failure: "Error: Unknown vault '<name>'. Configured vaults: ..."
    """
    try:
        registry = get_registry()
        previous = registry.current_vault
        vault = registry.switch(params.vault)
        return as_json(
            {
                "status": "ok",
                "current_vault": vault.name,
                "previous_vault": previous,
                **vault.summary(),
            }
        )
    except Exception as exc:
        return handle_error(exc)


# --------------------------------------------------------------------------
# Read tools
# --------------------------------------------------------------------------



@mcp.tool(
    name="obsidian_list_notes",
    annotations=annotations(
        title="List Obsidian Notes",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_list_notes(params: ListNotesInput) -> str:
    """List notes and folders in the vault, optionally scoped to one folder.

    Use this to discover the vault's structure before reading or writing. For
    finding a note by its contents, obsidian_search_notes is faster.

    Args:
        params (ListNotesInput):
            - folder (str): Vault-relative folder, empty for the root
            - recursive (bool): Walk nested folders too
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Markdown list, or JSON of the shape
        {"folder": str, "count": int, "backend": "rest"|"filesystem",
         "entries": [{"path": str, "is_folder": bool, "size_bytes": int,
                      "modified_at": str}]}
        On failure: "Error: <actionable message>"
    """
    try:
        entries, backend = await get_router(params.vault).list_notes(
            params.folder, params.recursive
        )
        return format_listing(entries, params.folder, backend, params.response_format)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_read_note",
    annotations=annotations(
        title="Read Obsidian Note",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_read_note(params: ReadNoteInput) -> str:
    """Read a note's content plus its tags, frontmatter, and links.

    Backlinks are only populated when Obsidian is running, since they come from
    Obsidian's own link index.

    Args:
        params (ReadNoteInput):
            - path (str): Vault-relative path, '.md' optional
            - include_content (bool): False for metadata only
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Markdown rendering, or JSON of the shape
        {"path": str, "content": str, "frontmatter": object, "tags": [str],
         "links": [str], "backlinks": [str], "size_bytes": int,
         "modified_at": str, "source": "rest"|"filesystem"}
        On failure: "Error: <actionable message>"
    """
    try:
        note, _ = await get_router(params.vault).read_note(params.path)
        return format_note(note, params.response_format, params.include_content)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_search_notes",
    annotations=annotations(
        title="Search Obsidian Notes",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_search_notes(params: SearchNotesInput) -> str:
    """Full-text search across the vault, returning matching notes with context.

    When Obsidian is running this uses its native search index and results are
    ranked the way they would be in the app. Otherwise it falls back to scanning
    files directly, which matches all terms as substrings.

    Args:
        params (SearchNotesInput):
            - query (str): Search text; all terms must be present to match
            - context_length (int): Characters of context per match, 10-1000
            - limit (int): Maximum notes returned, 1-100
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Markdown results, or JSON of the shape
        {"query": str, "count": int, "backend": "rest"|"filesystem",
         "results": [{"path": str, "score": float, "context": [str]}]}
        On no matches: a message suggesting broader terms.
        On failure: "Error: <actionable message>"
    """
    try:
        hits, backend = await get_router(params.vault).search_notes(
            params.query, params.context_length, params.limit
        )
        return format_search(hits, params.query, backend, params.response_format)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_list_tags",
    annotations=annotations(
        title="List Obsidian Tags",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_list_tags(params: EmptyInput = EMPTY_INPUT) -> str:
    """List every tag in the vault with how many notes use it.

    Useful for orienting in an unfamiliar vault, or checking which tag spelling
    is already in use before adding a new one.

    Args:
        params (EmptyInput):
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Markdown table, or JSON of the shape
        {"count": int, "backend": "rest"|"filesystem", "tags": {"<tag>": int}}
        Tag names have no leading '#'. Counts may be 0 when the REST backend
        reports tags without usage data.
        On failure: "Error: <actionable message>"
    """
    try:
        tags, backend = await get_router(params.vault).list_tags()
        if params.response_format is ResponseFormat.JSON:
            return as_json({"count": len(tags), "backend": backend.value, "tags": tags})
        if not tags:
            return "No tags found in this vault."
        lines = [
            f"# Tags ({len(tags)}) — via {backend.value}",
            "",
            "| Tag | Notes |",
            "| --- | --- |",
        ]
        lines += [f"| #{tag} | {count} |" for tag, count in tags.items()]
        return "\n".join(lines)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_get_active_note",
    annotations=annotations(
        title="Get Active Obsidian Note",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_get_active_note(params: EmptyInput = EMPTY_INPUT) -> str:
    """Read whichever note is currently open in the Obsidian window.

    Requires Obsidian to be running with the Local REST API plugin — there is no
    filesystem equivalent of "the active note".

    Args:
        params (EmptyInput):
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Same shape as obsidian_read_note.
        On failure: "Error: Cannot read the active note: <reason>"
    """
    try:
        note = await get_router(params.vault).get_active_note()
        return format_note(note, params.response_format)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_backend_status",
    annotations=annotations(
        title="Obsidian Backend Status",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_backend_status(params: StatusInput = STATUS_INPUT) -> str:
    """Report, per vault, which backend is live and which capabilities are usable.

    Call this first when a tool fails with a connectivity error, or when you need
    to know whether backlinks, the active note, and commands work right now. With
    no vault named it probes every configured vault.

    Set verify=true to cross-check that each vault's REST port is really serving
    the vault at its configured path. Worth doing after adding a vault or changing
    ports, since every vault's plugin defaults to port 27124 and they collide.

    Args:
        params (StatusInput):
            - vault (Optional[str]): One vault to check; omit to check all
            - verify (bool): Also cross-check REST endpoint against vault path
            - response_format (str): unused; JSON is always returned

    Returns:
        str: JSON of the shape
        {"current_vault": str, "read_only": bool,
         "vaults": [{"vault": str, "rest_configured": bool, "rest_reachable": bool,
                     "rest_base_url": str|null, "filesystem_configured": bool,
                     "vault_path": str|null, "active_backend": "rest"|"filesystem",
                     "obsidian_only_features_available": bool, "is_current": bool,
                     "identity": {...}}]}
        On failure: "Error: <actionable message>"
    """
    try:
        registry = get_registry()
        if params.vault:
            statuses = [await registry.router(params.vault).status()]
            statuses[0]["is_current"] = params.vault.lower() == registry.current_vault
        else:
            statuses = await registry.status_all()

        if params.verify:
            for status in statuses:
                status["identity"] = await registry.router(status["vault"]).verify_identity()

        return as_json(
            {
                "current_vault": registry.current_vault,
                "read_only": registry.settings.read_only,
                "vaults": statuses,
            }
        )
    except Exception as exc:
        return handle_error(exc)


# --------------------------------------------------------------------------
# Write tools
# --------------------------------------------------------------------------


@mcp.tool(
    name="obsidian_write_note",
    annotations=annotations(
        title="Write Obsidian Note",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_write_note(params: WriteNoteInput) -> str:
    """Create a note, or fully replace an existing one.

    This overwrites the entire file. To add to a note without losing what is
    already there, use obsidian_append_to_note or obsidian_patch_note instead.
    Parent folders are created as needed.

    Args:
        params (WriteNoteInput):
            - path (str): Vault-relative path
            - content (str): Complete markdown content
            - overwrite (bool): Required to replace an existing note

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "created"|"replaced", "path": str,
         "backend": "rest"|"filesystem"}
        On failure: "Error: <actionable message>"
    """
    try:
        router = get_router(params.vault)
        existed = await router.note_exists(params.path)
        if existed and not params.overwrite:
            raise NoteExistsError(params.path)
        _, backend = await router.write_note(params.path, params.content)
        return format_write_result("replaced" if existed else "created", params.path, backend)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_append_to_note",
    annotations=annotations(
        title="Append to Obsidian Note",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
async def obsidian_append_to_note(params: AppendNoteInput) -> str:
    """Add markdown to the end of a note, creating the note if it does not exist.

    Safe by design: nothing already in the note is modified. Repeated calls
    append repeatedly.

    Args:
        params (AppendNoteInput):
            - path (str): Vault-relative path
            - content (str): Markdown to append

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "appended", "path": str,
         "backend": "rest"|"filesystem"}
        On failure: "Error: <actionable message>"
    """
    try:
        _, backend = await get_router(params.vault).append_note(params.path, params.content)
        return format_write_result("appended", params.path, backend)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_patch_note",
    annotations=annotations(
        title="Patch Obsidian Note Section",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
async def obsidian_patch_note(params: PatchNoteInput) -> str:
    """Insert content at a specific heading, block reference, or frontmatter key.

    This is the surgical option: it edits one section and leaves the rest of the
    note byte-for-byte unchanged. Read the note first to confirm the target
    exists — a missing heading or block ID is an error, not a silent no-op.

    Args:
        params (PatchNoteInput):
            - path (str): Vault-relative path to an existing note
            - target_type (str): 'heading', 'block', or 'frontmatter'
            - target (str): Heading text ('::' separates nesting levels), block
              ID without '^', or frontmatter key
            - content (str): Markdown to insert, or the frontmatter value
            - operation (str): 'append', 'prepend', or 'replace'

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "patched", "path": str,
         "backend": "rest"|"filesystem"}
        On failure: "Error: <actionable message>", including when the target
        heading or block ID does not exist.

    Examples:
        - Add today's entry under a Log heading -> target_type='heading',
          target='Log', operation='append'
        - Set a status field -> target_type='frontmatter', target='status',
          content='active', operation='replace'
    """
    try:
        _, backend = await get_router(params.vault).patch_note(
            params.path, params.target_type, params.target, params.content, params.operation
        )
        return format_write_result("patched", params.path, backend)
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_append_to_daily_note",
    annotations=annotations(
        title="Append to Daily Note",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
async def obsidian_append_to_daily_note(params: DailyNoteInput) -> str:
    """Append to the daily note for today or a given date, creating it if needed.

    The daily note path is built from OBSIDIAN_DAILY_FOLDER and
    OBSIDIAN_DAILY_FORMAT, so it works whether or not Obsidian is running.

    Args:
        params (DailyNoteInput):
            - content (str): Markdown to append
            - day (Optional[str]): ISO date 'YYYY-MM-DD'; defaults to today
            - heading (Optional[str]): Append under an existing heading instead
              of at the end of the note

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "appended"|"patched", "path": str,
         "backend": "rest"|"filesystem", "note": str}
        On failure: "Error: <actionable message>"
    """
    try:
        registry = get_registry()
        vault = registry.resolve_config(params.vault)
        # Daily notes are keyed by the local calendar day, matching Obsidian's own
        # daily-notes behavior, so this intentionally uses local time, not UTC.
        target_day = date.fromisoformat(params.day) if params.day else datetime.now().astimezone().date()
        filename = target_day.strftime(vault.daily_format) + ".md"
        folder = vault.daily_folder.strip("/")
        path = f"{folder}/{filename}" if folder else filename

        router = registry.router(params.vault)
        if params.heading:
            _, backend = await router.patch_note(
                path, PatchTargetType.HEADING, params.heading, params.content, PatchOperation.APPEND
            )
            return format_write_result(
                "patched", path, backend, f"under heading '{params.heading}'"
            )

        _, backend = await router.append_note(path, params.content)
        return format_write_result(
            "appended", path, backend, f"daily note for {target_day.isoformat()}"
        )
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_move_note",
    annotations=annotations(
        title="Move or Rename Obsidian Note",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
async def obsidian_move_note(params: MoveNoteInput) -> str:
    """Move or rename a note, creating destination folders as needed.

    Wikilinks elsewhere in the vault are NOT rewritten — Obsidian only updates
    links when the move happens inside the app. Search for links to the old name
    afterwards if that matters.

    Args:
        params (MoveNoteInput):
            - source (str): Current vault-relative path
            - destination (str): New vault-relative path
            - overwrite (bool): Replace the destination if it exists

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "moved", "path": str,
         "backend": "rest"|"filesystem", "note": str}
        On failure: "Error: <actionable message>"
    """
    try:
        _, backend = await get_router(params.vault).move_note(
            params.source, params.destination, params.overwrite
        )
        return format_write_result(
            "moved", params.destination, backend, f"from '{params.source}'; wikilinks not rewritten"
        )
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_delete_note",
    annotations=annotations(
        title="Delete Obsidian Note",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_delete_note(params: DeleteNoteInput) -> str:
    """Delete a note, by default into the vault's .trash folder.

    A default delete is recoverable: the note moves to '.trash' inside the vault
    and can be restored from Obsidian. Pass permanent=true only when the note
    should be unrecoverable.

    Args:
        params (DeleteNoteInput):
            - path (str): Vault-relative path to delete
            - permanent (bool): True deletes outright and cannot be undone

    Returns:
        str: JSON of the shape
        {"status": "ok", "action": "trashed"|"deleted", "path": str,
         "backend": "rest"|"filesystem", "note": str}
        where path is the .trash location for a recoverable delete.
        On failure: "Error: <actionable message>"
    """
    try:
        result_path, backend = await get_router(params.vault).delete_note(
            params.path, params.permanent
        )
        if params.permanent:
            return format_write_result(
                "deleted", result_path, backend, "permanent; not recoverable"
            )
        return format_write_result(
            "trashed", result_path, backend, f"'{params.path}' moved to vault trash"
        )
    except Exception as exc:
        return handle_error(exc)


# --------------------------------------------------------------------------
# Obsidian app control
# --------------------------------------------------------------------------


@mcp.tool(
    name="obsidian_open_note",
    annotations=annotations(
        title="Open Note in Obsidian",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_open_note(params: OpenNoteInput) -> str:
    """Bring a note up in the Obsidian window.

    Changes what the user sees but not the vault's contents. Requires Obsidian
    to be running with the Local REST API plugin.

    Args:
        params (OpenNoteInput):
            - path (str): Vault-relative path to open

    Returns:
        str: JSON {"status": "ok", "action": "opened", "path": str, "backend": "rest"}
        On failure: "Error: <actionable message>"
    """
    try:
        await get_router(params.vault).open_note(params.path)
        return as_json({"status": "ok", "action": "opened", "path": params.path, "backend": "rest"})
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_list_commands",
    annotations=annotations(
        title="List Obsidian Commands",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def obsidian_list_commands(params: VaultOnlyInput = VAULT_ONLY_INPUT) -> str:
    """List every command in Obsidian's command palette, with IDs for running them.

    Requires Obsidian to be running with the Local REST API plugin.

    Returns:
        str: JSON of the shape
        {"count": int, "commands": [{"id": str, "name": str}]}
        On failure: "Error: <actionable message>"

    Args:
        params (VaultOnlyInput):
            - vault (Optional[str]): Which vault's Obsidian window to query
    """
    try:
        commands = await get_router(params.vault).list_commands()
        return as_json({"count": len(commands), "commands": commands})
    except Exception as exc:
        return handle_error(exc)


@mcp.tool(
    name="obsidian_run_command",
    annotations=annotations(
        title="Run Obsidian Command",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
async def obsidian_run_command(params: RunCommandInput) -> str:
    """Run a command from Obsidian's command palette by ID.

    Effects depend entirely on the command — some only change the view, others
    modify notes or invoke other plugins. Check obsidian_list_commands for valid
    IDs and prefer a specific tool when one exists.

    Args:
        params (RunCommandInput):
            - command_id (str): ID from obsidian_list_commands

    Returns:
        str: JSON {"status": "ok", "action": "executed", "command_id": str, "backend": "rest"}
        On failure: "Error: <actionable message>"
    """
    try:
        await get_router(params.vault).run_command(params.command_id)
        return as_json(
            {
                "status": "ok",
                "action": "executed",
                "command_id": params.command_id,
                "backend": "rest",
            }
        )
    except Exception as exc:
        return handle_error(exc)


# --------------------------------------------------------------------------


def main() -> None:
    """Entry point for stdio transport."""
    try:
        settings: Settings = get_settings()
    except Exception as exc:  # configuration errors should be loud and immediate
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    logger.info(
        "obsidian_mcp starting — %d vault(s): %s | default=%s read_only=%s",
        len(settings.vaults),
        ", ".join(sorted(settings.vaults)),
        settings.default_vault,
        settings.read_only,
    )
    mcp.run()


if __name__ == "__main__":
    main()
