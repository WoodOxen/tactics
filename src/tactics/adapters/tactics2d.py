"""Read exact-time participant states without importing Tactics2D."""

from collections.abc import Mapping
from math import isfinite
from operator import index
from typing import Any

from tactics.state import AgentState2D


def sample_agents(
    participants: Mapping[Any, Any],
    timestamp_ms: int,
    *,
    metadata: Mapping[str, Mapping[str, Any]] | None = None,
    velocity_y_scale: float = 1.0,
) -> tuple[AgentState2D, ...]:
    """Sample a Tactics2D participant mapping at a source timestamp in milliseconds.

    Only participants with an observation at this exact time are included.
    Results are ordered by string ID. Optional metadata uses the same string
    IDs and can supply the original ``class``, normalized ``semantic``, and
    measured ``length_m``, ``width_m`` and ``height_m``. Set ``reference_point``
    to ``"center"`` to derive a local rectangle from measured length and width.
    Template dimensions are never substituted for missing measurements.

    For sources with an uncorrected vertical velocity axis, such as highD,
    pass the recording's signed scale. Positions and headings are unchanged.
    """
    if isinstance(timestamp_ms, bool):
        raise TypeError("timestamp_ms must be an integer")
    timestamp_ms = index(timestamp_ms)
    if not isfinite(velocity_y_scale) or velocity_y_scale == 0:
        raise ValueError("velocity_y_scale must be finite and nonzero")

    records = metadata if metadata is not None else {}
    agents = {}
    seen = set()
    for key, participant in participants.items():
        agent_id = str(key)
        if agent_id in seen:
            raise ValueError(f"Duplicate participant ID after conversion: {agent_id!r}")
        seen.add(agent_id)
        if not participant.is_active(timestamp_ms):
            continue
        state = participant.get_state(timestamp_ms)
        if state.frame != timestamp_ms:
            raise ValueError(f"Participant {agent_id!r} returned a mismatched timestamp")

        velocity = state.velocity
        if velocity is not None:
            vx, vy = velocity
            velocity = (vx, vy * velocity_y_scale)

        record = records.get(agent_id, {})
        source_class = record.get("class")
        semantic = record.get("semantic") or source_class or participant.type_ or "unknown"
        length = record.get("length_m")
        width = record.get("width_m")
        reference = record.get("reference_point", "unknown")
        footprint = None
        if reference == "center" and length is not None and width is not None:
            x, y = length / 2, width / 2
            footprint = ((-x, -y), (x, -y), (x, y), (-x, y))

        agents[agent_id] = AgentState2D(
            agent_id=agent_id,
            semantic=semantic,
            position_m=(state.x, state.y),
            yaw_rad=state.heading,
            velocity_mps=velocity,
            length_m=length,
            width_m=width,
            height_m=record.get("height_m"),
            footprint_m=footprint,
            footprint_source="measured" if footprint is not None else "unknown",
            reference_point=reference,
            source_class=source_class,
        )

    return tuple(agents[key] for key in sorted(agents))
