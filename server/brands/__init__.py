"""Built-in robot brands.

A brand is one package under `server/brands/<name>/` that implements
`server.robot.brand.BrandPlugin`. Registering it here is the only step the gateway core
needs; `main.py`/hub code never imports a brand directly.

`register_builtin_brands()` has no side effects until it is called: importing this package
only defines the function (and the plugin objects it registers), it does not touch the
process-wide `DEFAULT_REGISTRY`. Tests and alternate entry points can build their own
`BrandRegistry` and fill it explicitly, which is the Open/Closed seam this refactor adds.
"""

from __future__ import annotations

from server.robot.registry import DEFAULT_REGISTRY, BrandRegistry

from .ecovacs import EcovacsBrand

#: One shared instance so repeated registration into the DEFAULT_REGISTRY is idempotent.
_ECOVACS = EcovacsBrand()


def register_builtin_brands(registry: BrandRegistry | None = None) -> BrandRegistry:
    """Register every brand shipped with the gateway and return the registry used.

    With no argument the process-wide `DEFAULT_REGISTRY` is filled (what `main.py` uses);
    pass a fresh `BrandRegistry` to keep the process-wide one clean.
    """
    target = DEFAULT_REGISTRY if registry is None else registry
    target.register(_ECOVACS)
    return target


__all__ = ["EcovacsBrand", "register_builtin_brands"]
