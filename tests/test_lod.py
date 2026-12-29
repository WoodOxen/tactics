"""Static detail selection, shared observations and immutable scene geometry."""

import unittest
from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import support
import trimesh
from trimesh.transformations import translation_matrix

from tactics.scene import Replay, Scene, StaticAssetPlacement, capture_frame, participant_node
from tactics.scene.lod import BeamGrid, Projection, available_level, select_levels


def _camera(parent=None):
    renderer = Mock()
    renderer.render.return_value = support.render_result(320, 240)
    return support.camera(
        renderer, 320, 240, 256, pose=translation_matrix([0, 0, 1]), parent_node=parent
    )


def _boxes(*distances):
    corners = trimesh.bounds.corners([[-1, -1, 0], [1, 1, 2]])
    return np.array([corners + [x, 0, 0] for x in distances])


class SelectionUnitTests(unittest.TestCase):
    def test_projected_size_near_crossing_and_empty_views(self):
        bounds = _boxes(-8, 0, 4, 7, 18, 220)
        view = _camera().view_at(None)
        projection = Projection(view.clip_from_world(), view.width, view.height)
        self.assertFalse(projection.clip.flags.writeable)
        np.testing.assert_array_equal(select_levels(bounds, [projection]), [2, 0, 0, 1, 2, 2])
        np.testing.assert_array_equal(select_levels(bounds, []), np.zeros(len(bounds)))
        # A partial box at the image edge needs the same detail as a centred one.
        self.assertEqual(select_levels(_boxes(4) + [0, 3.9, 0], [projection])[0], 0)
        self.assertEqual(available_level((0, 2), 1), 0)
        self.assertEqual(available_level((0, 1), 2), 1)

    def test_beam_spacing_range_and_unresolved_sampling(self):
        bounds = _boxes(0, 4, 7, 18, 35)
        angles = np.array([0.0, 0.04, 0.0])
        pose = translation_matrix([0, 0, 1])
        grid = BeamGrid(pose, angles, np.array([0, 0.1]), 30)
        np.testing.assert_array_equal(select_levels(bounds, [grid]), [0, 0, 1, 2, 2])
        single = BeamGrid(pose, angles, np.zeros(1), 30)
        np.testing.assert_array_equal(select_levels(bounds, [single]), [0, 0, 0, 0, 2])
        # The backward and elevated boxes lie beyond the single forward beam.
        np.testing.assert_array_equal(select_levels(_boxes(-7, 7), [single]), [2, 0])
        self.assertEqual(select_levels(_boxes(7) + [0, 0, 4], [single])[0], 2)
        seam = BeamGrid(pose, np.array([0.001, -0.001]), np.array([0.0, 0.1]), 30)
        self.assertEqual(select_levels(_boxes(7), [seam])[0], 0)

        # A box near the pole spans many azimuths even at a large distance.
        polar = BeamGrid(
            np.eye(4), np.deg2rad(np.arange(0, 360, 0.5)), np.deg2rad([88, 89, 90]), 120
        )
        self.assertEqual(select_levels(_boxes(0) + [0, 0, 49], [polar])[0], 0)

    def test_capture_honours_overrides_and_validates_ids_before_sampling(self):
        class CustomScene(Scene):
            def update(self, *args, build_3d=False, **kwargs):
                # This owner supplies its own geometry instead of loading placements.
                frame = super().update(*args, **kwargs)
                return replace(frame, scene_3d=world) if build_3d else frame

        world = trimesh.Scene()
        scene = CustomScene(
            {"prop": object()}, placements=[StaticAssetPlacement("a", "prop", (0, 0))]
        )
        front = _camera()
        with self.assertRaisesRegex(ValueError, "sensor ID"):
            capture_frame(scene, {}, 1, {"other": front})
        self.assertIsNone(scene.frame)
        shot = capture_frame(scene, {}, 1, {"front": front})
        self.assertIs(shot.frame.scene_3d, world)


def _levels(frame):
    static = support.child_metadata(frame.scene_3d, "static")
    return [part.get("lod", 0) for part in static.values()]


@support.requires_placements
class CaptureIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.templates = {i: support.car_template(level=i) for i in range(3)}
        assets = support.lod_registry("car", self.templates)
        self.scene = Scene(
            assets,
            placements=[
                StaticAssetPlacement(str(i), "car", (x, 0)) for i, x in enumerate((4, 9, 18, 25))
            ],
        )

    def test_per_instance_detail_and_uncalibrated_fallback(self):
        front = _camera()
        frame = capture_frame(self.scene, {}, 10, {"front": front}).frame
        levels = [0, 1, 2, 2]
        self.assertEqual(_levels(frame), levels)
        world = frame.scene_3d
        for i, level in enumerate(levels):
            name = world.graph[f"static/str:{i}/body"][1]
            self.assertIs(world.geometry[name], self.templates[level].geometry["paint"])

        # Uncalibrated sensors need full detail, without altering the earlier frame.
        sensors = {"front": front, "custom": Mock(sensor_id="custom")}
        full = capture_frame(self.scene, {}, 10, sensors)
        self.assertEqual(_levels(full.frame), [0] * 4)
        self.assertEqual(_levels(frame), levels)

    def test_mounted_camera_batch_and_scheduled_lidar_share_detail_on_seek(self):
        actor = support.vehicle(9, lambda t: (0 if t < 2 else -50, 0), size_m=(2, 2, 2))
        front = _camera(parent=participant_node(9))
        tele = replace(front, sensor_id="tele", fx_px=640, fy_px=640)
        front.renderer.render_many = Mock(return_value=(front.renderer.render.return_value,) * 2)
        # A fixed laser at x=4 can see the third car but not the fourth.
        rays = Mock()
        rays.trace.return_value = support.single_hit()
        laser = support.forward_lidar(
            rays, np.eye(4), sensor_id="laser", parent_node="static/str:0", max_range_m=16
        )
        with Replay(
            self.scene,
            {9: actor},
            [0, 1, 2, 3],
            sensors={"front": front, "tele": tele, "laser": laser},
            every_n_frames={"laser": 2},
        ) as run:
            far = run.capture(3)
            self.assertEqual(_levels(far.frame), [2] * 4)
            world = far.frame.scene_3d
            moving = world.graph[participant_node(9) + "/body"][1]
            self.assertIs(world.geometry[moving], self.templates[0].geometry["paint"])
            # The telephoto view needs finer detail, then the laser needs the master.
            self.assertEqual(_levels(run.capture(1).frame), [0, 0, 1, 2])
            both = run.capture(0)
            self.assertEqual(_levels(both.frame), [0, 0, 0, 2])
            np.testing.assert_array_equal(both.observations["laser"].points_m[0, 0], [5, 0, 0])
            np.testing.assert_array_equal(both.calibration["laser"]["world_pose"][:3, 3], [4, 0, 0])
            self.assertIs(rays.trace.call_args.args[0], both.frame.scene_3d)
            self.assertIs(front.renderer.render_many.call_args.args[0], both.frame)
            self.assertEqual(_levels(run.capture(3).frame), [2] * 4)
            self.assertEqual(far.observations["front"].view.pose[0, 3], -50)
            self.assertEqual(both.observations["tele"].view.pose[0, 3], 0)
            self.assertEqual(_levels(run.sample(0, build_3d=True)), [0] * 4)
