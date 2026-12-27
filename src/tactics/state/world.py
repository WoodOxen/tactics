"""Metric, planar world state. All coordinates use the map frame unless noted."""

from dataclasses import dataclass
from math import isfinite
from typing import Literal, TypeVar

Point = tuple[float, float]
Path = tuple[Point, ...]
T = TypeVar("T")


def _label(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _number(name: str, value: float) -> float:
    if isinstance(value, bool) or not isfinite(value):
        raise ValueError(f"{name} must be finite")
    return float(value)


def _point(value: Point) -> Point:
    x, y = value
    return _number("x", x), _number("y", y)


def _path(points: Path, *, ring: bool) -> Path:
    # Store rings without a duplicate closing point. Topology belongs to the map reader.
    result = tuple(_point(point) for point in points)
    if ring and result and result[0] == result[-1]:
        result = result[:-1]
    minimum = 3 if ring else 2
    if len(set(result)) < minimum:
        raise ValueError(f"Geometry requires at least {minimum} distinct points")
    return result


def _records(values: tuple[T, ...], cls: type[T], key: str) -> tuple[T, ...]:
    records = tuple(values)
    if any(not isinstance(item, cls) for item in records):
        raise TypeError(f"Expected {cls.__name__} records")
    if len({getattr(item, key) for item in records}) != len(records):
        raise ValueError(f"Duplicate {key}")
    return records


@dataclass(frozen=True, slots=True)
class MapFeature2D:
    """One named geometry. Give separate parts of a source feature distinct IDs."""

    feature_id: str
    semantic: str
    points_m: Path
    kind: Literal["polygon", "polyline"] = "polygon"
    holes_m: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        _label("feature_id", self.feature_id)
        _label("semantic", self.semantic)
        if self.kind not in ("polygon", "polyline"):
            raise ValueError("Expected polygon or polyline")
        object.__setattr__(self, "points_m", _path(self.points_m, ring=self.kind == "polygon"))
        holes = tuple(_path(hole, ring=True) for hole in self.holes_m)
        if self.kind == "polyline" and holes:
            raise ValueError("A polyline cannot have holes")
        object.__setattr__(self, "holes_m", holes)


@dataclass(frozen=True, slots=True)
class Map2D:
    """Static geometry shared by all frames using the same map revision."""

    revision: str
    features: tuple[MapFeature2D, ...] = ()
    coordinate_frame: str = "local"

    def __post_init__(self) -> None:
        _label("revision", self.revision)
        _label("coordinate_frame", self.coordinate_frame)
        object.__setattr__(self, "features", _records(self.features, MapFeature2D, "feature_id"))


@dataclass(frozen=True, slots=True)
class AgentState2D:
    """One present participant. Missing measurements stay unknown.

    Yaw is positive counterclockwise from map +x. Velocity uses map axes.
    The footprint is a local polygon (+x forward, +y left) or a disk centered
    at the position reference. Both may be absent.
    """

    agent_id: str
    semantic: str
    position_m: Point
    yaw_rad: float
    velocity_mps: Point | None = None
    length_m: float | None = None
    width_m: float | None = None
    height_m: float | None = None
    footprint_m: Path | None = None
    radius_m: float | None = None
    footprint_source: str = "unknown"
    reference_point: str = "unknown"
    source_class: str | None = None

    def __post_init__(self) -> None:
        for name in ("agent_id", "semantic", "footprint_source", "reference_point"):
            _label(name, getattr(self, name))
        if self.source_class is not None:
            _label("source_class", self.source_class)
        object.__setattr__(self, "position_m", _point(self.position_m))
        object.__setattr__(self, "yaw_rad", _number("yaw_rad", self.yaw_rad))
        if self.velocity_mps is not None:
            object.__setattr__(self, "velocity_mps", _point(self.velocity_mps))
        if self.footprint_m is not None:
            if self.radius_m is not None:
                raise ValueError("Choose either a polygon or a disk for the footprint")
            object.__setattr__(self, "footprint_m", _path(self.footprint_m, ring=True))
        for name in ("length_m", "width_m", "height_m", "radius_m"):
            value = getattr(self, name)
            if value is not None:
                value = _number(name, value)
                if value <= 0:
                    raise ValueError(f"{name} must be positive")
                object.__setattr__(self, name, value)


@dataclass(frozen=True, slots=True)
class SignalState2D:
    """State of one traffic signal at the sampling time."""

    signal_id: str
    state: str

    def __post_init__(self) -> None:
        _label("signal_id", self.signal_id)
        _label("state", self.state)


@dataclass(frozen=True, slots=True)
class WorldState2D:
    """A read-only frame with episode-relative time and optional source time.

    An unavailable signal feed is represented by None. An empty tuple means the
    feed was available and reported no signals.
    """

    episode_id: str
    frame_index: int
    simulation_time_s: float
    map: Map2D
    agents: tuple[AgentState2D, ...] = ()
    ego_id: str | None = None
    seed: int = 0
    signals: tuple[SignalState2D, ...] | None = None
    source_time_us: int | None = None
    source: str = "unknown"

    def __post_init__(self) -> None:
        _label("episode_id", self.episode_id)
        _label("source", self.source)
        if not isinstance(self.map, Map2D):
            raise TypeError("Expected a Map2D")
        if type(self.frame_index) is not int or self.frame_index < 0:
            raise ValueError("frame_index must be a non-negative integer")
        if type(self.seed) is not int:
            raise TypeError("seed must be an integer")
        if self.source_time_us is not None and type(self.source_time_us) is not int:
            raise TypeError("source_time_us must be an integer")
        time = _number("simulation_time_s", self.simulation_time_s)
        if time < 0:
            raise ValueError("simulation_time_s must be non-negative")
        object.__setattr__(self, "simulation_time_s", time)
        object.__setattr__(self, "agents", _records(self.agents, AgentState2D, "agent_id"))
        if self.signals is not None:
            signals = _records(self.signals, SignalState2D, "signal_id")
            object.__setattr__(self, "signals", signals)
        if self.ego_id is not None:
            _label("ego_id", self.ego_id)
            if not any(a.agent_id == self.ego_id for a in self.agents):
                raise ValueError("ego_id must identify a present agent")

    def agent(self, agent_id: str) -> AgentState2D:
        """Return the present agent or raise KeyError if absent in this frame."""
        for agent in self.agents:
            if agent.agent_id == agent_id:
                return agent
        raise KeyError(agent_id)
