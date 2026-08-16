"""Multi-vault configuration loading and registry routing."""

from __future__ import annotations

import json

import pytest

from obsidian_mcp.config import Settings, VaultConfig, load_settings
from obsidian_mcp.errors import UnknownVaultError
from obsidian_mcp.registry import VaultRegistry


@pytest.fixture()
def two_vaults(tmp_path):
    work = tmp_path / "work"
    personal = tmp_path / "personal"
    for root in (work, personal):
        root.mkdir()
        (root / "Note.md").write_text(f"# {root.name}\n", encoding="utf-8")
    return work, personal


@pytest.fixture()
def clean_env(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("OBSIDIAN_"):
            monkeypatch.delenv(key, raising=False)
    return monkeypatch


# --- loading ---------------------------------------------------------------


def test_legacy_single_vault_vars_still_work(clean_env, two_vaults):
    work, _ = two_vaults
    clean_env.setenv("OBSIDIAN_VAULT_PATH", str(work))
    settings = load_settings()
    assert list(settings.vaults) == ["default"]
    assert settings.default_vault == "default"
    assert settings.resolve(None).path == work


def test_per_vault_env_prefixes(clean_env, two_vaults):
    work, personal = two_vaults
    clean_env.setenv("OBSIDIAN_VAULT_WORK_PATH", str(work))
    clean_env.setenv("OBSIDIAN_VAULT_WORK_REST_BASE_URL", "https://127.0.0.1:27125")
    clean_env.setenv("OBSIDIAN_VAULT_WORK_API_KEY", "k1")
    clean_env.setenv("OBSIDIAN_VAULT_PERSONAL_PATH", str(personal))

    settings = load_settings()
    assert set(settings.vaults) == {"work", "personal"}
    # The REST_BASE_URL suffix must not be mistaken for part of the vault name.
    assert settings.vaults["work"].rest_base_url == "https://127.0.0.1:27125"
    assert settings.vaults["personal"].rest_configured is False


def test_inline_json_with_explicit_default(clean_env, two_vaults):
    work, personal = two_vaults
    clean_env.setenv(
        "OBSIDIAN_VAULTS",
        json.dumps(
            {
                "default": "personal",
                "vaults": {
                    "work": {"path": str(work), "port": 27125, "api_key": "k1"},
                    "personal": {"path": str(personal)},
                },
            }
        ),
    )
    settings = load_settings()
    assert settings.default_vault == "personal"
    # host/port shorthand expands into a base URL
    assert settings.vaults["work"].rest_base_url == "https://127.0.0.1:27125"


def test_toml_file_and_env_default_override(clean_env, two_vaults, tmp_path):
    work, personal = two_vaults
    config = tmp_path / "vaults.toml"
    config.write_text(
        f'default = "work"\n\n'
        f'[vaults.work]\npath = "{work}"\n\n'
        f'[vaults.personal]\npath = "{personal}"\ndaily_folder = "Journal"\n',
        encoding="utf-8",
    )
    clean_env.setenv("OBSIDIAN_VAULTS_FILE", str(config))
    clean_env.setenv("OBSIDIAN_DEFAULT_VAULT", "personal")

    settings = load_settings()
    assert settings.default_vault == "personal"  # env beats the file
    assert settings.vaults["personal"].daily_folder == "Journal"


def test_list_form_requires_names(clean_env, two_vaults):
    work, _ = two_vaults
    clean_env.setenv("OBSIDIAN_VAULTS", json.dumps([{"path": str(work)}]))
    with pytest.raises(ValueError, match="needs a 'name'"):
        load_settings()


def test_no_configuration_is_an_actionable_error(clean_env):
    with pytest.raises(ValueError, match="No vaults configured"):
        load_settings()


# --- registry --------------------------------------------------------------


def _registry(two_vaults):
    work, personal = two_vaults
    settings = Settings(
        vaults={
            "work": VaultConfig(name="work", path=work),
            "personal": VaultConfig(name="personal", path=personal),
        },
        default_vault="personal",
    )
    return VaultRegistry(settings)


async def test_unqualified_calls_hit_the_current_vault(two_vaults):
    registry = _registry(two_vaults)
    note, _ = await registry.router().read_note("Note.md")
    assert "personal" in note.content


async def test_per_call_vault_overrides_the_current_one(two_vaults):
    registry = _registry(two_vaults)
    note, _ = await registry.router("work").read_note("Note.md")
    assert "work" in note.content
    assert registry.current_vault == "personal"  # unchanged by a per-call override


async def test_switch_changes_the_default_target(two_vaults):
    registry = _registry(two_vaults)
    registry.switch("work")
    note, _ = await registry.router().read_note("Note.md")
    assert "work" in note.content


async def test_switch_to_unknown_vault_lists_the_real_ones(two_vaults):
    registry = _registry(two_vaults)
    with pytest.raises(UnknownVaultError) as exc:
        registry.switch("archive")
    assert "'personal'" in str(exc.value) and "'work'" in str(exc.value)
    assert registry.current_vault == "personal"  # failed switch leaves state alone


async def test_routers_are_cached_per_vault(two_vaults):
    registry = _registry(two_vaults)
    assert registry.router("work") is registry.router("work")
    assert registry.router("work") is not registry.router("personal")


async def test_vaults_are_isolated_from_each_other(two_vaults):
    work, personal = two_vaults
    registry = _registry(two_vaults)
    await registry.router("work").write_note("OnlyWork.md", "# scoped\n")

    assert (work / "OnlyWork.md").exists()
    assert not (personal / "OnlyWork.md").exists()


async def test_listing_marks_current_and_default(two_vaults):
    registry = _registry(two_vaults)
    registry.switch("work")
    listed = {entry["name"]: entry for entry in registry.list_vaults()}
    assert listed["work"]["is_current"] is True
    assert listed["personal"]["is_default"] is True
    assert listed["personal"]["is_current"] is False
