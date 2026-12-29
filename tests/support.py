"""Optional dependencies and shared fixtures for synthetic scenes."""

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import fields, replace
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest import TestCase, skipUnless
from unittest.mock import Mock

import numpy as np
import trimesh

from tactics.backend import (
    OpenGLRenderer,
    Raycaster,
    RayHits,
    RayPart,
    Renderer,
    RenderResult,
    RenderView,
)
from tactics.scene import Capture, RecordedCapture, Scene, SceneFrame, read_captures, write_captures
from tactics.sensor import Lidar, LidarScan, PinholeCamera

HAS_SCENE = find_spec("shapely") and find_spec("mapbox_earcut")
requires_scene = skipUnless(HAS_SCENE, "requires tactics[scene]")
requires_placements = skipUnless(
    find_spec("shapely") and find_spec("tactics2d"), "requires Shapely and Tactics2D"
)
requires_opengl = skipUnless(find_spec("moderngl"), "requires tactics[opengl]")
requires_raycasting = skipUnless(find_spec("open3d"), "requires tactics[raycasting]")
requires_backends = skipUnless(
    find_spec("moderngl") and find_spec("open3d"), "requires both backends"
)


def temporary_directory(case: TestCase) -> Path:
    """Keep the directory until the test finishes, even when setup fails."""
    directory = TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    return Path(directory.name)


def file_record(path: Path) -> dict[str, str]:
    return {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def write_manifest(directory: Path, manifest: dict, report: dict) -> None:
    """Write an asset pack and refresh the manifest's admission reference."""
    admission = directory / "admission.json"
    admission.write_text(json.dumps(report))
    manifest["admission"] = file_record(admission)
    (directory / "manifest.json").write_text(json.dumps(manifest))


def round_trip(captures: Capture | Iterable[Capture]) -> list[RecordedCapture]:
    """Read back the entire recording before removing its temporary files."""
    with TemporaryDirectory() as folder:
        return list(read_captures(write_captures(Path(folder, "run"), captures)))


def assert_channels_equal(
    case: TestCase,
    actual: RenderResult | LidarScan,
    expected: RenderResult | LidarScan,
    *,
    exclude: tuple[str, ...] = (),
    bitwise: bool = False,
) -> None:
    """Compare read-only measurements, optionally preserving exact bytes on disk."""
    case.assertIsInstance(actual, type(expected))
    for field in fields(expected):
        data = getattr(expected, field.name)
        if field.name in exclude or not isinstance(data, np.ndarray):
            continue
        result = getattr(actual, field.name)
        case.assertEqual(result.dtype, data.dtype, field.name)
        case.assertFalse(result.flags.writeable, field.name)
        if bitwise:
            case.assertEqual(result.shape, data.shape, field.name)
            case.assertEqual(result.tobytes(), data.tobytes(), field.name)
        else:
            np.testing.assert_array_equal(result, data, err_msg=field.name)


def camera(
    renderer: Renderer[RenderView, RenderResult],
    width: int,
    height: int,
    focal_px: float,
    *,
    sensor_id: str = "front",
    pose: np.ndarray | None = None,
    parent_node: str | None = None,
) -> PinholeCamera:
    """A centred pinhole camera with square pixels."""
    return PinholeCamera(
        sensor_id=sensor_id,
        renderer=renderer,
        width=width,
        height=height,
        fx_px=focal_px,
        fy_px=focal_px,
        pose=np.eye(4) if pose is None else pose,
        parent_node=parent_node,
    )


def forward_lidar(
    backend: Raycaster,
    pose: np.ndarray,
    *,
    sensor_id: str = "roof",
    parent_node: str | None = None,
    **options: Any,
) -> Lidar:
    """One beam along the mount's positive X axis."""
    return Lidar(
        sensor_id=sensor_id,
        backend=backend,
        pose=pose,
        parent_node=parent_node,
        azimuth_rad=[0],
        elevation_rad=[0],
        **options,
    )


def render_result(width: int, height: int, *, rgb: int = 0, depth_m: float = 1.0) -> RenderResult:
    return RenderResult(
        np.full((height, width, 3), rgb, "u1"), np.full((height, width), depth_m, "f4")
    )


def single_hit(distance_m: float = 1.0) -> RayHits:
    """A perpendicular wall in front of one forward beam."""
    return RayHits(
        np.array([[distance_m]], float),
        np.array([[[-1.0, 0, 0]]]),
        np.zeros((1, 1), int),
        (RayPart("wall"),),
    )


def frame_3d(world: trimesh.Scene, timestamp_ms: int = 0) -> SceneFrame:
    """Attach prebuilt geometry without running the optional map assembler."""
    return replace(Scene().update({}, timestamp_ms), scene_3d=world)


def child_metadata(world: trimesh.Scene, parent: str) -> dict[str, dict[str, Any]]:
    """Read Tactics metadata by child node, including instances of a shared mesh."""
    return {
        node: edge["metadata"]["tactics"]
        for source, node, edge in world.graph.to_edgelist()
        if source == parent
    }


def vehicle(
    pid: int | str,
    position_at_ms: Callable[[int], tuple[float, float]],
    *,
    size_m: tuple[float, float, float | None] = (4, 2, 1.5),
    kind: str = "vehicle",
) -> SimpleNamespace:
    """An always-active vehicle facing +X with a centre position in metres."""
    length, width, height = size_m
    return SimpleNamespace(
        id_=pid,
        type_=kind,
        length=length,
        width=width,
        height=height,
        geometry=None,
        is_active=lambda _: True,
        get_state=lambda t: SimpleNamespace(frame=t, heading=0, location=position_at_ms(t)),
    )


def recorded_participant(
    pid: int | str, states: Mapping[int, SimpleNamespace], **attributes: Any
) -> SimpleNamespace:
    """Expose the original state objects only at the given millisecond timestamps."""
    return SimpleNamespace(
        id_=pid,
        is_active=states.__contains__,
        get_state=states.__getitem__,
        trajectory=SimpleNamespace(frames=sorted(states)),
        **attributes,
    )


def replay_env(
    ego: SimpleNamespace, *others: SimpleNamespace, step_ms: int = 50
) -> SimpleNamespace:
    """Advance the ego along a known trajectory on each closed-loop step."""
    actors = {actor.id_: actor for actor in (ego, *others)}
    manager = SimpleNamespace(agent=ego, map_=None, participants=actors, step_size=step_ms)

    def _reset():
        ego.current_state = ego.get_state(0)
        return None, {}

    def _step(action):
        ego.current_state = ego.get_state(ego.current_state.frame + step_ms)
        return None, 0, False, False, {}

    return SimpleNamespace(
        unwrapped=SimpleNamespace(scenario_manager=manager), reset=_reset, step=_step
    )


@contextmanager
def skip_unavailable_egl(case: TestCase) -> Iterator[None]:
    """Allow a missing EGL driver, including during lazy replay initialization."""
    try:
        yield
    except RuntimeError as error:
        if "EGL driver" in str(error):
            case.skipTest(str(error))
        raise


def open_renderer(case: TestCase) -> OpenGLRenderer:
    """Give each test its own context and close it even if setup fails."""
    with skip_unavailable_egl(case):
        renderer = OpenGLRenderer()
    case.addCleanup(renderer.close)
    return renderer


def panel(side_m: float = 1, rgb: tuple[int, int, int] | None = None) -> trimesh.Trimesh:
    """A square in the YZ plane facing the sensor."""
    h = side_m / 2
    mesh = trimesh.Trimesh(
        vertices=[[0, -h, -h], [0, -h, h], [0, h, h], [0, h, -h]],
        faces=[[0, 1, 2], [0, 2, 3]],
        process=False,
    )
    if rgb is not None:
        mesh.visual.face_colors = [*rgb, 255]
    return mesh


def lod_registry(key: str, models: Mapping[int, trimesh.Scene]) -> Mock:
    """Resolve all participants to one model with selectable detail levels."""
    registry = Mock()
    registry.resolve.return_value = key
    registry.load.side_effect = lambda key, lod=0: models[lod]
    return registry


def car_template(*, level: int | None = None, tyre: trimesh.Trimesh | None = None) -> trimesh.Scene:
    """A shared body and wheel, optionally with a different mesh for each detail level."""
    template = trimesh.Scene()
    template.metadata["tactics"] = dict(
        key="car",
        revision="v1",
        dimensions_m=(4, 2, 1.5),
        maximum_steering_rad=0.5,
    )
    body = trimesh.creation.box(extents=(4, 2, 1.5))
    if level is not None:
        template.metadata["tactics"].update(available_lods=(0, 1, 2), lod_sha256=str(level))
        for _ in range(2 - level):
            body = body.subdivide()
    template.add_geometry(
        body,
        node_name="body",
        geom_name="paint",
        transform=trimesh.transformations.translation_matrix([0, 0, 0.75]),
        metadata={"tactics": {"part_id": "panel", "semantic": "vehicle"}},
    )
    template.graph.update(
        frame_to="hub",
        translation=[1, 0.8, 0.3],
        metadata={"tactics": {"radius_m": 0.3, "steer": False}},
    )
    template.add_geometry(
        tyre if tyre is not None else trimesh.creation.box(extents=(0.4, 0.2, 0.4)),
        geom_name="rubber",
        node_name="wheel",
        parent_node_name="hub",
        metadata={"tactics": {"part_id": "wheel", "semantic": "wheel"}},
    )
    return template
