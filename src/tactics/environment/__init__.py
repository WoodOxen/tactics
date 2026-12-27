"""Shared environment conditions. No lighting or weather model is implied."""

from dataclasses import dataclass
from math import isfinite, pi


@dataclass(frozen=True, slots=True)
class Environment:
    """Solar angles in radians. Azimuth is counterclockwise from map +x."""

    sun_azimuth_rad: float | None = None
    sun_elevation_rad: float | None = None

    def __post_init__(self) -> None:
        if (self.sun_azimuth_rad is None) != (self.sun_elevation_rad is None):
            raise ValueError("Provide both sun angles or leave both unknown")
        if self.sun_azimuth_rad is not None and not isfinite(self.sun_azimuth_rad):
            raise ValueError("Sun azimuth must be finite")
        if self.sun_elevation_rad is not None and not -pi / 2 <= self.sun_elevation_rad <= pi / 2:
            raise ValueError("Sun elevation must be between -pi/2 and pi/2")


__all__ = ["Environment"]
