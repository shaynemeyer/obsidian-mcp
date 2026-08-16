"""Router behaviour: preference, fallback, and refusal to fall back."""

from __future__ import annotations

import pytest

from obsidian_mcp.backends.router import VaultRouter
from obsidian_mcp.config import Settings, VaultConfig
from obsidian_mcp.errors import (
    BackendUnavailableError,
    NoteNotFoundError,
    ReadOnlyError,
    UnsupportedOperationError,
)
from obsidian_mcp.models import Backend, Note


@pytest.fixture()
def vault(tmp_path):
    (tmp_path / "Inbox.md").write_text("filesystem copy\n", encoding="utf-8")
    return tmp_path


def _vault_config(vault, **overrides):
    base = {
         "name": "test",
         "path": vault,
         "rest_base_url": "https://127.0.0.1:27124",
         "api_key": "test-key",
     }
    base.update(overrides)
    return VaultConfig(**base)


def _settings(config, **overrides):
    base = {
         "vaults": {config.name: config},
         "default_vault": config.name,
         "health_ttl_seconds": 0,
     }
    base.update(overrides)
    return Settings(**base)


class FakeRest:
    """Stands in for RestBackend with controllable health and failures."""

    kind = Backend.REST
    base_url = "https://127.0.0.1:27124"

    def __init__(self, healthy=True, fail_midflight=False):
        self.healthy = healthy
        self.fail_midflight = fail_midflight
        self.calls: list[str] = []

    async def health_check(self):
        return self.healthy

    async def read_note(self, path):
        self.calls.append(path)
        if self.fail_midflight:
            raise BackendUnavailableError("Obsidian went away")
        return Note(path=path, content="rest copy", source=Backend.REST)

    async def note_exists(self, path):
        return True

    async def close(self):
        return None

    def describe(self):
        return {"backend": self.kind.value, "base_url": self.base_url}


def _router(vault, rest, **overrides):
    config = _vault_config(vault)
    router = VaultRouter(config, _settings(config, **overrides))
    router.rest = rest
    return router


async def test_prefers_rest_when_obsidian_is_up(vault):
    router = _router(vault, FakeRest(healthy=True))
    note, backend = await router.read_note("Inbox.md")
    assert backend is Backend.REST
    assert note.content == "rest copy"


async def test_falls_back_when_obsidian_is_closed(vault):
    rest = FakeRest(healthy=False)
    router = _router(vault, rest)
    note, backend = await router.read_note("Inbox.md")
    assert backend is Backend.FILESYSTEM
    assert note.content.strip() == "filesystem copy"
    assert rest.calls == []  # health probe short-circuits before any real call


async def test_falls_back_when_rest_drops_mid_call(vault):
    router = _router(vault, FakeRest(healthy=True, fail_midflight=True))
    note, backend = await router.read_note("Inbox.md")
    assert backend is Backend.FILESYSTEM
    assert note.content.strip() == "filesystem copy"


async def test_missing_note_is_not_retried_as_a_fallback(vault):
    """A 404 means the note isn't there — retrying on disk just fails slower."""

    class NotFoundRest(FakeRest):
        async def read_note(self, path):
            self.calls.append(path)
            raise NoteNotFoundError(path)

    router = _router(vault, NotFoundRest(healthy=True))
    with pytest.raises(NoteNotFoundError):
        await router.read_note("Ghost.md")


async def test_prefer_rest_false_uses_filesystem_directly(vault):
    rest = FakeRest(healthy=True)
    router = _router(vault, rest, prefer_rest=False)
    _, backend = await router.read_note("Inbox.md")
    assert backend is Backend.FILESYSTEM
    assert rest.calls == []


async def test_app_only_operations_do_not_fall_back(vault):
    router = _router(vault, FakeRest(healthy=False))
    with pytest.raises(UnsupportedOperationError) as exc:
        await router.get_active_note()
    assert "Obsidian" in str(exc.value)


async def test_read_only_blocks_writes(vault):
    router = _router(vault, FakeRest(healthy=False), read_only=True)
    with pytest.raises(ReadOnlyError):
        await router.write_note("Inbox.md", "nope")


async def test_default_delete_trashes_via_filesystem(vault):
    router = _router(vault, FakeRest(healthy=True))
    path, backend = await router.delete_note("Inbox.md", permanent=False)
    assert backend is Backend.FILESYSTEM
    assert path == ".trash/Inbox.md"
    assert (vault / ".trash" / "Inbox.md").exists()


async def test_status_reports_capabilities(vault):
    router = _router(vault, FakeRest(healthy=True))
    status = await router.status()
    assert status["rest_reachable"] is True
    assert status["active_backend"] == "rest"
    assert status["vault_path"] == str(vault)


def test_vault_requires_at_least_one_backend(tmp_path):
    with pytest.raises(ValueError) as exc:
        VaultConfig(name="empty")
    assert "no usable backend" in str(exc.value)


def test_settings_rejects_unknown_default(tmp_path):
    config = VaultConfig(name="a", path=tmp_path)
    with pytest.raises(ValueError) as exc:
        Settings(vaults={"a": config}, default_vault="b")
    assert "not defined" in str(exc.value)
