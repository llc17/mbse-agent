"""Domain registry and automatic project-to-pack routing for V15 MBSE.

Design invariants:
- Purely domain-agnostic: imports ONLY ``packs.protocol`` and ``mbse_core.runtime.project_store``.
- ZERO imports from ``v14_*`` or any concrete domain pack.
"""

from __future__ import annotations

from pathlib import Path

from mbse_core.runtime.project_store import (
    ProjectManifest,
    read_project_manifest,
)
from packs.protocol import DomainPack, PackDescriptor


class UnknownDomainError(KeyError):
    """Raised when a requested domain ID is not registered."""


class DomainRegistry:
    """In-memory registry mapping ``domain_id`` -> ``DomainPack`` instances."""

    def __init__(self) -> None:
        self._packs: dict[str, DomainPack] = {}

    def register(self, pack: DomainPack, *, replace: bool = False) -> None:
        if not isinstance(pack, DomainPack):
            raise TypeError(f"注册对象未实现 DomainPack 协议：{type(pack).__name__}")
        domain_id = str(pack.domain_id).strip()
        if not domain_id:
            raise ValueError("DomainPack.domain_id 不能为空。")
        if domain_id in self._packs and not replace:
            raise ValueError(f"领域包已注册（若需覆盖请传 replace=True）：{domain_id}")
        self._packs[domain_id] = pack

    def has(self, domain_id: str) -> bool:
        return str(domain_id).strip() in self._packs

    def get(self, domain_id: str) -> DomainPack:
        key = str(domain_id).strip()
        if key not in self._packs:
            available = ", ".join(sorted(self._packs)) or "(空)"
            raise UnknownDomainError(f"未注册的领域：{key!r}（当前可用领域：{available}）")
        return self._packs[key]

    def domain_ids(self) -> list[str]:
        return sorted(self._packs)

    def list_domains(self) -> list[PackDescriptor]:
        return [self._packs[key].descriptor for key in sorted(self._packs)]

    def default_domain_id(self) -> str:
        if "stair_climber" in self._packs:
            return "stair_climber"
        ids = self.domain_ids()
        if not ids:
            raise UnknownDomainError("当前未注册任何领域包。")
        return ids[0]

    def resolve_for_project(
        self,
        project_dir: Path | str,
        *,
        allow_legacy_fallback: bool = True,
    ) -> tuple[DomainPack, ProjectManifest]:
        """Identify a project's domain from ``project.json`` (or read-only fallback) and return its pack."""
        manifest = read_project_manifest(
            project_dir,
            allow_legacy_fallback=allow_legacy_fallback,
        )
        pack = self.get(manifest.domain)
        return pack, manifest


__all__ = [
    "DomainRegistry",
    "UnknownDomainError",
]
