"""Holds one :class:`VaultRouter` per configured vault.

Two ways to target a vault, deliberately:

* **Per-call** — every tool takes an optional ``vault`` argument. Explicit,
  stateless, and unambiguous when a task spans vaults ("copy this from work to
  personal").
* **Session default** — ``obsidian_switch_vault`` changes which vault unqualified
  calls hit, so a long stretch of work in one vault doesn't need the argument
  repeated.

The per-call argument always wins over the session default. Routers are built
lazily and cached, so an unreachable vault costs nothing until it's used.
"""

from __future__ import annotations

from typing import Any

from .backends.router import VaultRouter
from .config import Settings, VaultConfig


class VaultRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._routers: dict[str, VaultRouter] = {}
        self._current: str = settings.default_vault

    # --- selection ---------------------------------------------------------
    @property
    def current_vault(self) -> str:
        return self._current

    def resolve_config(self, name: str | None = None) -> VaultConfig:
        """Per-call name if given, else the session default."""
        return self.settings.resolve(name or self._current)

    def router(self, name: str | None = None) -> VaultRouter:
        vault = self.resolve_config(name)
        if vault.name not in self._routers:
            self._routers[vault.name] = VaultRouter(vault, self.settings)
        return self._routers[vault.name]

    def switch(self, name: str) -> VaultConfig:
        """Change which vault unqualified calls target. Raises on unknown names."""
        vault = self.settings.resolve(name)
        self._current = vault.name
        return vault

    # --- introspection -----------------------------------------------------
    def list_vaults(self) -> list[dict[str, Any]]:
        return [
            {**config.summary(), "is_current": name == self._current,
             "is_default": name == self.settings.default_vault}
            for name, config in sorted(self.settings.vaults.items())
        ]

    async def status_all(self) -> list[dict[str, Any]]:
        """Probe every vault. Costs one health check per vault with a REST endpoint."""
        results: list[dict[str, Any]] = []
        for name in sorted(self.settings.vaults):
            status = await self.router(name).status()
            status["is_current"] = name == self._current
            results.append(status)
        return results

    async def close(self) -> None:
        for router in self._routers.values():
            await router.close()
        self._routers.clear()
