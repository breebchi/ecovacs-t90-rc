"""Which robot model a brand is talking to, and what the family looks like.

A brand is not one robot. Ecovacs alone ships several generations whose move vocabulary,
map support or payload shape differ; other product lines have local-API and cloud protocols
in the same family. This module is the brand-neutral way to describe that family so every
brand does not hand-roll matching, fallback order and capability declaration:

* ``DeviceMatch`` - how a discovered robot is recognised (device class and/or model string);
* ``ModelProfile`` - one model/generation: id, label, protocol family, matching rules,
  declared capabilities, and whether it was measured on hardware;
* ``ModelCatalog`` - the brand catalogue of profiles, with forced selection and an explicit
  documented fallback (the "borrowed profile" case).

A brand keeps its protocol/dialect data next to the profile (for Ecovacs, ``EcovacsModel``
in ``server/brands/ecovacs/models.py``) and resolves a profile through its catalog before it
builds a driver or picks a command dialect. A robot with a genuinely different protocol is a
different brand-internal implementation, not a change to these contracts: the core only ever
sees ``RobotDriver`` and ``RobotCapabilities``.

Ordering matters: a catalog matches in insertion order, so list specific generations first
and leave the broad fallback for last. `ModelCatalog.resolve` returns a
``ProfileResolution`` that distinguishes a real match, an operator-forced profile and a
borrowed fallback - the hub and API surface that as ``profile_supported``/
``profile_verified`` so nobody has to guess which robot they are driving.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .capabilities import RobotCapabilities


def _normalized(value: Any) -> str:
    return str(value).strip().lower() if value is not None else ""


@dataclass(frozen=True)
class DeviceMatch:
    """How a discovered robot is identified as one model.

    ``device_classes`` are exact, case-insensitive class ids (the vendor or library name,
    e.g. Ecovacs ``twunby``). ``model_patterns`` are case-insensitive substrings of the
    marketing/model string (e.g. ``t90`` or ``shakespeare``), which is what a family shares
    when the class id is not specific enough. Either side may be empty; an empty matcher
    never matches, so a fallback profile must be declared as the catalog default instead.
    """

    device_classes: frozenset[str] = frozenset()
    model_patterns: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "device_classes",
            frozenset(value for value in (_normalized(item) for item in self.device_classes) if value),
        )
        object.__setattr__(
            self,
            "model_patterns",
            tuple(value for value in (_normalized(item) for item in self.model_patterns) if value),
        )

    def matches(self, *, device_class: str | None = None, model: str | None = None) -> bool:
        """True when the discovered robot belongs to this profile."""
        wanted_class = _normalized(device_class)
        if wanted_class and wanted_class in self.device_classes:
            return True
        wanted_model = _normalized(model)
        if wanted_model and any(pattern in wanted_model for pattern in self.model_patterns):
            return True
        return False

    def as_dict(self) -> dict[str, Any]:
        return {
            "device_classes": sorted(self.device_classes),
            "model_patterns": list(self.model_patterns),
        }


@dataclass(frozen=True)
class ModelProfile:
    """One model or generation of a brand, in a brand-neutral shape.

    ``capabilities`` is the *declared* capability set for this generation. A brand whose
    capabilities depend on runtime settings or firmware may leave it None and build the
    effective set in the driver; ``/api/brands`` then reports null and the connected
    ``/api/state`` (from ``driver.capabilities``) stays authoritative.

    ``protocol`` is a free-form family label for diagnostics and documentation
    (e.g. ``ecovacs-ngiot-v2``). Two profiles may share a protocol but differ in dialect,
    or one brand may keep profiles whose implementations are entirely different classes;
    the core does not care either way.

    ``verified`` means measured against real hardware. Anything inferred from another
    model, another library or the protocol notes must be ``verified=False`` - the API and
    UI label it, and tests pin it.
    """

    id: str
    label: str = ""
    match: DeviceMatch = field(default_factory=DeviceMatch)
    capabilities: RobotCapabilities | None = None
    protocol: str = ""
    verified: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        profile_id = str(self.id).strip()
        if not profile_id:
            raise ValueError("a model profile needs a non-empty id")
        if any(ch.isspace() for ch in profile_id):
            raise ValueError(f"model profile id {profile_id!r} must not contain whitespace")
        # Normalize in place: every downstream key (catalog ids, forced lookup, env
        # ROBOT_PROFILE) is stripped, so the stored id must be stripped too.
        object.__setattr__(self, "id", profile_id)
        if not self.label:
            object.__setattr__(self, "label", profile_id)

    def matches(self, *, device_class: str | None = None, model: str | None = None) -> bool:
        return self.match.matches(device_class=device_class, model=model)

    def as_dict(self) -> dict[str, Any]:
        """The `/api/brands` entry for one profile."""
        return {
            "id": self.id,
            "label": self.label,
            "protocol": self.protocol,
            "verified": self.verified,
            "note": self.note,
            "match": self.match.as_dict(),
            "capabilities": None if self.capabilities is None else self.capabilities.as_dict(),
        }


@dataclass(frozen=True)
class ProfileResolution:
    """The outcome of resolving a discovered robot against a catalog.

    ``matched`` - a profile identified the robot from its class/model.
    ``forced`` - an operator forced a profile id; that counts as supported.
    ``borrowed`` - neither: the catalog fell back to its default, so the capability set
    may be wrong and the API/UI must say so.
    """

    profile: ModelProfile
    matched: bool = False
    forced: bool = False

    @property
    def supported(self) -> bool:
        return self.matched or self.forced

    @property
    def borrowed(self) -> bool:
        return not self.supported


class ModelCatalog:
    """One brand's known models, with matching order, forced selection and a fallback.

    Insertion order is matching order: put specific generations first and the broad
    fallback last (the fallback is also the ``default`` used when nothing matches).
    """

    def __init__(
        self,
        profiles: Iterable[ModelProfile],
        *,
        default: ModelProfile | None = None,
        name: str = "",
    ) -> None:
        self.name = name
        self._profiles: dict[str, ModelProfile] = {}
        for profile in profiles:
            self.register(profile)
        if not self._profiles:
            raise ValueError(f"model catalog {name!r} needs at least one profile")
        fallback = default if default is not None else next(iter(self._profiles.values()))
        if fallback.id not in self._profiles:
            raise ValueError(f"model catalog default {fallback.id!r} is not registered")
        self._default = fallback

    # -- registration / introspection ------------------------------------------------
    def register(self, profile: ModelProfile) -> ModelProfile:
        existing = self._profiles.get(profile.id)
        if existing is not None and existing is not profile:
            raise ValueError(f"model profile {profile.id!r} is already registered")
        self._profiles[profile.id] = profile
        return profile

    def __contains__(self, profile_id: object) -> bool:
        return isinstance(profile_id, str) and profile_id.strip() in self._profiles

    def __len__(self) -> int:
        return len(self._profiles)

    @property
    def default(self) -> ModelProfile:
        return self._default

    def ids(self) -> tuple[str, ...]:
        return tuple(self._profiles)

    def known(self) -> tuple[ModelProfile, ...]:
        return tuple(self._profiles.values())

    def get(self, profile_id: str) -> ModelProfile:
        key = str(profile_id).strip()
        try:
            return self._profiles[key]
        except KeyError:
            known = ", ".join(self.ids()) or "none"
            label = f" {self.name}" if self.name else ""
            raise ValueError(f"unknown{label} model profile {key!r} (known: {known})") from None

    def as_dicts(self) -> list[dict[str, Any]]:
        return [profile.as_dict() for profile in self._profiles.values()]

    # -- resolution ------------------------------------------------------------------
    def resolve(
        self,
        *,
        device_class: str | None = None,
        model: str | None = None,
        forced_id: str = "",
    ) -> ProfileResolution:
        """Pick a profile: an operator-forced id wins, then the first match, then default."""
        forced = str(forced_id or "").strip()
        if forced:
            return ProfileResolution(self.get(forced), matched=False, forced=True)
        for profile in self._profiles.values():
            if profile.matches(device_class=device_class, model=model):
                return ProfileResolution(profile, matched=True)
        return ProfileResolution(self._default, matched=False)


__all__ = ["DeviceMatch", "ModelCatalog", "ModelProfile", "ProfileResolution"]
