"""Backend built on the Obsidian Local REST API community plugin.

Preferred when Obsidian is running: search comes from Obsidian's own index, and
notes carry real metadata (resolved tags, links, backlinks) rather than anything
this server had to parse itself.

Endpoints used (plugin v3+):
    GET/PUT/POST/PATCH/DELETE /vault/{path}   file CRUD and surgical patching
    GET    /vault/{folder}/                   directory listing
    POST   /search/simple/?query=&contextLength=
    GET    /tags/                             vault-wide tag list
    GET    /active/                           currently open note
    POST   /open/{path}                       open a note in the UI
    GET    /commands/, POST /commands/{id}/   command palette
"""

from __future__ import annotations

import ssl
from datetime import UTC
from typing import Any
from urllib.parse import quote

import httpx

from ..config import Settings, VaultConfig
from ..errors import (
    BackendUnavailableError,
    NoteNotFoundError,
    ObsidianError,
    UnsupportedOperationError,
)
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

NOTE_JSON = "application/vnd.olrapi.note+json"


class RestBackend(VaultBackend):
    kind = Backend.REST

    def __init__(self, vault: VaultConfig, settings: Settings) -> None:
        if not vault.rest_configured:
            raise ObsidianError(
                f"Vault '{vault.name}' has no REST endpoint configured (needs both a "
                f"rest_base_url and an api_key)."
            )
        self.vault = vault
        self.base_url: str = vault.rest_base_url  # type: ignore[assignment]
        self._settings = settings
        self._client: httpx.AsyncClient | None = None

    # --- client ---------------------------------------------------------
    def _verify(self) -> Any:
        if self.vault.ca_cert:
            return ssl.create_default_context(cafile=self.vault.ca_cert)
        return self.vault.verify_ssl

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.vault.api_key}"},
                timeout=self._settings.request_timeout,
                verify=self._verify(),
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        client = await self._get_client()
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.ConnectError as exc:
            raise BackendUnavailableError(
                f"Could not reach the Obsidian Local REST API at {self.base_url}. Obsidian is "
                f"probably closed or the plugin is disabled. Start Obsidian, or configure "
                f"OBSIDIAN_VAULT_PATH so this server can fall back to direct file access."
            ) from exc
        except ssl.SSLError as exc:
            raise BackendUnavailableError(
                f"TLS handshake failed against {self.base_url}. The plugin uses a self-signed "
                f"certificate — either set OBSIDIAN_CA_CERT to the plugin's .crt file, or set "
                f"OBSIDIAN_VERIFY_SSL=false for 127.0.0.1."
            ) from exc
        except httpx.TimeoutException as exc:
            raise BackendUnavailableError(
                f"Request to {self.base_url} timed out after {self._settings.request_timeout}s. "
                f"Obsidian may be busy indexing; retry, or raise OBSIDIAN_REQUEST_TIMEOUT."
            ) from exc

        _raise_for_status(response, path)
        return response

    # --- availability ----------------------------------------------------
    async def health_check(self) -> bool:
        try:
            client = await self._get_client()
            response = await client.get("/", timeout=3.0)
            return response.status_code < 500
        except Exception:
            return False

    # --- reads -------------------------------------------------------------
    async def list_notes(self, folder: str = "", recursive: bool = False) -> list[NoteSummary]:
        prefix = normalize_vault_path(folder, default_extension="") if folder.strip() else ""
        summaries = await self._list_folder(prefix)
        if not recursive:
            return summaries

        results: list[NoteSummary] = []
        pending = list(summaries)
        while pending:
            entry = pending.pop(0)
            results.append(entry)
            if entry.is_folder:
                pending.extend(await self._list_folder(entry.path.rstrip("/")))
        return sorted(results, key=lambda item: (not item.is_folder, item.path.lower()))

    async def _list_folder(self, prefix: str) -> list[NoteSummary]:
        endpoint = f"/vault/{_encode(prefix)}/" if prefix else "/vault/"
        response = await self._request("GET", endpoint)
        entries = response.json().get("files", [])
        summaries: list[NoteSummary] = []
        for entry in entries:
            is_folder = entry.endswith("/")
            name = entry.rstrip("/")
            summaries.append(
                NoteSummary(
                    path=f"{prefix}/{name}" if prefix else name,
                    is_folder=is_folder,
                )
            )
        return summaries

    async def read_note(self, path: str) -> Note:
        normalised = normalize_vault_path(path)
        response = await self._request(
            "GET", f"/vault/{_encode(normalised)}", headers={"Accept": NOTE_JSON}
        )
        return self._note_from_response(response, normalised)

    def _note_from_response(self, response: httpx.Response, fallback_path: str) -> Note:
        """Build a Note from either the rich note+json payload or raw markdown."""
        content_type = response.headers.get("content-type", "")
        if NOTE_JSON not in content_type:
            content = response.text
            frontmatter, _ = split_frontmatter(content)
            return Note(
                path=response.headers.get("content-location", fallback_path),
                content=content,
                frontmatter=frontmatter,
                tags=extract_tags(content),
                links=extract_links(content),
                source=self.kind,
            )

        payload = response.json()
        content = payload.get("content", "")
        stat = payload.get("stat") or {}
        return Note(
            path=payload.get("path", fallback_path),
            content=content,
            frontmatter=payload.get("frontmatter") or {},
            tags=[str(tag).lstrip("#") for tag in payload.get("tags") or []],
            links=_link_targets(payload.get("links")) or extract_links(content),
            backlinks=_link_targets(payload.get("backlinks")),
            size_bytes=stat.get("size"),
            modified_at=_iso_ms(stat.get("mtime")),
            source=self.kind,
        )

    async def search_notes(
        self, query: str, context_length: int = 100, limit: int = 20
    ) -> list[SearchHit]:
        response = await self._request(
            "POST",
            "/search/simple/",
            params={"query": query, "contextLength": context_length},
        )
        hits: list[SearchHit] = []
        for item in response.json():
            matches = item.get("matches") or []
            contexts = [
                match.get("context", "").replace("\n", " ").strip()
                for match in matches
                if match.get("context")
            ]
            hits.append(
                SearchHit(
                    path=item.get("filename", ""),
                    score=item.get("score"),
                    context=contexts[:5],
                )
            )
        return hits[:limit]

    async def list_tags(self) -> dict[str, int]:
        response = await self._request("GET", "/tags/")
        payload = response.json()
        tags = payload.get("tags", payload)

        counts: dict[str, int] = {}
        if isinstance(tags, dict):
            for tag, count in tags.items():
                counts[str(tag).lstrip("#")] = int(count) if isinstance(count, int) else 0
        else:
            for tag in tags:
                if isinstance(tag, dict):
                    name = str(tag.get("tag", "")).lstrip("#")
                    counts[name] = int(tag.get("count", 0))
                else:
                    counts[str(tag).lstrip("#")] = 0
        return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))

    async def note_exists(self, path: str) -> bool:
        try:
            await self._request("GET", f"/vault/{_encode(normalize_vault_path(path))}")
            return True
        except NoteNotFoundError:
            return False

    # --- writes ------------------------------------------------------------
    async def write_note(self, path: str, content: str) -> None:
        await self._request(
            "PUT",
            f"/vault/{_encode(normalize_vault_path(path))}",
            content=content.encode("utf-8"),
            headers={"Content-Type": "text/markdown"},
        )

    async def append_note(self, path: str, content: str) -> None:
        await self._request(
            "POST",
            f"/vault/{_encode(normalize_vault_path(path))}",
            content=content.encode("utf-8"),
            headers={"Content-Type": "text/markdown"},
        )

    async def patch_note(
        self,
        path: str,
        target_type: PatchTargetType,
        target: str,
        content: str,
        operation: PatchOperation = PatchOperation.APPEND,
    ) -> None:
        await self._request(
            "PATCH",
            f"/vault/{_encode(normalize_vault_path(path))}",
            content=content.encode("utf-8"),
            headers={
                "Content-Type": "text/markdown",
                "Operation": operation.value,
                "Target-Type": target_type.value,
                "Target": quote(target, safe=""),
                "Target-Delimiter": "::",
            },
        )

    async def delete_note(self, path: str) -> None:
        await self._request("DELETE", f"/vault/{_encode(normalize_vault_path(path))}")

    # --- Obsidian-app-only -------------------------------------------------
    async def get_active_note(self) -> Note:
        response = await self._request("GET", "/active/", headers={"Accept": NOTE_JSON})
        return self._note_from_response(response, "(active note)")

    async def open_note(self, path: str) -> None:
        await self._request("POST", f"/open/{_encode(normalize_vault_path(path))}")

    async def list_commands(self) -> list[dict[str, Any]]:
        response = await self._request("GET", "/commands/")
        return response.json().get("commands", [])

    async def run_command(self, command_id: str) -> None:
        await self._request("POST", f"/commands/{quote(command_id, safe='')}/")

    def describe(self) -> dict[str, str | None]:
        return {"backend": self.kind.value, "vault": self.vault.name, "base_url": self.base_url}


# --- helpers --------------------------------------------------------------


def _encode(path: str) -> str:
    return quote(path, safe="/")


def _link_targets(raw: Any) -> list[str]:
    """Normalise the plugin's link payloads, which may be strings or objects."""
    if not raw:
        return []
    targets: list[str] = []
    for item in raw:
        if isinstance(item, str):
            targets.append(item)
        elif isinstance(item, dict):
            value = item.get("link") or item.get("path") or item.get("original")
            if value:
                targets.append(str(value))
    return targets


def _iso_ms(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    from datetime import datetime

    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat(timespec="seconds")


def _raise_for_status(response: httpx.Response, path: str) -> None:
    if response.status_code < 400:
        return

    detail = ""
    try:
        payload = response.json()
        detail = payload.get("message") or payload.get("error") or ""
    except Exception:
        detail = (response.text or "").strip()[:200]

    if response.status_code == 404:
        raise NoteNotFoundError(path.removeprefix("/vault/"))
    if response.status_code in (401, 403):
        raise ObsidianError(
            f"Obsidian rejected the API key (HTTP {response.status_code}). Each vault has "
            f"its own key and its own port — a 401 here usually means this vault's port is "
            f"actually serving a different vault, or the key is stale. Check Obsidian → "
            f"Settings → Local REST API in the vault you expect on this port."
        )
    if response.status_code == 405:
        raise UnsupportedOperationError(
            f"call {path}", "the plugin does not support this method on that endpoint"
        )
    if response.status_code == 400:
        raise ObsidianError(
            f"Obsidian rejected the request (400): {detail or 'no detail provided'}. "
            f"For patches, check that the target heading, block ID, or frontmatter key exists."
        )
    raise ObsidianError(
        f"Obsidian returned HTTP {response.status_code} for {path}. {detail}".strip()
    )
