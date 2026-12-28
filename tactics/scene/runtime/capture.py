"""Shared scene sampling, sensor grouping and same-frame measurement."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..environment import Environment
from ..scene import Scene, SceneFrame
from .config import _CAMERA_OPTIONAL, _CAMERA_REQUIRED, _LIDAR_OPTIONAL, _LIDAR_REQUIRED
from .provenance import _snapshot

if TYPE_CHECKING:
    from concurrent.futures import ThreadPoolExecutor

    from tactics2d.participant.element import ParticipantBase

    from tactics.sensor import Sensor

    from .provenance import _Source


@dataclass(frozen=True, slots=True)
class Capture:
    """One shared frame and measurements keyed by sensor ID.

    For built-in sensors, calibration includes the sensor-to-parent pose and
    the sensor-to-world pose in metres, with angles in radians.
    """

    frame: SceneFrame
    observations: Mapping[str, Any]
    calibration: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({}), repr=False, compare=False, kw_only=True
    )
    _snapshot: _Source | None = field(default=None, repr=False, compare=False, kw_only=True)


def _camera_calibration(view):
    return {key: getattr(view, key) for key in (*_CAMERA_REQUIRED, *_CAMERA_OPTIONAL)}


def _references(shot):
    """Retain one visibility grid per measured camera, never the live scene."""
    from tactics.sensor import CameraObservation

    return {
        name: obs._motion
        for name, obs in shot.observations.items()
        if isinstance(obs, CameraObservation) and obs._motion is not None
    }


def _calibrations(frame, sensors, observations, resolved):
    """Retain the calibrated values, never the renderer or the raycaster."""
    from tactics.sensor import CameraObservation, Lidar, LidarScan, PinholeCamera

    result = {}
    for name, sensor in sensors.items():
        measurement = observations[name]
        if isinstance(sensor, PinholeCamera) and isinstance(measurement, CameraObservation):
            values = _camera_calibration(measurement.view)
            world = measurement.view.pose
        elif isinstance(sensor, Lidar) and isinstance(measurement, LidarScan):
            values = {key: getattr(sensor, key) for key in (*_LIDAR_REQUIRED, *_LIDAR_OPTIONAL)}
            world = sensor.pose if sensor.parent_node is None else resolved.get(name)
            if world is None:
                world = sensor.world_pose(frame)
        else:
            continue
        values.update(parent_node=sensor.parent_node, pose=sensor.pose, world_pose=world)
        result[name] = MappingProxyType(values)
    return MappingProxyType(result)


def _validate_sensors(sensors):
    for name, sensor in sensors.items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or getattr(sensor, "sensor_id", name) != name
        ):
            raise ValueError(f"Invalid or mismatched sensor ID {name!r}")
        if not callable(getattr(sensor, "capture", None)):
            raise TypeError(f"Sensor {name!r} must implement capture(frame)")


def _views(frame, sensors, resolved):
    """Ask scheduled sensors for their detail requirements before committing geometry."""
    views = []
    for name, sensor in sensors.items():
        prepare = getattr(type(sensor), "_prepare_view", None)
        if prepare is not None:
            request, resolved[name] = prepare(sensor, frame)
            views.append(request)
        elif getattr(sensor, "requires_3d", True):
            # An uncalibrated sensor may inspect any part at full resolution.
            return []
    return views


def _capture_sensors(frame, sensors, resolved):
    """Group compatible measurements without changing the requested output order."""
    from tactics.sensor import Lidar

    groups = {}
    for name, sensor in sensors.items():
        batch = getattr(type(sensor), "_batch_key", None)
        key = batch(sensor) if batch and len(sensors) > 1 else None
        groups.setdefault(name if key is None else key, {})[name] = sensor

    observations = dict.fromkeys(sensors)
    for group in groups.values():
        name, first = next(iter(group.items()))
        if len(group) > 1:
            observations.update(first._capture_batch(frame, group.values(), resolved))
        else:
            view = resolved.get(name)
            if view is None and type(first) is Lidar and first.parent_node is not None:
                # LidarScan lacks a view. Keep the exact pose used for tracing.
                view = resolved[name] = first.world_pose(frame)
            observations[name] = (
                first.capture(frame) if view is None else first._capture_at(frame, view)
            )
    return observations


def _capture_parallel(frame, sensors, resolved, executor):
    """Keep GL on the caller's thread and join one serial batch of CPU scans."""
    from tactics.backend import Open3DRaycaster, OpenGLRenderer
    from tactics.sensor import Lidar, PinholeCamera

    cameras, lasers = {}, {}
    for name, sensor in sensors.items():
        if type(sensor) is PinholeCamera and type(sensor.renderer) is OpenGLRenderer:
            cameras[name] = sensor
        elif type(sensor) is Lidar and type(sensor.backend) is Open3DRaycaster:
            lasers[name] = sensor
        else:
            # Custom sensors or backends can share state or depend on call order.
            return _capture_sensors(frame, sensors, resolved)
    if not cameras or not lasers:
        return _capture_sensors(frame, sensors, resolved)

    # Trimesh lazily writes caches even on read-only graphs. Resolve mounts
    # and build indices here. Worker traces reuse those indices by identity.
    for name, laser in lasers.items():
        if resolved.get(name) is None:
            resolved[name] = laser.world_pose(frame)
    for backend in dict.fromkeys(laser.backend for laser in lasers.values()):
        backend.prepare(frame.scene_3d)

    pending = executor.submit(_capture_sensors, frame, lasers, resolved)
    try:
        images = _capture_sensors(frame, cameras, resolved)
    finally:
        # Also drain on draw failure before the caller can reset or close.
        scans = pending.result()
    return {name: images[name] if name in images else scans[name] for name in sensors}


def capture_frame(
    scene: Scene,
    participants: Mapping[int | str, ParticipantBase],
    timestamp_ms: int,
    sensors: Mapping[str, Sensor[Any]],
    environment: Environment = Environment(),
    *,
    build_3d: bool | None = None,
    previous: Capture | None = None,
) -> Capture:
    """Sample a single instant and share one calibrated frame across all sensors.

    The caller owns the sensors and their backends. Direct capture and scheduled
    replay use the same path, including any mounts relative to moving parents.
    Pinhole cameras sharing a renderer can use its optional render_many method.
    Pass an earlier live capture from this scene to measure camera pixel motion.
    """
    return _capture_frame(
        scene,
        participants,
        timestamp_ms,
        sensors,
        environment,
        build_3d=build_3d,
        references=_references(previous) if previous is not None else None,
    )


def _capture_frame(
    scene: Scene,
    participants: Mapping[int | str, ParticipantBase],
    timestamp_ms: int,
    sensors: Mapping[str, Sensor[Any]],
    environment: Environment = Environment(),
    *,
    build_3d: bool | None = None,
    executor: ThreadPoolExecutor | None = None,
    references=None,
) -> Capture:
    """Commit a single scene snapshot before scheduling any measurements."""
    _validate_sensors(sensors)
    if build_3d is None:
        build_3d = any(getattr(sensor, "requires_3d", False) for sensor in sensors.values())
    resolved = {}
    if build_3d and scene.placements and getattr(scene.update, "__func__", None) is Scene.update:
        frame = scene._update(
            participants,
            timestamp_ms,
            environment,
            build_3d,
            resolve_views=lambda frame: _views(frame, sensors, resolved),
        )
    else:
        # A custom update implementation owns assembly and frame publication.
        frame = scene.update(participants, timestamp_ms, environment, build_3d=build_3d)
    if references:
        from tactics.sensor import PinholeCamera

        for name, ref in references.items():
            camera = sensors.get(name)
            if type(camera) is PinholeCamera:
                view = resolved.get(name) or camera.view_at(frame)
                resolved[name] = camera._reference_view(view, ref, timestamp_ms)
    if executor is not None and len(sensors) > 1:
        observations = _capture_parallel(frame, sensors, resolved, executor)
    else:
        observations = _capture_sensors(frame, sensors, resolved)
    return Capture(
        frame,
        MappingProxyType(observations),
        calibration=_calibrations(frame, sensors, observations, resolved),
        _snapshot=_snapshot(scene, frame),
    )
