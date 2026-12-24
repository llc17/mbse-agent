"""V15 Cartridge #2: Multirotor Task UAV domain pack (``multirotor_uav``).

Zero imports from ``v14_*``, ``week14``, or ``week15``.
"""

from __future__ import annotations

__all__ = ["MultirotorUavPack"]


def __getattr__(name: str):
    if name == "MultirotorUavPack":
        from .pack import MultirotorUavPack

        return MultirotorUavPack
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
