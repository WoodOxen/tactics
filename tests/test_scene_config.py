"""Portable replay files, native ID references and optional backend lifetime."""

import json
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import support
import trimesh

from tactics.scene import Replay, participant_node
from tactics.scene.runtime.config import parse_config

CAMERA = dict(
    kind="camera",
    sensor_id="front",
    width=5,
    height=3,
    fx_px=4,
    fy_px=4,
    pose=np.eye(4).tolist(),
)
LIDAR = dict(
    kind="lidar", sensor_id="lidar", pose=np.eye(4).tolist(), azimuth_rad=[0], elevation_rad=[0]
)


class ConfigUnitTests(unittest.TestCase):
    def setUp(self):
        self.folder = support.temporary_directory(self)
        self.path = self.folder / "run.json"
        source_path = self.folder / "road.tactics"
        source_path.touch()
        self.config = {
            "schema_version": 1,
            "mode": "replay",
            "source": {"kind": "tactics2d", "path": source_path.name},
        }

        # test_crossing exercises the native Tactics2D decoder.
        actors = {pid: support.vehicle(pid, lambda _: (0, 0)) for pid in (8, "8")}
        self.scenario = SimpleNamespace(id_="trip", map_=None, participants=actors, frames=[10, 50])
        patcher = patch("tactics.scene.runtime.build.load_scenario", return_value=self.scenario)
        self.loader = patcher.start()
        self.addCleanup(patcher.stop)

    def _load(self, **options):
        self.path.write_text(json.dumps({**self.config, **options}), encoding="utf-8")
        return Replay.load(self.path)

    def test_parse_resolves_paths_without_opening_source_or_assets(self):
        glb = self.folder / "empty.glb"
        glb.touch()
        config = dict(self.config, assets={"glbs": [{"key": "item", "path": glb.name}]})
        parsed = parse_config(config, self.folder)
        self.loader.assert_not_called()
        self.assertEqual(parsed.source, (self.folder / "road.tactics").resolve())
        self.assertEqual(parsed.assets["glbs"][0]["path"], glb.resolve())
        self.assertEqual(config["assets"]["glbs"][0]["path"], glb.name)

    def test_failed_construction_releases_owned_resources(self):
        with patch("tactics.scene.runtime.build._Backends") as backends:
            with self.assertRaisesRegex(ValueError, r"run\.json.*sensors\[1\].*dimensions"):
                self._load(sensors=[LIDAR, dict(CAMERA, width=0)])
            backends.return_value.close.assert_called_once_with()
        self.scenario.frames = []
        with patch("tactics.scene.runtime.build._Backends") as backends:
            with self.assertRaisesRegex(ValueError, "timestamps_ms"):
                self._load(sensors=[CAMERA])
            backends.return_value.close.assert_called_once_with()

    def test_config_preserves_typed_bindings_and_lazy_catalog(self):
        key = "vehicle/dynamic/sedan"
        catalog = self.folder / "catalog.json"
        catalog.write_text(json.dumps({"assets": {key: "."}}))
        report = {"runtime_admitted": True, "scope": {"episodes": {"trip": ["8"]}}}
        manifest = {
            "runtime_admitted": True,
            "bbox": [4, 2, 1.5],
            "wheel_anchors": [{"name": "front"}],
        }
        support.write_manifest(self.folder, manifest, report)
        config = dict(
            self.config,
            assets={"catalog": catalog.name},
            bindings=[{"participant_id": 8, "asset": key}],
            environment={"fog_extinction_per_m": 0.1},
            sensors=[dict(CAMERA, participant_id="8"), LIDAR],
            seed=27,
        )
        before = deepcopy(config)
        with Replay.from_config(config, base_dir=self.folder) as run:
            frame = run.sample(50)
            self.assertEqual(frame.asset_keys, {8: key, "8": None})
            self.assertEqual(frame.environment.fog_extinction_per_m, 0.1)
            self.assertEqual(run.sensors["front"].parent_node, participant_node("8"))
            self.assertIsNone(run.sensors["lidar"].parent_node)
            self.assertEqual(run.sensors["lidar"].seed, 27)
        self.assertEqual(config, before)

    def test_one_lazy_renderer_for_only_the_due_views(self):
        image = support.render_result(CAMERA["width"], CAMERA["height"])
        sensors = [CAMERA, dict(CAMERA, sensor_id="back", every_n_frames=2)]
        for batched in (False, True):
            with (
                self.subTest(batched=batched),
                patch("tactics.backend.OpenGLRenderer") as factory,
                patch("tactics.backend.Open3DRaycaster") as caster,
            ):
                renderer = factory.return_value
                renderer.render.return_value = image
                if batched:
                    renderer.render_many = Mock(return_value=(image, image))
                with self._load(sensors=sensors, backend={"textured": False}) as replay:
                    replay.sample(10)
                    factory.assert_not_called()
                    first = replay.capture(10, build_3d=False)
                    second = replay.capture(50, build_3d=False)
                    self.assertEqual(list(first.observations), ["front", "back"])
                    self.assertEqual(list(second.observations), ["front"])
                    factory.assert_called_once_with(textured=False)
                    caster.assert_not_called()
                    if batched:
                        renderer.render_many.assert_called_once()
                replay.close()
                renderer.close.assert_called_once_with()

    def test_report_config_path_and_bad_fields(self):
        # Reject a misplaced camera field before decoding the recording.
        with self.assertRaisesRegex(ValueError, r"run\.json.*sensors\[0\].cx_px"):
            self._load(sensors=[dict(LIDAR, cx_px=5)])
        self.loader.assert_not_called()

        binding = {"participant_id": 8, "asset": "vehicle/dynamic/car"}
        cases = [
            ({"schema_version": True}, "schema_version"),
            ({"schema_version": 2}, "schema_version"),
            ({"mode": "interactive"}, "mode"),
            ({"fps": 10}, "fps"),
            ({"source": {"kind": "raw", "path": "a"}}, "source.kind"),
            ({"seed": True}, "seed"),
            ({"environment": {"fog": 1}}, "environment.fog"),
            ({"environment": {"sun_elevation_rad": 1}}, "environment"),
            ({"environment": {"fog_extinction_per_m": float("inf")}}, "fog_extinction_per_m"),
            (
                {"assets": {"glbs": [{"key": "x", "path": "x.glb", "scale": 1}]}},
                "assets.glbs[0].scale",
            ),
            ({"bindings": [binding, binding]}, "bindings[1].participant_id"),
            ({"bindings": [binding]}, "not admitted"),
            ({"bindings": [dict(binding, participant_id=True)]}, "participant_id"),
            ({"backend": {"renderer": "unknown"}}, "backend.renderer"),
            ({"sensors": [dict(CAMERA, participant_id=9)]}, "sensors[0].participant_id"),
            ({"sensors": [dict(CAMERA, pose=[[1]])]}, "sensors[0]"),
            ({"sensors": [dict(CAMERA, max_range_m=10)]}, "sensors[0].max_range_m"),
            ({"sensors": [dict(kind="lidar", sensor_id="roof")]}, "sensors[0].pose"),
            ({"sensors": [dict(CAMERA, fx_px=True)]}, "sensors[0].fx_px"),
            ({"sensors": [CAMERA, CAMERA]}, "sensors[1].sensor_id"),
            ({"sensors": [dict(LIDAR, every_n_frames=0)]}, "sensors[0].every_n_frames"),
            ({"sensors": [dict(LIDAR, azimuth_rad=["0"])]}, "azimuth_rad"),
        ]
        for options, key in cases:
            with self.subTest(options=options):
                with self.assertRaises(ValueError) as error:
                    self._load(**options)
                self.assertIn(str(self.path), str(error.exception))
                self.assertIn(key, str(error.exception))

    def test_invalid_json_and_missing_files_report_the_run_path(self):
        for text, error in (
            ('{"mode":', "line 1"),
            ('{"mode":"replay","mode":"other"}', "Duplicate.*mode"),
        ):
            self.path.write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, f"run.json.*{error}"):
                Replay.load(self.path)
        with self.assertRaisesRegex(FileNotFoundError, "run.json.*missing.glb"):
            self._load(assets={"glbs": [{"key": "cube", "path": "missing.glb"}]})
        with self.assertRaisesRegex(FileNotFoundError, "run.json.*source.path.*missing.tactics"):
            self._load(source={"kind": "tactics2d", "path": "missing.tactics"})

    def test_placements_validated_without_3d_assembly(self):
        box = self.folder / "box.glb"
        trimesh.creation.box().export(box)
        assets = {"glbs": [{"key": "box", "path": box.name, "metres_per_unit": 2}]}
        position = {"placement_id": "left", "asset": "box", "position_m": [4, 5]}
        with self._load(assets=assets, placements=[position]) as run:
            self.assertEqual(run.scene.placements[0].position_m, (4, 5))
            np.testing.assert_allclose(run.scene.assets.load("box").extents, (2, 2, 2))
            self.assertIsNone(run.scene.frame)
        with self.assertRaisesRegex(
            ValueError, r"run\.json.*placements\[1\]\.placement_id.*duplicate"
        ):
            self._load(assets=assets, placements=[position, position])
        for field, invalid in (
            ("position_m", "45"),
            ("yaw_rad", float("nan")),
            ("minimum_road_clearance_m", -1),
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, rf"run\.json.*placements\[0\].*{field}"),
            ):
                self._load(assets=assets, placements=[{**position, field: invalid}])
