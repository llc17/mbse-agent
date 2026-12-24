"""Bootstrap helper wiring built-in V15 domain cartridges into a ``DomainRegistry``.

Keeping registration wiring under ``packs/`` ensures ``mbse_core/`` never imports any
concrete domain pack or any ``v14_*`` module.
"""

from __future__ import annotations

from mbse_core.registry import DomainRegistry
from packs.multirotor_uav.pack import MultirotorUavPack
from packs.stair_climber.pack import StairClimberPack


def create_default_registry() -> DomainRegistry:
    registry = DomainRegistry()
    registry.register(StairClimberPack())
    registry.register(MultirotorUavPack())
    return registry


__all__ = ["create_default_registry"]
