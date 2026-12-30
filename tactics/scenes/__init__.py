"""Scene synchronization, recorded replay and interactive traffic control."""

from typing import TYPE_CHECKING

from .assembly import GeometryChanges, participant_node, placement_node
from .environment import Environment
from .graph import geometry_nodes
from .labels import SEMANTIC_CLASSES, instance_index, semantic_index
from .scene import AssetInstance, Scene, SceneFrame, StaticAssetPlacement

if TYPE_CHECKING:
    from .geometry import map_polygons, map_surfaces, participant_mesh, roadline_strokes
    from .runtime.capture import Capture, capture_frame
    from .runtime.config import camera_row, parse_bindings, read_config
    from .runtime.loop import ClosedLoop, ControlInput, StepResult, StepTiming
    from .runtime.output import RecordedCapture, read_captures, write_captures
    from .runtime.replay import Replay

__all__ = [
    "AssetInstance",
    "Capture",
    "ClosedLoop",
    "ControlInput",
    "Environment",
    "GeometryChanges",
    "RecordedCapture",
    "Replay",
    "SEMANTIC_CLASSES",
    "Scene",
    "SceneFrame",
    "StaticAssetPlacement",
    "StepResult",
    "StepTiming",
    "camera_row",
    "capture_frame",
    "geometry_nodes",
    "instance_index",
    "map_polygons",
    "map_surfaces",
    "parse_bindings",
    "participant_mesh",
    "participant_node",
    "placement_node",
    "read_captures",
    "read_config",
    "roadline_strokes",
    "semantic_index",
    "write_captures",
]


def __getattr__(name: str) -> object:
    """Keep scene assembly independent of runtime scheduling and optional backends."""
    if name in {"map_polygons", "map_surfaces", "participant_mesh", "roadline_strokes"}:
        from . import geometry

        return getattr(geometry, name)
    if name in {"Capture", "capture_frame"}:
        from .runtime import capture

        return getattr(capture, name)
    if name in {"camera_row", "parse_bindings", "read_config"}:
        from .runtime import config

        return getattr(config, name)
    if name in {"ClosedLoop", "ControlInput", "StepResult", "StepTiming"}:
        from .runtime import loop

        return getattr(loop, name)
    if name in {"RecordedCapture", "read_captures", "write_captures"}:
        from .runtime import output

        return getattr(output, name)
    if name == "Replay":
        from .runtime.replay import Replay

        return Replay
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
