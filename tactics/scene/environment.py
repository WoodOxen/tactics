"""Lighting and atmospheric conditions shared by the sensors of a scene."""

from dataclasses import dataclass
from math import isfinite, pi


@dataclass(frozen=True, slots=True)
class Environment:
    """Solar angles in radians and one-way fog extinction in inverse metres.

    Azimuth is counterclockwise from map +x. Zero extinction means clear air.
    """

    sun_azimuth_rad: float | None = None
    sun_elevation_rad: float | None = None
    fog_extinction_per_m: float = 0.0

    def __post_init__(self) -> None:
        if not isfinite(self.fog_extinction_per_m) or self.fog_extinction_per_m < 0:
            raise ValueError("Fog extinction must be finite and non-negative")
        if (self.sun_azimuth_rad is None) != (self.sun_elevation_rad is None):
            raise ValueError("Provide both sun angles or leave both unknown")
        if self.sun_azimuth_rad is not None and not isfinite(self.sun_azimuth_rad):
            raise ValueError("Sun azimuth must be finite")
        if self.sun_elevation_rad is not None and not -pi / 2 <= self.sun_elevation_rad <= pi / 2:
            raise ValueError("Sun elevation must be between -pi/2 and pi/2")
