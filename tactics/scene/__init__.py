"""Scene synchronization, recorded traffic replay and shared sensor inputs."""

from typing import TYPE_CHECKING

from .assembly import participant_node
from .environment import Environment
from .scene import Scene, SceneFrame, StaticAssetPlacement

if TYPE_CHECKING:
    from .runtime.replay import Capture, Replay

__all__ = [
    "Capture",
    "Environment",
    "Replay",
    "Scene",
    "SceneFrame",
    "StaticAssetPlacement",
    "participant_node",
]


def __getattr__(name: str) -> object:
    """Keep the shared scene frame independent of replay construction and scheduling."""
    if name in {"Capture", "Replay"}:
        from .runtime.replay import Capture, Replay

        return Capture if name == "Capture" else Replay
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
