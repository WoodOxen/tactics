"""Sample Tactics2D and optionally assemble a shared 3D frame."""

from __future__ import annotations

from collections.abc import Container, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from math import isfinite
from numbers import Integral, Real
from operator import index
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from .assembly import GeometryChanges, SceneAssembler, participant_node
from .environment import Environment

if TYPE_CHECKING:
    import trimesh
    from tactics2d.map.element import Map
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State

    from tactics.assets import AssetRegistry

_RGB = tuple[float, float, float]
_Appearance = Mapping[str, Mapping[str, tuple[_RGB, _RGB]]]


def _timestamp(value: int) -> int:
    if isinstance(value, bool):
        raise TypeError("timestamp_ms must be an integer")
    return index(value)


@dataclass(frozen=True, slots=True)
class StaticAssetPlacement:
    """Place a visual asset by its ground centre in map metres, yaw CCW from +X."""

    placement_id: str
    asset: str
    position_m: tuple[float, float]
    yaw_rad: float = 0.0
    minimum_road_clearance_m: float = 0.5

    def __post_init__(self) -> None:
        for name in ("placement_id", "asset"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name}: expected a non-empty string")
        if isinstance(self.position_m, (Mapping, Set, str, bytes)):
            raise ValueError("position_m: expected two ordered coordinates")
        try:
            x, y = self.position_m
        except (ValueError, TypeError) as exc:
            raise ValueError("position_m: expected two coordinates") from exc
        for name, values in (
            ("position_m", (x, y)),
            ("yaw_rad", (self.yaw_rad,)),
            ("minimum_road_clearance_m", (self.minimum_road_clearance_m,)),
        ):
            if any(
                isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v) for v in values
            ):
                raise ValueError(f"{name}: expected finite numbers")
        if self.minimum_road_clearance_m < 0:
            raise ValueError("minimum_road_clearance_m: negative road clearance")
        object.__setattr__(self, "position_m", (x, y))


class AssetInstance(NamedTuple):
    """Template and selected detail level of an assembled instance."""

    asset_key: str
    revision: str
    lod: int


@dataclass(frozen=True, slots=True)
class SceneFrame:
    """Shared sensor inputs at one source timestamp in milliseconds.

    The map, participants and states are borrowed from Tactics2D. Treat them
    as read-only. Asset keys cover only active IDs and may be unknown.
    scene_3d is a read-only snapshot in map metres (+Z up). Unchanged geometry
    can share the entire graph across timestamps. geometry_changes describes
    the transition from the previous successful 3D sample of the same Scene.
    """

    timestamp_ms: int
    participant_states: tuple[tuple[ParticipantBase, State], ...]
    asset_keys: Mapping[Any, str | None]
    environment: Environment
    map_: Map | None
    scene_3d: trimesh.Scene | None = None
    geometry_changes: GeometryChanges | None = None
    _appearance: _Appearance = field(
        default_factory=lambda: MappingProxyType({}), kw_only=True, repr=False
    )
    palette_instances: frozenset[str] = field(default_factory=frozenset, kw_only=True)

    @property
    def appearance(self) -> _Appearance:
        """Read-only (linear RGB tint, emission) pairs by instance key and geometry node.

        For palette_instances, tint gives the target linear base color. Manual
        overrides from with_appearance multiply the original base color.
        """
        return self._appearance

    def asset_instances(self, *, static_only: bool = False) -> dict[str, AssetInstance]:
        """Return the chosen templates by sensor instance key for this 3D frame.

        Static placements always appear. Omit fallback shapes and, when
        static_only is true, all participants. Level zero denotes full detail.
        """
        if self.scene_3d is None:
            raise ValueError("Asset instances require a 3D frame")
        groups = ("static",) if static_only else ("static", "participants")
        result = {}
        for (parent, node), edge in self.scene_3d.graph.transforms.edge_data.items():
            if parent not in groups:
                continue
            info = (edge.get("metadata") or {}).get("tactics", {})
            if "revision" in info:
                result[node] = AssetInstance(
                    info["asset_key"], info["revision"], info.get("lod", 0)
                )
        return result

    def participant_scale(self, participant_id: int | str) -> tuple[float, float, float] | None:
        """Return the assembled template's XYZ scale, or None for a fallback shape.

        Requires a 3D frame. An inactive or unknown participant raises KeyError.
        """
        if self.scene_3d is None:
            raise ValueError("Participant scale requires a 3D frame")
        if self.asset_keys[participant_id] is None:
            return None
        root = participant_node(participant_id)
        edge = self.scene_3d.graph.transforms.edge_data["participants", root]
        return edge["metadata"]["tactics"]["scale"]

    def with_appearance(
        self,
        instance_id: str,
        *,
        tint: _RGB | None = None,
        emission: Mapping[str, _RGB] | None = None,
    ) -> SceneFrame:
        """Replace one instance's overrides on a new frame sharing the same geometry.

        Use participant_node(id) or image.instance_catalog[code] from a camera observation.
        Tint multiplies linear RGB by factors in [0, 1] on instance_tint materials.
        Emission adds nonnegative linear RGB by material role after shading.
        Omit both arguments to restore the template appearance on this instance.
        """
        from tactics.assets.material import _instance_colors

        from .graph import geometry_nodes

        world = self.scene_3d
        if world is None:
            raise ValueError("Appearance requires a 3D frame")
        if not isinstance(instance_id, str) or not instance_id:
            raise ValueError("Expected a non-empty instance key")
        parts = (
            (node, mesh, info.get("material_role"))
            for node, mesh, info in geometry_nodes(world)
            if (info.get("instance_id") or str(node)) == instance_id
        )
        colors = _instance_colors(parts, instance_id, tint, emission)
        appearances = dict(self.appearance)
        if colors:
            appearances[instance_id] = colors
        else:
            appearances.pop(instance_id, None)
        return replace(
            self,
            _appearance=MappingProxyType(appearances),
            palette_instances=self.palette_instances - {instance_id},
        )


class Scene:
    """Bind assets once per native ID. Use a new scene for each map or episode.

    Consecutive 3D samples reuse motion accumulated from the preceding trajectory.
    For corrections to older history use Tactics2D's trajectory.replace_states()
    so a revised trajectory is distinguishable from an append.
    """

    def __init__(
        self,
        assets: AssetRegistry | None = None,
        *,
        episode_id: str = "default",
        seed: int = 0,
        map_: Map | None = None,
        placements: Sequence[StaticAssetPlacement] = (),
    ) -> None:
        if not isinstance(episode_id, str) or not episode_id.strip():
            raise ValueError("Expected a non-empty episode ID")
        if isinstance(seed, bool) or not isinstance(seed, Integral) or seed < 0:
            raise ValueError("seed: expected a non-negative integer")
        self._assets = assets
        self._episode_id = episode_id
        self._seed = seed
        self._map = map_
        self._bindings: dict[Any, str | None] = {}
        self._placements = tuple(placements)
        if self._placements and assets is None:
            raise ValueError("Static placements require an asset registry")
        seen = set()
        for i, placement in enumerate(self._placements):
            name, key = placement.placement_id, placement.asset
            if name in seen:
                raise ValueError(f"placements[{i}].placement_id: duplicate ID {name!r}")
            seen.add(name)
            if isinstance(assets, Container) and key not in assets:
                raise ValueError(f"placements[{i}].asset: unknown asset {key!r}")
        self._assembler = SceneAssembler()
        self.frame: SceneFrame | None = None

    @property
    def map_(self) -> Map | None:
        return self._map

    @property
    def episode_id(self) -> str:
        return self._episode_id

    @property
    def assets(self) -> AssetRegistry | None:
        return self._assets

    @property
    def placements(self) -> tuple[StaticAssetPlacement, ...]:
        return self._placements

    @property
    def timestamp_ms(self) -> int | None:
        return self.frame.timestamp_ms if self.frame is not None else None

    @property
    def participant_states(self) -> tuple[tuple[ParticipantBase, State], ...]:
        return self.frame.participant_states if self.frame is not None else ()

    def update(
        self,
        participants: Mapping[Any, ParticipantBase],
        timestamp_ms: int,
        environment: Environment = Environment(),
        *,
        build_3d: bool = False,
    ) -> SceneFrame:
        """Read one instant in milliseconds without advancing Tactics2D.

        Pairs follow the input mapping order. Missing states are skipped.
        For map-space geometry use participant.get_pose(timestamp_ms).
        Set build_3d=True to load bound templates and build geometry once for
        all views. The default only resolves keys and needs no geometry files.
        """
        return self._update(participants, timestamp_ms, environment, build_3d)

    def _update(self, participants, timestamp_ms, environment, build_3d, resolve_views=None):
        """Resolve capture geometry before publishing the frame and new bindings."""
        timestamp_ms = _timestamp(timestamp_ms)

        active = []
        for participant_id, participant in participants.items():
            if participant.id_ != participant_id:
                raise ValueError(f"Participant ID does not match mapping key {participant_id!r}")
            if not participant.is_active(timestamp_ms):
                continue
            state = participant.get_state(timestamp_ms)
            if state.frame != timestamp_ms:
                raise ValueError(f"Participant {participant_id!r} returned a mismatched timestamp")
            active.append((participant, state))

        # Publish bindings only after the entire frame has been sampled and resolved.
        keys: dict[Any, str | None] = {}
        for participant, _ in active:
            pid = participant.id_
            if self._assets is None:
                keys[pid] = None
            elif pid in self._bindings:
                keys[pid] = self._bindings[pid]
            else:
                keys[pid] = self._assets.resolve(self._episode_id, participant, self._seed)

        frame = SceneFrame(
            timestamp_ms=timestamp_ms,
            participant_states=tuple(active),
            asset_keys=MappingProxyType(keys),
            environment=environment,
            map_=self._map,
        )
        if build_3d:
            try:
                frame = self._assembler.build(self, frame, resolve_views)
            except ModuleNotFoundError as error:
                if error.name in {"trimesh", "shapely", "mapbox_earcut"}:
                    raise ImportError("Install tactics[scene] to build 3D scenes") from error
                if error.name == "tactics2d":
                    raise ImportError(
                        "Static placements require Tactics2D on the import path"
                    ) from error
                raise
        if self._assets is not None:
            self._bindings.update(keys)
        self.frame = frame
        return frame
