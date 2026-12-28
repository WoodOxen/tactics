"""Construct the scene and own only resources created from the run file."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from gzip import BadGzipFile
from math import inf
from pathlib import Path
from typing import TYPE_CHECKING

from ..assembly import participant_node
from ..environment import Environment
from ..scene import Scene, StaticAssetPlacement
from .config import ReplayConfig, _at

if TYPE_CHECKING:
    from tactics2d.scenario import Scenario

    from tactics.asset import AssetRegistry


def load_scenario(path: Path) -> Scenario:
    """Delegate decoding and validation of the native traffic record to Tactics2D."""
    try:
        from tactics2d.scenario import Scenario
    except ImportError as exc:
        raise ImportError(
            "Install Tactics2D with tactics2d.scenario support to load a recording"
        ) from exc
    try:
        return Scenario.load(path)
    except (BadGzipFile, EOFError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise ValueError(f"Invalid Tactics2D scenario {path}: {exc}") from exc


def build_scene(
    scenario: Scenario,
    *,
    assets: AssetRegistry | None,
    placements: Sequence[StaticAssetPlacement],
    seed: int,
) -> Scene:
    """Use the native scenario's identity and map without changing the source."""
    return Scene(
        assets, episode_id=scenario.id_, map_=scenario.map_, seed=seed, placements=placements
    )


def _participant(pid, participants, location):
    if pid not in participants:
        raise ValueError(f"{location}.participant_id: unknown participant {pid!r}")
    return participants[pid].id_


def _assets(config, scenario):
    if not config.assets and not config.bindings:
        return None

    from tactics.asset import AssetRegistry

    bindings = {}
    for i, (pid, key) in enumerate(config.bindings.items()):
        native = _participant(pid, scenario.participants, f"bindings[{i}]")
        bindings[scenario.id_, native] = key
    with _at("assets.catalog / bindings"):
        registry = AssetRegistry(config.assets.get("catalog"), bindings=bindings)
    for i, options in enumerate(config.assets.get("glbs", ())):
        with _at(f"assets.glbs[{i}]"):
            registry.register_glb(**options)
    return registry


class _Backends:
    """Create one backend per modality on the first actual measurement."""

    def __init__(self, textured: bool) -> None:
        self.textured = textured
        self.renderer = None
        self.raycaster = None
        self.closed = False

    def _get_renderer(self):
        if self.closed:
            raise RuntimeError("Replay is closed")
        if self.renderer is None:
            from tactics.backend import OpenGLRenderer

            self.renderer = OpenGLRenderer(textured=self.textured)
        return self.renderer

    def render(self, scene, view):
        return self._get_renderer().render(scene, view)

    def render_many(self, scene, views):
        from tactics.backend.renderer import _supports_batch

        renderer = self._get_renderer()
        if _supports_batch(renderer):
            return renderer.render_many(scene, views)
        return tuple(renderer.render(scene, view) for view in views)

    def trace(self, scene_3d, origins_m, directions, max_distance_m=inf):
        if self.closed:
            raise RuntimeError("Replay is closed")
        if self.raycaster is None:
            from tactics.backend import Open3DRaycaster

            self.raycaster = Open3DRaycaster()
        return self.raycaster.trace(scene_3d, origins_m, directions, max_distance_m)

    def close(self):
        self.closed = True
        self.raycaster = None
        if self.renderer is not None:
            self.renderer.close()
            self.renderer = None


def _sensors(config, participants, resources):
    if not config.sensors:
        return {}, {}

    from tactics.sensor import Lidar, PinholeCamera

    backends = _Backends(config.textured)
    resources.callback(backends.close)
    sensors, strides = {}, {}
    for i, item in enumerate(config.sensors):
        loc = f"sensors[{i}]"
        options = dict(item)
        name = options["sensor_id"]
        kind = options.pop("kind")
        strides[name] = options.pop("every_n_frames", 1)
        if "participant_id" in options:
            pid = _participant(options.pop("participant_id"), participants, loc)
            options["parent_node"] = participant_node(pid)
        with _at(loc):
            if kind == "camera":
                sensors[name] = PinholeCamera(renderer=backends, **options)
            else:
                options.setdefault("seed", config.seed)
                sensors[name] = Lidar(backend=backends, **options)
    return sensors, strides


def build_run(config: ReplayConfig, resources: ExitStack) -> tuple[Scenario, Scene, dict]:
    """Resolve references and register cleanup before handing resources to the caller."""
    with _at("source.path"):
        scenario = load_scenario(config.source)
    with _at("environment"):
        environment = Environment(**config.environment)
    placements = []
    for i, item in enumerate(config.placements):
        with _at(f"placements[{i}]"):
            placements.append(StaticAssetPlacement(**item))
    scene = build_scene(
        scenario,
        assets=_assets(config, scenario),
        placements=placements,
        seed=config.seed,
    )
    sensors, strides = _sensors(config, scenario.participants, resources)
    return scenario, scene, dict(environment=environment, sensors=sensors, every_n_frames=strides)
