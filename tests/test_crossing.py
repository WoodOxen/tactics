"""Replay a native crossing with a roadside GLB and optional vehicle sensors."""

import json
import unittest
from importlib.util import find_spec
from math import atan

import numpy as np
import support
import trimesh

from tactics.scene import Replay, instance_index, participant_node


@support.requires_scene
@unittest.skipUnless(
    find_spec("tactics2d") and find_spec("tactics2d.scenario"), "requires Tactics2D"
)
class CrossingIntegrationTests(unittest.TestCase):
    def setUp(self):
        from shapely import LineString
        from tactics2d.map.element import Lane, Map
        from tactics2d.participant.element import Pedestrian, Vehicle
        from tactics2d.participant.trajectory import State
        from tactics2d.scenario import Scenario

        road = Map(name="crossing")
        road.add_lane(
            Lane(
                "east",
                left_side=LineString([(-10, 2), (15, 2)]),
                right_side=LineString([(-10, -2), (15, -2)]),
            )
        )
        car = Vehicle(8, length=4, width=2, height=1.5)
        walker = Pedestrian("walker")
        scenario = Scenario(
            id_="crossing",
            participants={car.id_: car, walker.id_: walker},
            map_=road,
            time_range=(0, 2500),
            fps=2,
            ego_id=car.id_,
        )
        for stamp in scenario.frames:
            seconds = stamp / 1000
            car.add_state(State(stamp, x=-5 + 2 * seconds, y=0, heading=0))
            if 500 <= stamp <= 1500:
                walker.add_state(State(stamp, x=3, y=seconds - 1, heading=np.pi / 2))

        folder = support.temporary_directory(self)
        self.source = folder / "crossing.tactics"
        scenario.save(self.source)
        trimesh.creation.box(extents=(0.5, 1, 2)).export(folder / "cabinet.glb")
        self.path = folder / "run.json"
        self.run_config = {
            "schema_version": 1,
            "mode": "replay",
            "source": {"kind": "tactics2d", "path": self.source.name},
            "assets": {"glbs": [{"key": "box", "path": "cabinet.glb", "up_axis": "Z"}]},
            "placements": [{"placement_id": "cabinet", "asset": "box", "position_m": [6, 3.5]}],
        }

    def _load(self, *sensors):
        self.path.write_text(json.dumps(dict(self.run_config, sensors=sensors)), encoding="utf-8")
        return Replay.load(self.path)

    def test_native_recording_and_config_report_missing_mount_and_bad_source(self):
        with Replay.load(self.source) as native:
            self.assertEqual(native.scenario.id_, "crossing")
            self.assertEqual(native.timestamps_ms, (0, 500, 1000, 1500, 2000))
            self.assertEqual(native.sample(0).map_.name, "crossing")
        sensor = dict(
            kind="lidar",
            sensor_id="head",
            participant_id="walker",
            pose=np.eye(4).tolist(),
            azimuth_rad=[0],
            elevation_rad=[0],
        )
        with self._load(sensor) as replay:
            self.assertEqual(replay.timestamps_ms, native.timestamps_ms)
            with self.assertRaisesRegex(ValueError, "absent"):
                replay.capture(0)
        self.source.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, r"run\.json.*source.path.*crossing\.tactics"):
            self._load()

    def test_pedestrian_enters_and_leaves_static_layout(self):
        with self._load() as replay:
            for stamp in replay.timestamps_ms:
                frame = replay.sample(stamp, build_3d=True)
                present = 500 <= stamp <= 1500
                self.assertEqual(set(frame.asset_keys), {8, "walker"} if present else {8})
                graph = frame.scene_3d.graph
                self.assertEqual(participant_node("walker") in graph.nodes, present)
                pose, _ = graph["static/str:cabinet"]
                np.testing.assert_allclose(pose[:3, 3], [6, 3.5, 0])

    @support.requires_backends
    def test_pedestrian_occludes_the_same_road_point_in_both_sensors(self):
        pose = trimesh.transformations.translation_matrix([0, 0, 2.4])
        mount = {"participant_id": 8, "pose": pose.tolist()}
        # The central beam in row 0 passes through pixel (40, 55), 25 px below the centre.
        sensors = (
            dict(
                kind="camera", sensor_id="front", width=81, height=61, fx_px=100, fy_px=100, **mount
            ),
            dict(
                kind="lidar",
                sensor_id="roof",
                azimuth_rad=np.linspace(-0.5, 0.5, 41).tolist(),
                elevation_rad=[-atan(25 / 100), -0.15],
                **mount,
            ),
        )
        with support.skip_unavailable_egl(self), self._load(*sensors) as replay:
            captures = list(replay)
            repeated = replay.capture(1000)
            # A seek changes the camera motion reference, but not the current measurements.
            original = captures[2].observations
            support.assert_channels_equal(self, repeated.observations["roof"], original["roof"])
            support.assert_channels_equal(
                self, repeated.observations["front"], original["front"], exclude=("motion_px",)
            )

        # Both views hit the cabinet's near face at x = 6 - 0.25 m from the car at x = -5 m.
        first = captures[0].observations
        self.assertAlmostEqual(first["front"].depth_m[45, 6], 10.75, places=5)
        self.assertAlmostEqual(first["roof"].points_m[1, 33, 0], 5.75, places=5)

        walker = participant_node("walker")
        for stamp, result in zip(range(0, 2500, 500), captures, strict=True):
            with self.subTest(timestamp_ms=stamp):
                image, scan = result.observations["front"], result.observations["roof"]
                self.assertEqual(
                    (result.frame.timestamp_ms, image.timestamp_ms, scan.timestamp_ms), (stamp,) * 3
                )
                np.testing.assert_allclose(image.view.pose[:3, 3], [-5 + stamp / 500, 0, 2.4])
                self.assertIn("static/str:cabinet", scan.instance)
                self.assertEqual(walker in scan.instance, 500 <= stamp <= 1500)
                self.assertEqual(image.instance[55, 40], instance_index(scan.instance[0, 20]))
                depth = image.depth_m[55, 40]
                axial = scan.points_m[0, 20, 0] - image.view.pose[0, 3]
                if stamp == 1000:
                    self.assertEqual(scan.instance[0, 20], walker)
                    self.assertAlmostEqual(depth, axial, places=4)
                    self.assertLess(depth, 6)
                else:
                    self.assertEqual(scan.semantic[0, 20], "road")
                    self.assertAlmostEqual(axial, 2.4 / 0.25, places=4)
                    # Allow 1 mm for driver-dependent depth interpolation at a grazing angle.
                    self.assertAlmostEqual(depth, axial, delta=0.001)
