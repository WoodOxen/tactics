"""Validate version 1 replay descriptions without constructing runtime objects."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from numbers import Integral
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    """A parsed run with resolved file paths and native participant IDs."""

    source: Path
    seed: int
    environment: dict
    assets: dict
    bindings: dict[int | str, str]
    placements: tuple[dict, ...]
    sensors: tuple[dict, ...]
    textured: bool


# Keep the v1 file format independent of changes to Python constructors.
_CAMERA_REQUIRED = ("width", "height", "fx_px", "fy_px")
_CAMERA_OPTIONAL = ("cx_px", "cy_px", "near_m", "far_m")
_LIDAR_REQUIRED = ("azimuth_rad", "elevation_rad")
_LIDAR_OPTIONAL = (
    "min_range_m",
    "max_range_m",
    "intensity_threshold",
    "range_noise_std_m",
    "intensity_noise_std",
    "seed",
    "semantic_reflectance",
    "material_reflectance",
)


def read_config(path: Path) -> dict:
    """Reject duplicate object keys before the JSON decoder can discard them."""

    def unique(pairs):
        record = {}
        for key, value in pairs:
            if key in record:
                raise ValueError(f"Duplicate JSON field {key!r}")
            record[key] = value
        return record

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def _record(value, location, required=(), optional=()):
    if not isinstance(value, Mapping):
        raise ValueError(f"{location}: expected an object")
    for key in required:
        if key not in value:
            raise ValueError(f"{location}.{key}: missing field")
    for key in value:
        if key not in required and key not in optional:
            raise ValueError(f"{location}.{key}: unknown field")
    return dict(value)


def _items(record, name, prefix=""):
    items = record.get(name, [])
    if not isinstance(items, list):
        raise ValueError(f"{prefix}{name}: expected an array")
    return enumerate(items)


def _text(value, location):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{location}: expected a non-empty string")
    return value


def _path(base, value, location):
    path = (base / _text(value, location)).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{location}: missing file {path}")
    return path


def _number(value, location):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError(f"{location}: expected a finite number")


@contextmanager
def _at(location):
    try:
        yield
    except (ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
        raise ValueError(f"{location}: {exc}") from exc


def _participant_id(value, location):
    if type(value) not in (int, str):
        raise ValueError(f"{location}.participant_id: unknown participant {value!r}")
    return value


def _bindings(run):
    bindings = {}
    for i, item in _items(run, "bindings"):
        loc = f"bindings[{i}]"
        item = _record(item, loc, ("participant_id", "asset"))
        pid = _participant_id(item["participant_id"], loc)
        if pid in bindings:
            raise ValueError(f"{loc}.participant_id: duplicate binding for {pid!r}")
        bindings[pid] = _text(item["asset"], f"{loc}.asset")
    return bindings


def _assets(run, base):
    assets = _record(run.get("assets", {}), "assets", optional=("catalog", "glbs"))
    if "catalog" in assets:
        assets["catalog"] = _path(base, assets["catalog"], "assets.catalog")
    glbs = []
    for i, item in _items(assets, "glbs", "assets."):
        loc = f"assets.glbs[{i}]"
        options = _record(item, loc, ("key", "path"), ("up_axis", "metres_per_unit"))
        _text(options["key"], f"{loc}.key")
        options["path"] = _path(base, options["path"], f"{loc}.path")
        if "metres_per_unit" in options:
            _number(options["metres_per_unit"], f"{loc}.metres_per_unit")
        glbs.append(options)
    if "glbs" in assets:
        assets["glbs"] = glbs
    return assets


def _placements(run):
    for i, item in _items(run, "placements"):
        loc = f"placements[{i}]"
        options = _record(
            item,
            loc,
            ("placement_id", "asset", "position_m"),
            ("yaw_rad", "minimum_road_clearance_m"),
        )
        if not isinstance(options["position_m"], (list, tuple)):
            raise ValueError(f"{loc}.position_m: expected an XY array in metres")
        options["position_m"] = tuple(options["position_m"])
        yield options


def _textured_backend(run):
    options = _record(
        run.get("backend", {}), "backend", optional=("renderer", "raycaster", "textured")
    )
    if options.get("renderer", "opengl") != "opengl":
        raise ValueError("backend.renderer: expected 'opengl'")
    if options.get("raycaster", "open3d") != "open3d":
        raise ValueError("backend.raycaster: expected 'open3d'")
    textured = options.get("textured", True)
    if not isinstance(textured, bool):
        raise ValueError("backend.textured: expected a boolean")
    return textured


def _check_calibration(options, loc):
    # Reject implicit JSON conversions (e.g. true as a focal length or "1" in a
    # matrix). Sensor constructors check geometry, array shapes and limits.
    for key, value in options.items():
        field = f"{loc}.{key}"
        if key in {"kind", "sensor_id", "participant_id", "every_n_frames"} or (
            key in {"cx_px", "cy_px"} and value is None
        ):
            continue
        if key in {"pose", "azimuth_rad", "elevation_rad"}:
            rows = value if key == "pose" else (value,)
            with _at(field):
                for row in rows:
                    for number in row:
                        _number(number, key)
        elif key in {"semantic_reflectance", "material_reflectance"}:
            if not isinstance(value, Mapping):
                raise ValueError(f"{field}: expected a reflectance table")
            for role, coefficient in value.items():
                _number(coefficient, f"{field}.{role}")
        else:
            _number(value, field)


def _check_stride(value, location):
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
        raise ValueError(f"{location}: expected a positive integer")


def _sensors(run):
    names = set()
    for i, item in _items(run, "sensors"):
        loc = f"sensors[{i}]"
        if not isinstance(item, Mapping) or item.get("kind") not in ("camera", "lidar"):
            raise ValueError(f"{loc}.kind: expected 'camera' or 'lidar'")
        if item["kind"] == "camera":
            required, optional = _CAMERA_REQUIRED, _CAMERA_OPTIONAL
        else:
            required, optional = _LIDAR_REQUIRED, _LIDAR_OPTIONAL
        options = _record(
            item,
            loc,
            ("kind", "sensor_id", "pose", *required),
            ("participant_id", "every_n_frames", *optional),
        )
        name = _text(options["sensor_id"], f"{loc}.sensor_id")
        if name in names:
            raise ValueError(f"{loc}.sensor_id: duplicate sensor {name!r}")
        names.add(name)
        _check_stride(options.get("every_n_frames", 1), f"{loc}.every_n_frames")
        if "participant_id" in options:
            _participant_id(options["participant_id"], loc)
        _check_calibration(options, loc)
        yield options


def parse_config(config: Mapping[str, Any], base: Path) -> ReplayConfig:
    """Validate a replay document relative to its file or caller-supplied directory."""
    run = _record(
        config,
        "run",
        ("schema_version", "mode", "source"),
        ("assets", "bindings", "placements", "seed", "environment", "sensors", "backend"),
    )
    if type(run["schema_version"]) is not int or run["schema_version"] != 1:
        raise ValueError("schema_version: expected integer 1")
    if run["mode"] != "replay":
        raise ValueError("mode: expected 'replay'")
    seed = run.get("seed", 0)
    if type(seed) is not int or seed < 0:
        raise ValueError("seed: expected a non-negative integer")
    source = _record(run["source"], "source", ("kind", "path"))
    if source["kind"] != "tactics2d":
        raise ValueError("source.kind: expected 'tactics2d'")
    path = _path(base, source["path"], "source.path")

    environment = _record(
        run.get("environment", {}),
        "environment",
        optional=("sun_azimuth_rad", "sun_elevation_rad", "fog_extinction_per_m"),
    )
    for key, value in environment.items():
        if value is not None or key == "fog_extinction_per_m":
            _number(value, f"environment.{key}")
    return ReplayConfig(
        source=path,
        seed=seed,
        environment=environment,
        assets=_assets(run, base),
        bindings=_bindings(run),
        placements=tuple(_placements(run)),
        sensors=tuple(_sensors(run)),
        textured=_textured_backend(run),
    )
