"""Versioned, ordered observation files. Loading never constructs a traffic environment."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Any
from zipfile import BadZipFile

import numpy as np

from tactics.backend import RenderView
from tactics.sensor import CameraObservation, LidarScan

from ..environment import Environment
from ..labels import SEMANTIC_CLASSES, instance_index
from ..pose import _rigid_pose
from ..scene import _timestamp
from .capture import Capture, _camera_calibration
from .config import (
    _CAMERA_OPTIONAL,
    _CAMERA_REQUIRED,
    _LIDAR_OPTIONAL,
    _LIDAR_REQUIRED,
    _at,
    _check_calibration,
    _items,
    _record,
    _text,
    read_config,
)
from .provenance import _digest, _provenance

_FORMAT = "tactics.observations.v2"
# The on-disk contract is independent of incidental fields on sensor objects.
_CHANNELS = {
    "camera": {"rgb": "u", "depth_m": "f"},
    "lidar": {
        "points_m": "f",
        "ranges_m": "f",
        "intensities": "f",
        "geometric_hits": "b",
        "detected": "b",
        "semantic": "U",
        "instance": "U",
        "part_id": "U",
    },
}
_FULL_CAMERA = dict(_CHANNELS["camera"], normals="f", semantic="u", instance="u", motion_px="f")


@dataclass(frozen=True, slots=True)
class RecordedCapture:
    """Measurements at one source time in milliseconds, without live scene objects.

    Calibration retains the sensor-to-parent pose and the sensor-to-world pose
    in metres (+X forward, +Y left, +Z up). Angles are in radians. A standalone
    camera measurement with no mount information has only its world pose.
    """

    timestamp_ms: int
    observations: Mapping[str, CameraObservation | LidarScan]
    calibration: Mapping[str, Mapping[str, Any]]
    environment: Environment
    provenance: Mapping[str, Any]


def _plain(value):
    """Convert calibration and environment values to the types used in JSON."""
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _write_json(path, value):
    data = (
        json.dumps(value, allow_nan=False, sort_keys=True, ensure_ascii=False).encode("utf-8")
        + b"\n"
    )
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _file_digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def _channels(kind, fields, values, calibration):
    """Validate labels, masks and grid shape as well as numerical channels."""
    for key, dtype_kind in fields.items():
        if not isinstance(values[key], np.ndarray) or values[key].dtype.kind != dtype_kind:
            raise ValueError(f"Invalid array for {key}")
    if kind == "lidar":
        shape = (len(calibration["elevation_rad"]), len(calibration["azimuth_rad"]))
        if values["ranges_m"].shape != shape:
            raise ValueError("LiDAR angles do not match the firing grid")
    return {key: [value.dtype.str, list(value.shape)] for key, value in values.items()}


def _truth(metadata, values):
    """Validate the instance lookup and time reference independently of file hashes."""
    if not isinstance(metadata["instance_catalog"], Mapping):
        raise ValueError("Invalid instance catalog")
    catalog = {}
    for code, key in metadata["instance_catalog"].items():
        number = instance_index(_text(key, "instance key"))
        if str(number) != str(code):
            raise ValueError("Invalid instance catalog")
        catalog[number] = key
    stamp = metadata["motion_from_ms"]
    if stamp is not None:
        stamp = _timestamp(stamp)
    if not set(np.unique(values["instance"])).issubset({0, *catalog}):
        raise ValueError("Missing camera instance ID")
    if np.any(values["semantic"] >= len(SEMANTIC_CLASSES)):
        raise ValueError("Invalid semantic label")
    if not np.array_equal(values["instance"] > 0, np.isfinite(values["depth_m"])):
        raise ValueError("Instance labels must match camera coverage")
    if stamp is None and not np.isnan(values["motion_px"]).all():
        raise ValueError("Motion requires a reference timestamp")
    return dict(instance_catalog=catalog, motion_from_ms=stamp)


def _calibration(kind, name, spec):
    """Check the same fields before publishing a run and when opening it."""
    fields = (
        (*_CAMERA_REQUIRED, *_CAMERA_OPTIONAL)
        if kind == "camera"
        else (*_LIDAR_REQUIRED, *_LIDAR_OPTIONAL)
    )
    options = _record(spec, name, (*fields, "parent_node", "pose", "world_pose"))
    parent = options.pop("parent_node")
    if parent is not None:
        _text(parent, "parent_node")
    mount = options.pop("pose")
    world = options.pop("world_pose")
    _check_calibration({"pose": world, **options}, name)
    world = _rigid_pose(world)
    if mount is None:
        if kind != "camera" or parent is not None:
            raise ValueError("Missing sensor mount")
    else:
        _check_calibration({"pose": mount}, name)
        mount = _rigid_pose(mount)
        if parent is None and not np.array_equal(world, mount):
            raise ValueError("Fixed mount does not match the world pose")
    return world, options


def _write_frame(directory, index, shot):
    if not isinstance(shot, Capture):
        raise TypeError("Expected Capture instances")
    stamp = _timestamp(shot.frame.timestamp_ms)
    sensors, arrays = [], {}
    for i, (name, observation) in enumerate(shot.observations.items()):
        _text(name, "sensor_id")
        calibration = shot.calibration.get(name)
        if type(observation) is CameraObservation:
            kind = "camera"
            view = observation.view
            if calibration is None:
                calibration = dict(
                    _camera_calibration(view), parent_node=None, pose=None, world_pose=view.pose
                )
        elif type(observation) is LidarScan:
            kind = "lidar"
            if calibration is None:
                raise ValueError(f"Missing LiDAR calibration for {name!r}. Use capture_frame().")
        else:
            raise TypeError(f"Unsupported observation for {name!r}: {type(observation).__name__}")
        if observation.sensor_id != name or _timestamp(observation.timestamp_ms) != stamp:
            raise ValueError(f"Expected observation for {name!r} at {stamp} ms")
        calibration = _plain(calibration)
        world, options = _calibration(kind, name, calibration)
        if kind == "camera" and (
            not np.array_equal(world, view.pose) or options != _camera_calibration(view)
        ):
            raise ValueError(f"Mismatched camera calibration for {name!r}")
        full = kind == "camera" and observation.normals is not None
        fields = _FULL_CAMERA if full else _CHANNELS[kind]
        values = {key: getattr(observation, key) for key in fields}
        channels = _channels(kind, fields, values, calibration)
        sensor = dict(sensor_id=name, kind=kind, calibration=calibration, channels=channels)
        if full:
            sensor.update(
                instance_catalog=observation.instance_catalog,
                motion_from_ms=observation.motion_from_ms,
            )
            sensor.update(_truth(sensor, values))
        sensors.append(sensor)
        # IDs are arbitrary user strings. Never interpret them as file or archive paths.
        arrays.update({f"s{i}_{key}": value for key, value in values.items()})

    stem = f"frame_{index:06d}"
    metadata = dict(
        timestamp_ms=stamp,
        environment=_plain(asdict(shot.frame.environment)),
        provenance=_provenance(shot.frame, shot._snapshot),
        sensors=sensors,
    )
    meta_hash = _write_json(directory / f"{stem}.json", metadata)
    data = directory / f"{stem}.npz"
    np.savez_compressed(data, **arrays)
    return dict(
        frame=stem, timestamp_ms=stamp, metadata_sha256=meta_hash, data_sha256=_file_digest(data)
    )


def write_captures(path: str | Path, captures: Capture | Iterable[Capture]) -> Path:
    """Publish a new observation directory and return its path.

    Consume a single Capture or stream a finite iterable once, in caller order.
    Timestamps may repeat or go backwards. Only built-in raw measurements are
    supported. On failure propagate the error and discard the incomplete run.
    """
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(captures, Capture):
        captures = (captures,)
    with TemporaryDirectory(dir=path.parent, prefix=".observations-") as tmp:
        folder = Path(tmp)
        frames = [_write_frame(folder, i, shot) for i, shot in enumerate(captures)]
        if not frames:
            raise ValueError("Expected at least one capture")
        _write_json(
            folder / "manifest.json",
            dict(format=_FORMAT, frames=frames, frames_sha256=_digest(frames)),
        )
        # A caller-supplied iterator could have created the destination meanwhile.
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        folder.rename(path)
    return path


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _restore(kind, name, stamp, calibration, values, truth):
    world, options = _calibration(kind, name, calibration)
    if kind == "camera":
        view = RenderView(**options, pose=world)
        return CameraObservation(sensor_id=name, timestamp_ms=stamp, view=view, **values, **truth)
    return LidarScan(sensor_id=name, timestamp_ms=stamp, **values)


def _read_frame(directory, entry, index):
    stem = f"frame_{index:06d}"
    _record(entry, stem, ("frame", "timestamp_ms", "metadata_sha256", "data_sha256"))
    if entry["frame"] != stem:
        raise ValueError(f"Expected {stem} in manifest order")
    metadata = directory / f"{stem}.json"
    data = directory / f"{stem}.npz"
    for path, key in ((metadata, "metadata_sha256"), (data, "data_sha256")):
        if path.is_symlink() or _file_digest(path) != entry[key]:
            raise ValueError(f"Checksum mismatch: {path.name}")
    record = _record(
        read_config(metadata), stem, ("timestamp_ms", "environment", "provenance", "sensors")
    )
    stamp = _timestamp(record["timestamp_ms"])
    if stamp != _timestamp(entry["timestamp_ms"]):
        raise ValueError("Timestamp differs from manifest")
    environment = Environment(**record["environment"])
    provenance = _record(
        record["provenance"],
        "provenance",
        (
            "episode_id",
            "seed",
            "participants",
            "assets",
            "world_sha256",
            "environment_sha256",
            "assets_sha256",
        ),
    )
    if _digest(record["environment"]) != provenance["environment_sha256"]:
        raise ValueError("Environment checksum mismatch")

    observations, calibration = {}, {}
    with np.load(data, allow_pickle=False) as archive:
        expected = []
        for i, sensor in _items(record, "sensors"):
            name = _text(sensor["sensor_id"], "sensor_id")
            kind = sensor["kind"]
            if name in observations or kind not in _CHANNELS:
                raise ValueError(f"Duplicate or unsupported sensor {name!r}")
            spec = sensor["calibration"]
            full = kind == "camera" and "normals" in sensor["channels"]
            extra = ("instance_catalog", "motion_from_ms") if full else ()
            _record(
                sensor, f"sensors[{i}]", ("sensor_id", "kind", "calibration", "channels", *extra)
            )
            fields = _FULL_CAMERA if full else _CHANNELS[kind]
            keys = {key: f"s{i}_{key}" for key in fields}
            expected.extend(keys.values())
            values = {key: archive[label] for key, label in keys.items()}
            if sensor["channels"] != _channels(kind, fields, values, spec):
                raise ValueError(f"Channel metadata mismatch for {name!r}")
            truth = _truth(sensor, values) if full else {}
            observations[name] = _restore(kind, name, stamp, spec, values, truth)
            calibration[name] = spec
        if sorted(archive.files) != sorted(expected):
            raise ValueError("Unexpected or duplicate NPZ channels")
    return RecordedCapture(
        stamp,
        MappingProxyType(observations),
        _freeze(calibration),
        environment,
        _freeze(provenance),
    )


def read_captures(path: str | Path) -> Iterator[RecordedCapture]:
    """Verify a tactics.observations.v2 manifest and yield each checked frame.

    Iterate to the end to validate the entire recording. A missing file raises
    FileNotFoundError. Corrupt or unsupported records raise ValueError.
    """
    path = Path(path)
    with _at(path / "manifest.json"):
        manifest = _record(
            read_config(path / "manifest.json"), "manifest", ("format", "frames", "frames_sha256")
        )
        if manifest["format"] != _FORMAT:
            raise ValueError("Unsupported observation format")
        frames = manifest["frames"]
        if (
            not isinstance(frames, list)
            or not frames
            or _digest(frames) != manifest["frames_sha256"]
        ):
            raise ValueError("Invalid frame list or checksum")
    for i, entry in enumerate(frames):
        with _at(path / f"frame_{i:06d}"):
            try:
                result = _read_frame(path, entry, i)
            except (BadZipFile, EOFError) as exc:
                raise ValueError("Invalid observation archive") from exc
        yield result
