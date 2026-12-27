# Tactics

[中文](README.zh.md) · [Architecture](docs/architecture.md) · [Unity archive](https://github.com/WoodOxen/tactics/tree/legacy/unity)

Tactics is a Python traffic simulator under development. It connects time-stamped traffic states to a shared scene for cameras and other sensors. [Tactics2D](https://github.com/WoodOxen/tactics2d) supplies traffic dynamics and can also supply recorded participants.

The first working path is **read-only replay**. It supports metric maps, exact-time participant sampling, immutable snapshots, per-instance visual asset selection and scene inputs shared across views. The package uses only the Python standard library. The included example uses synthetic data.

## Try it

With Python 3.10 or later, from a checkout of `master`, run

```sh
python -m pip install .
python examples/replay.py
```

The example shows a pedestrian entering the scene while the ego vehicle advances.

```text
0.0 s | ego | ego at (-5.0, 0.0) m
0.5 s | ego, walker | ego at (-4.0, 0.0) m
1.0 s | ego, walker | ego at (-3.0, 0.0) m
```

Each frame can be read repeatedly, in any order.

```python
from tactics import AgentState2D, Map2D, Replay, WorldState2D
from tactics.scene import SceneBuilder

road = Map2D("demo-v1")
ego = AgentState2D("car-1", "car", (2.0, 3.0), yaw_rad=0.0)
world = WorldState2D("demo", 0, 0.0, road, (ego,), ego_id="car-1")
replay = Replay([world])
scene = SceneBuilder().update(replay.sample(0))
print(scene.instances[0].agent.position_m)
```

## Current scope

| Capability | Status |
| --- | --- |
| Read-only replay, geometry and scene binding | Implemented and tested |
| [Tactics2D adapter](docs/architecture.md#sampling-tactics2d) | Samples participants supplied by a caller with Tactics2D installed |
| Camera | Delegates to a caller-provided renderer |
| Interactive stepping, 3D rendering, LiDAR and RGB enhancement | Interfaces or planned work. No built-in implementation yet |

The software package excludes training data, model weights and training code. [Architecture](docs/architecture.md) explains how future simulation, rendering and inference components fit together.

## Development

Use `master` for the Python mainline and `dev` for ongoing integration. The [Unity archive](https://github.com/WoodOxen/tactics/tree/legacy/unity) is independent of the Python package.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

CI builds a wheel, tests the installed package and runs the example. For a small checkout use `git clone --branch master --single-branch https://github.com/WoodOxen/tactics.git`. The [legacy branches and missing road assets](https://github.com/WoodOxen/tactics/blob/legacy/unity/UNITY.md) are documented separately.
