"""Local C/CD profile catalogue helpers for the DAP -> SCIA app."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import ifc_to_scia_saf as core


@dataclass(frozen=True)
class CatalogProfile:
    key: str
    designation: str
    family: str
    H: int
    B: int
    lip: int
    t: float

    def to_spec(self, source: str) -> core.ProfileSpec:
        return core.ProfileSpec(
            H=self.H,
            B=self.B,
            lip=self.lip,
            t=self.t,
            source=source,
            family=self.family,
            designation=self.designation,
        )

    def to_public_dict(self) -> dict:
        return {
            "key": self.key,
            "designation": self.designation,
            "label": self.designation,
            "family": self.family,
            "profile": self.to_spec("catalog").saf_profile(),
            "H": self.H,
            "B": self.B,
            "lip": self.lip,
            "t": self.t,
        }


class ProfileCatalog:
    def __init__(self, profiles: Iterable[CatalogProfile]):
        self._profiles = list(profiles)
        self._by_key = {profile.key: profile for profile in self._profiles}

    @classmethod
    def load(cls, path: Path) -> "ProfileCatalog":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        profiles = []
        for entry in data.get("profiles", []):
            profile = _read_catalog_profile(entry)
            if profile is not None:
                profiles.append(profile)
        return cls(profiles)

    def public_profiles(self) -> list[dict]:
        return [profile.to_public_dict() for profile in self._profiles]

    def get(self, key: str) -> CatalogProfile | None:
        return self._by_key.get(key)

    def spec_for_key(self, key: str, source: str) -> core.ProfileSpec | None:
        profile = self.get(key)
        if profile is None:
            return None
        return profile.to_spec(source)

    def key_for_spec(self, spec: core.ProfileSpec) -> str:
        family = spec.normalized_family()
        for profile in self._profiles:
            if profile.family == family and _same_dimensions(profile, spec):
                return profile.key
        for profile in self._profiles:
            if _same_dimensions(profile, spec):
                return profile.key
        return ""

    def catalog_spec(self, spec: core.ProfileSpec) -> core.ProfileSpec:
        key = self.key_for_spec(spec)
        profile = self.get(key)
        if profile is None:
            return spec
        return profile.to_spec(spec.source)


def _normalize_family(value: object, designation: str) -> str:
    raw = str(value or "").strip().upper()
    if raw in {"CD", "DC"} or designation.upper().startswith("DC-"):
        return "CD"
    return "C"


def _read_catalog_profile(entry: dict) -> CatalogProfile | None:
    if not isinstance(entry, dict):
        return None
    designation = str(entry.get("designation") or "").strip()
    geometry = entry.get("geometry_mm")
    if not designation or not isinstance(geometry, dict):
        return None
    try:
        H = int(round(float(geometry["h"])))
        B = int(round(float(geometry["b"])))
        lip = int(round(float(geometry["c"])))
        t = float(geometry["t"])
    except (KeyError, TypeError, ValueError):
        return None
    family = _normalize_family(entry.get("family"), designation)
    return CatalogProfile(
        key=f"{family}:{designation}",
        designation=designation,
        family=family,
        H=H,
        B=B,
        lip=lip,
        t=t,
    )


def _same_dimensions(profile: CatalogProfile, spec: core.ProfileSpec) -> bool:
    return (
        profile.H == spec.H
        and profile.B == spec.B
        and profile.lip == spec.lip
        and abs(profile.t - spec.t) <= 1e-6
    )
