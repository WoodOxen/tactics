# Simulator architecture

The traffic source decides which actors exist and how they move. Each observation refers to a single committed world. Changing the camera or processing an image must never advance traffic.

```mermaid
flowchart LR
    T[Tactics2D participants] --> A[sample_agents]
    A --> W[WorldState2D]
    W --> R[Replay]
    R --> S[SceneBuilder]
    K[AssetResolver] --> S
    E[Environment] --> S
    S --> F[SceneFrame]
    F --> C[Camera]
    F -.-> L[Other sensors]
    C --> B[Injected renderer]
    B -.-> I[Optional RGB enhancement]
```

## Modules

| Import | Responsibility |
| --- | --- |
| `tactics.state` | Immutable maps, agents, signals and time-stamped frames |
| `tactics.adapters` | Read external data and convert units before constructing a frame |
| `tactics.episode` | Random-access `Replay` and the separate `Simulation` protocol |
| `tactics.math` | Planar metric transforms |
| `tactics.asset` | Resolve stable visual keys from episode, identity, class and seed |
| `tactics.environment` | Shared light direction, optionally unknown |
| `tactics.scene` | Bind exactly the current participants to a common scene |
| `tactics.rendering` | Renderer protocol for a calibrated view |
| `tactics.sensor` | Sensor protocol and camera delegating to an injected renderer |
| `tactics.inference` | RGB enhancement protocol with an explicit temporal scope |

Protocols describe extension points. This version does not ship a graphics backend, an interactive world stepper or model weights. Concrete optional backends should import their dependencies only when requested.

## Sampling Tactics2D

Use the participant mapping returned by a Tactics2D parser. An adapter call reads the exact source time in milliseconds. Use a single static `Map2D` for the whole clip. Supply geometry in the same coordinate system as the sampled positions.

```python
from tactics import Replay, WorldState2D
from tactics.adapters import sample_agents


def recorded_clip(road, participants, metadata, times_ms, ego_id):
    start_ms = times_ms[0]
    return Replay(
        WorldState2D(
            episode_id="sample",
            frame_index=i,
            simulation_time_s=(t - start_ms) / 1000,
            source_time_us=t * 1000,
            source="measured",
            map=road,
            agents=sample_agents(participants, t, metadata=metadata),
            ego_id=str(ego_id),
        )
        for i, t in enumerate(times_ms)
    )
```

The mapping keys become string agent IDs. To supply measured dimensions pass, for example, `{"8": {"class": "bicycle", "length_m": 1.6, "width_m": 0.7, "reference_point": "center"}}`. Only measured length and width with a known center produce a rectangle in this adapter. A missing measurement remains unknown even if the simulator has a default template. For datasets with a different velocity axis, pass the signed conversion factor once through `velocity_y_scale`.

### Coordinates and time

- Use metres, radians and seconds. Yaw increases counterclockwise from map +x. The vehicle's local axes point forward and left. The scene transforms a local polygon to map space once.
- Give separate map parts unique feature IDs. Preserve polygon holes. Geometry readers own topology checks and any explicit repair.
- A replay starts at frame zero and time zero. Frame indices must be consecutive. Sample times can be nonuniform and must increase. A participant may leave or enter. The ego, when declared, must be present in every frame.
- Preserve unknown speed, height and signal availability. `signals=None` means the feed was unavailable. An empty tuple means the feed reported no signals.
- Use `Simulation.reset()` and `Simulation.step(action, dt_s)` only with an implementation that owns the 2D clock. Policy feedback uses committed states and causal observations. Replay does not accept actions.

## Model boundary

Training, dataset selection, distillation and experiment evaluation belong to the separate Invisible Cities research project. It consumes the installed simulator. A released inference backend should declare its model version, input channels and normalization, output convention, checksum and temporal scope. Preserve the deterministic observation. Models using future frames are restricted to offline processing.
