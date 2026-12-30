"""Lighting and atmospheric conditions shared by the sensors of a scene."""

from dataclasses import dataclass
from math import cos, isfinite, pi, sin
from numbers import Integral, Real


@dataclass(frozen=True, slots=True)
class Environment:
    """Solar angles in radians and one-way fog extinction in inverse metres.

    Azimuth is counterclockwise from map +X. Elevation is above the horizon.
    Leave both angles unknown for unlit RGB. Zero extinction means clear air.
    Background is an 8-bit sRGB triple for camera rays that miss all surfaces.
    Ambient strength scales linear base color when solar angles are supplied.
    """

    sun_azimuth_rad: float | None = None
    sun_elevation_rad: float | None = None
    fog_extinction_per_m: float = 0.0
    background_rgb: tuple[int, int, int] = (0, 0, 0)
    ambient_strength: float = 0.25

    def __post_init__(self) -> None:
        rgb = self.background_rgb
        if (
            not isinstance(rgb, (list, tuple))
            or len(rgb) != 3
            or any(
                not isinstance(c, Integral) or isinstance(c, bool) or not 0 <= c <= 255 for c in rgb
            )
        ):
            raise ValueError("background_rgb must contain three integers in [0, 255]")
        object.__setattr__(self, "background_rgb", tuple(map(int, rgb)))
        strength = self.ambient_strength
        if (
            not isinstance(strength, Real)
            or isinstance(strength, bool)
            or not isfinite(strength)
            or strength < 0
        ):
            raise ValueError("ambient_strength must be finite and non-negative")
        object.__setattr__(self, "ambient_strength", float(strength))
        if not isfinite(self.fog_extinction_per_m) or self.fog_extinction_per_m < 0:
            raise ValueError("Fog extinction must be finite and non-negative")
        if (self.sun_azimuth_rad is None) != (self.sun_elevation_rad is None):
            raise ValueError("Provide both sun angles or leave both unknown")
        if self.sun_azimuth_rad is not None and not isfinite(self.sun_azimuth_rad):
            raise ValueError("Sun azimuth must be finite")
        if self.sun_elevation_rad is not None and not -pi / 2 <= self.sun_elevation_rad <= pi / 2:
            raise ValueError("Sun elevation must be between -pi/2 and pi/2")

    @property
    def sun_direction(self) -> tuple[float, float, float] | None:
        """Unit vector from a surface towards the sun in map coordinates, if known."""
        azimuth, elevation = self.sun_azimuth_rad, self.sun_elevation_rad
        if azimuth is None or elevation is None:
            return None
        horizontal = cos(elevation)
        return horizontal * cos(azimuth), horizontal * sin(azimuth), sin(elevation)
