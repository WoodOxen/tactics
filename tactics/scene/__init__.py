"""Scene synchronization, recorded replay and interactive traffic control."""

from typing import TYPE_CHECKING

from .assembly import GeometryChanges, participant_node
from .environment import Environment
from .labels import SEMANTIC_CLASSES, instance_index, semantic_index
from .scene import Scene, SceneFrame, StaticAssetPlacement

if TYPE_CHECKING:
    from .runtime.capture import Capture, capture_frame
    from .runtime.loop import ClosedLoop, ControlInput, StepResult, StepTiming
    from .runtime.output import RecordedCapture, read_captures, write_captures
    from .runtime.replay import Replay

__all__ = [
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
    "capture_frame",
    "instance_index",
    "participant_node",
    "read_captures",
    "semantic_index",
    "write_captures",
]


def __getattr__(name: str) -> object:
    """Keep scene assembly independent of runtime scheduling and optional backends."""
    if name in {"Capture", "capture_frame"}:
        from .runtime import capture

        return getattr(capture, name)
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
