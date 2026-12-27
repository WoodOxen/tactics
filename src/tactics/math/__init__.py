"""Coordinate transforms shared by scene and sensor code."""

from math import cos, sin

from tactics.state.world import Path, Point


def local_to_world(points_m: Path, position_m: Point, yaw_rad: float) -> Path:
    """Transform local (forward, left) points to a metric, right-handed map."""
    x0, y0 = position_m
    c, s = cos(yaw_rad), sin(yaw_rad)
    return tuple((x0 + c * x - s * y, y0 + s * x + c * y) for x, y in points_m)


__all__ = ["local_to_world"]
