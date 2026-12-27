"""Sample Tactics2D and optionally assemble a shared 3D frame."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from operator import index
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .assembly import SceneAssembler
from .environment import Environment

if TYPE_CHECKING:
    import trimesh
    from tactics2d.map.element import Map
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State

    from tactics.asset import AssetRegistry


@dataclass(frozen=True, slots=True)
class StaticAssetPlacement:
    """Place a visual asset by its ground centre in map metres, yaw CCW from +X."""

    placement_id: str
    asset: str
    position_m: tuple[float, float]
    yaw_rad: float = 0.0
    minimum_road_clearance_m: float = 0.5


@dataclass(frozen=True, slots=True)
class SceneFrame:
    """Shared sensor inputs at one source timestamp in milliseconds.

    The map, participants and states are borrowed from Tactics2D. Treat them
    as read-only. Asset keys cover only active IDs and may be unknown.
    scene_3d, when requested, has independent transforms in map metres (+Z up)
    and shares read-only geometry, UVs and materials with other frames.
    """

    timestamp_ms: int
    participant_states: tuple[tuple[ParticipantBase, State], ...]
    asset_keys: Mapping[Any, str | None]
    environment: Environment
    map_: Map | None
    scene_3d: trimesh.Scene | None = None


class Scene:
    """Bind assets once per native ID. Use a new scene for each map or episode."""

    def __init__(
        self,
        assets: AssetRegistry | None = None,
        *,
        episode_id: str = "default",
        seed: int = 0,
        map_: Map | None = None,
        placements: Sequence[StaticAssetPlacement] = (),
    ) -> None:
        self._assets = assets
        self._episode_id = episode_id
        self._seed = seed
        self._map = map_
        self._bindings: dict[Any, str | None] = {}
        self._placements = tuple(placements)
        if self._placements and assets is None:
            raise ValueError("Static placements require an asset registry")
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
        if isinstance(timestamp_ms, bool):
            raise TypeError("timestamp_ms must be an integer")
        timestamp_ms = index(timestamp_ms)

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

        scene_3d = None
        if build_3d:
            try:
                scene_3d = self._assembler.build(self, active, keys)
            except ModuleNotFoundError as error:
                if error.name in {"trimesh", "shapely", "mapbox_earcut"}:
                    raise ImportError("Install tactics[scene] to build 3D scenes") from error
                if error.name == "tactics2d":
                    raise ImportError(
                        "Static placements require Tactics2D on the import path"
                    ) from error
                raise
        frame = SceneFrame(
            timestamp_ms=timestamp_ms,
            participant_states=tuple(active),
            asset_keys=MappingProxyType(keys),
            environment=environment,
            map_=self._map,
            scene_3d=scene_3d,
        )
        if self._assets is not None:
            self._bindings.update(keys)
        self.frame = frame
        return frame
