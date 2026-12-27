"""Asset selection stays separate from a participant's physical geometry."""

from typing import Protocol


class AssetResolver(Protocol):
    """Supply stable visual keys for an episode. Unknown assets may return None."""

    def resolve(self, episode_id: str, agent_id: str, semantic: str, seed: int) -> str | None:
        """Choose a visual asset independently of the current frame and viewpoint."""
        ...


__all__ = ["AssetResolver"]
