# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
uv venv && uv pip install -e ".[dev]"     # setup
pytest                                     # run all 40 tests (no Obsidian required)
pytest tests/test_router.py                # run one test file
pytest tests/test_router.py::test_name -v  # run a single test
ruff check obsidian_mcp tests              # lint
npx @modelcontextprotocol/inspector uv --directory . run obsidian-mcp   # manual MCP inspection
```

Use `uv run <cmd>`, never bare `python`/`pip`, per this environment's convention.

## Architecture

FastMCP server exposing Obsidian vault operations as MCP tools, each of which
can be served by two interchangeable backends:

- **REST** (`backends/rest.py`) — talks to the Obsidian Local REST API plugin.
  Only usable while Obsidian is running with that vault open. Provides things
  the filesystem can't: backlinks, active-note, command palette, Obsidian's own
  search ranking.
- **Filesystem** (`backends/filesystem.py`) — reads/writes vault files
  directly. Always available, including headless/SSH, but has no backlinks and
  no app-only operations.

Both implement the abstract contract in `backends/base.py` (`VaultBackend`).
`backends/router.py` (`VaultRouter`) is the dispatcher sitting in front of both:

- Probes REST health once and caches it for `OBSIDIAN_HEALTH_TTL` seconds
  (default 20s), so a closed Obsidian doesn't cost a failed connection per call.
- On a mid-call REST failure (`BackendUnavailableError`), invalidates the cached
  health and retries once on the filesystem. Errors meaning "what you asked for
  doesn't exist" are *not* retried, since falling back would just fail again.
- App-only operations (active note, open note, list/run commands) never fall
  back — they raise `UnsupportedOperationError` telling the caller to start
  Obsidian, rather than silently doing something else.
- Deletes are routed specially: a non-permanent delete always goes through the
  filesystem backend (moves to `.trash`) even when REST is live, because the
  REST plugin's DELETE is unconditional and unrecoverable.
- Every tool's response reports which backend actually served it
  (`Backend.REST` / `Backend.FILESYSTEM`), via the `(result, Backend)` tuple
  most `VaultRouter` methods return.

**Multi-vault layer.** `registry.py` (`VaultRegistry`) holds one `VaultRouter`
per configured vault, built lazily and cached. Vaults are resolved two ways —
an explicit `vault` argument on any tool call, or the session's "current vault"
set by `obsidian_switch_vault` — with the per-call argument always winning.
`config.py` loads vault definitions from, in precedence order: a TOML/JSON file
(`OBSIDIAN_VAULTS_FILE`), inline JSON (`OBSIDIAN_VAULTS`), per-vault env vars
(`OBSIDIAN_VAULT_<NAME>_*`), or legacy single-vault env vars that define one
vault named `default`. Each vault carries its own REST base URL and API key
because the Local REST API plugin is configured per-vault (default port 27124
for every vault — a real collision when running more than one at once).

**Server layer.** `server.py` defines the MCP tools themselves: a Pydantic
input model per tool (all using the shared `STRICT` config —
`extra="forbid"`), a `get_router(vault)` call to reach the right
`VaultRegistry`/`VaultRouter`, then dispatch into the router and format the
result via `formatting.py`. `_sdk.py` is a compatibility shim papering over the
`FastMCP` (SDK 1.x) → `MCPServer` (SDK 2.x) rename so the rest of the codebase
imports one `Server` name regardless of installed SDK version.

**Shared helpers.** `models.py` holds backend-neutral data models
(`Note`, `NoteSummary`, `SearchHit`, `Backend`, `PatchOperation`,
`PatchTargetType`) plus markdown parsing (frontmatter split, tag extraction,
wikilink extraction) used identically by both backends. `errors.py` defines
one exception hierarchy (`ObsidianError` and subclasses) shared across
backends and the router; every message is written to tell the calling agent
what to do next, not just what failed.

### Path safety

`backends/base.py::normalize_vault_path` rejects absolute paths and `..`
traversal outright rather than silently rewriting them — callers must use
vault-relative paths. `.md` is appended automatically when a path has no
extension.

### Read-only mode

`OBSIDIAN_READ_ONLY=true` makes every mutating `VaultRouter` method raise
`ReadOnlyError` before touching either backend — checked centrally in
`_dispatch`/`delete_note`/`run_command`, not duplicated per tool.

## Testing conventions

Tests fake the REST backend (see `tests/test_router.py`) so fallback and
multi-vault routing are exercised without a running Obsidian. `tests/test_filesystem.py`
exercises the filesystem backend directly against a `tmp_path` vault.
`asyncio_mode = "auto"` is set in `pyproject.toml`, so async test functions
don't need `@pytest.mark.asyncio`.
