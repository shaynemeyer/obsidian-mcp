"""Configuration for one or more named Obsidian vaults.

Vaults are defined by whichever of these is present first:

1. ``OBSIDIAN_VAULTS_FILE`` — path to a TOML or JSON file (best for 3+ vaults)
2. ``OBSIDIAN_VAULTS`` — inline JSON
3. ``OBSIDIAN_VAULT_<NAME>_*`` env vars, e.g. ``OBSIDIAN_VAULT_WORK_PATH``
4. Legacy single-vault vars (``OBSIDIAN_VAULT_PATH`` etc.), defining one vault
   named ``default``

Each vault carries its own REST endpoint and API key, because the Local REST API
plugin is configured per-vault: every vault generates its own key, and every
vault defaults to port 27124. Only one process can bind a port, so running two
vaults simultaneously means giving each a distinct port under the plugin's
Advanced Settings. Pointing at the wrong port normally surfaces as a 401 rather
than wrong-vault data, since the keys differ too — see ``VaultRouter.verify_identity``
for a positive check.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .errors import UnknownVaultError

TRUTHY = {"1", "true", "yes", "on"}

# Longest suffixes first so OBSIDIAN_VAULT_WORK_REST_BASE_URL doesn't split wrong.
VAULT_ENV_SUFFIXES = (
    "REST_BASE_URL",
    "DAILY_FORMAT",
    "DAILY_FOLDER",
    "DESCRIPTION",
    "VERIFY_SSL",
    "CA_CERT",
    "API_KEY",
    "PATH",
)
VAULT_ENV_RE = re.compile(
    r"^OBSIDIAN_VAULT_(?P<name>[A-Z0-9][A-Z0-9_]*?)_(?P<field>"
    + "|".join(VAULT_ENV_SUFFIXES)
    + r")$"
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in TRUTHY


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in TRUTHY
    return default


class VaultConfig(BaseModel):
    """Everything specific to a single vault."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    name: str = Field(description="Short identifier used in tool calls, e.g. 'work'")
    path: Path | None = Field(default=None, description="Absolute path to the vault root")
    rest_base_url: str | None = Field(
        default=None, description="e.g. https://127.0.0.1:27124 — unique port per vault"
    )
    api_key: str | None = Field(default=None, description="This vault's own bearer token")
    verify_ssl: bool = False
    ca_cert: str | None = None
    daily_folder: str = "Daily"
    daily_format: str = "%Y-%m-%d"
    description: str = Field(default="", description="Free-text hint for obsidian_list_vaults")

    @model_validator(mode="after")
    def _usable(self) -> VaultConfig:
        if not self.path and not (self.rest_base_url and self.api_key):
            raise ValueError(
                f"Vault '{self.name}' has no usable backend. Give it a path, or both a "
                f"rest_base_url and an api_key."
            )
        if self.path is not None and not self.path.is_dir():
            raise ValueError(f"Vault '{self.name}' path does not exist: {self.path}")
        return self

    @property
    def rest_configured(self) -> bool:
        return bool(self.rest_base_url and self.api_key)

    @property
    def fs_configured(self) -> bool:
        return self.path is not None

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description or None,
            "path": str(self.path) if self.path else None,
            "rest_base_url": self.rest_base_url,
            "backends": [
                backend
                for backend, on in (
                    ("rest", self.rest_configured),
                    ("filesystem", self.fs_configured),
                )
                if on
            ],
        }


class Settings(BaseModel):
    """Global options plus the vault registry."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    vaults: dict[str, VaultConfig] = Field(min_length=1)
    default_vault: str

    prefer_rest: bool = True
    read_only: bool = False
    max_file_bytes: int = Field(default=2_000_000, ge=1024)
    request_timeout: float = Field(default=15.0, ge=1.0, le=120.0)
    health_ttl_seconds: int = Field(default=20, ge=0, le=600)

    @model_validator(mode="after")
    def _default_exists(self) -> Settings:
        if self.default_vault not in self.vaults:
            raise ValueError(
                f"Default vault '{self.default_vault}' is not defined. Known vaults: "
                f"{', '.join(sorted(self.vaults))}."
            )
        return self

    def resolve(self, name: str | None) -> VaultConfig:
        """Look up a vault by name, falling back to the default."""
        key = (name or self.default_vault).strip().lower()
        if key not in self.vaults:
            raise UnknownVaultError(name, list(self.vaults))
        return self.vaults[key]


# --- loading ---------------------------------------------------------------


def _vault_from_mapping(name: str, raw: dict[str, Any]) -> VaultConfig:
    """Build a VaultConfig from a mapping, tolerating snake_case and camelCase."""
    path = raw.get("path") or raw.get("vault_path") or raw.get("vaultPath")
    base_url = raw.get("rest_base_url") or raw.get("restBaseUrl")
    if not base_url and raw.get("port"):
        protocol = raw.get("protocol", "https")
        host = raw.get("host", "127.0.0.1")
        base_url = f"{protocol}://{host}:{raw['port']}"

    return VaultConfig(
        name=name.strip().lower(),
        path=Path(str(path)).expanduser().resolve() if path else None,
        rest_base_url=str(base_url).rstrip("/") if base_url else None,
        api_key=raw.get("api_key") or raw.get("apiKey") or None,
        verify_ssl=_as_bool(raw.get("verify_ssl", raw.get("verifySsl")), False),
        ca_cert=raw.get("ca_cert") or raw.get("caCert") or None,
        daily_folder=raw.get("daily_folder") or raw.get("dailyFolder") or "Daily",
        daily_format=raw.get("daily_format") or raw.get("dailyFormat") or "%Y-%m-%d",
        description=raw.get("description") or "",
    )


def _vaults_from_structure(data: Any, source: str) -> tuple[dict[str, VaultConfig], str | None]:
    """Accept {"vaults": {...}}, {"vaults": [...]}, or a bare mapping/list."""
    default: str | None = None
    if isinstance(data, dict):
        default = data.get("default") or data.get("default_vault")
        entries = data.get("vaults", data)
    else:
        entries = data

    vaults: dict[str, VaultConfig] = {}
    if isinstance(entries, dict):
        for name, raw in entries.items():
            if isinstance(raw, dict):
                vault = _vault_from_mapping(str(name), raw)
                vaults[vault.name] = vault
    elif isinstance(entries, list):
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            name = raw.get("name") or raw.get("id")
            if not name:
                raise ValueError(f"Every vault in {source} needs a 'name' (or 'id').")
            vault = _vault_from_mapping(str(name), raw)
            vaults[vault.name] = vault
    else:
        # ValueError, not TypeError: this rejects malformed config *data* (bad
        # TOML/JSON shape), not a wrong Python type passed by a caller, and every
        # other error in this function is a ValueError for the same reason.
        raise ValueError(f"Could not read vault definitions from {source}.")  # noqa: TRY004

    if not vaults:
        raise ValueError(f"No vaults defined in {source}.")
    return vaults, (str(default).strip().lower() if default else None)


def _load_from_file(path: Path) -> tuple[dict[str, VaultConfig], str | None]:
    if not path.is_file():
        raise ValueError(f"OBSIDIAN_VAULTS_FILE points at a missing file: {path}")
    text = path.read_text(encoding="utf-8")
    data = tomllib.loads(text) if path.suffix.lower() in {".toml", ".tml"} else json.loads(text)
    return _vaults_from_structure(data, source=str(path))


def _load_from_env_prefixes() -> dict[str, VaultConfig]:
    grouped: dict[str, dict[str, Any]] = {}
    for key, value in os.environ.items():
        match = VAULT_ENV_RE.match(key)
        if match and value.strip():
            name = match.group("name").lower()
            grouped.setdefault(name, {})[match.group("field").lower()] = value
    return {name: _vault_from_mapping(name, raw) for name, raw in grouped.items()}


def _load_legacy_single() -> dict[str, VaultConfig]:
    raw: dict[str, Any] = {}
    for env_key, field in (
        ("OBSIDIAN_VAULT_PATH", "path"),
        ("OBSIDIAN_REST_BASE_URL", "rest_base_url"),
        ("OBSIDIAN_API_KEY", "api_key"),
    ):
        if os.environ.get(env_key):
            raw[field] = os.environ[env_key]
    if not raw:
        return {}

    raw["verify_ssl"] = _env_bool("OBSIDIAN_VERIFY_SSL", False)
    raw["ca_cert"] = os.environ.get("OBSIDIAN_CA_CERT") or None
    raw["daily_folder"] = os.environ.get("OBSIDIAN_DAILY_FOLDER", "Daily")
    raw["daily_format"] = os.environ.get("OBSIDIAN_DAILY_FORMAT", "%Y-%m-%d")
    return {"default": _vault_from_mapping("default", raw)}


def load_settings() -> Settings:
    """Build Settings from the environment, trying each source in precedence order."""
    declared_default: str | None = None

    if os.environ.get("OBSIDIAN_VAULTS_FILE"):
        vaults, declared_default = _load_from_file(
            Path(os.environ["OBSIDIAN_VAULTS_FILE"]).expanduser()
        )
    elif os.environ.get("OBSIDIAN_VAULTS"):
        try:
            parsed = json.loads(os.environ["OBSIDIAN_VAULTS"])
        except json.JSONDecodeError as exc:
            raise ValueError(f"OBSIDIAN_VAULTS is not valid JSON: {exc}") from exc
        vaults, declared_default = _vaults_from_structure(parsed, source="OBSIDIAN_VAULTS")
    else:
        vaults = _load_from_env_prefixes() or _load_legacy_single()

    if not vaults:
        raise ValueError(
            "No vaults configured. Set OBSIDIAN_VAULTS_FILE, OBSIDIAN_VAULTS, "
            "OBSIDIAN_VAULT_<NAME>_PATH, or the single-vault OBSIDIAN_VAULT_PATH."
        )

    default = (
        os.environ.get("OBSIDIAN_DEFAULT_VAULT", "").strip().lower()
        or declared_default
        or ("default" if "default" in vaults else min(vaults))
    )

    return Settings(
        vaults=vaults,
        default_vault=default,
        prefer_rest=_env_bool("OBSIDIAN_PREFER_REST", True),
        read_only=_env_bool("OBSIDIAN_READ_ONLY", False),
        max_file_bytes=_env_int("OBSIDIAN_MAX_FILE_BYTES", 2_000_000),
        request_timeout=float(os.environ.get("OBSIDIAN_REQUEST_TIMEOUT", "15")),
        health_ttl_seconds=_env_int("OBSIDIAN_HEALTH_TTL", 20),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
