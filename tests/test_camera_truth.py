"""Verify same-surface camera labels, temporal correspondence and file round trips."""

import unittest
from dataclasses import replace

import numpy as np
import support
import trimesh
from trimesh.transformations import rotation_matrix, translation_matrix

from tactics.backend import Open3DRaycaster
from tactics.scene import (
    Capture,
    ClosedLoop,
    Replay,
    Scene,
    capture_frame,
    instance_index,
    semantic_index,
)
from tactics.sensor import Lidar, Visibility, match_surfaces


def _frame(t, parts):
    world = trimesh.Scene()
    world.geometry["panel"] = support.panel(side_m=2)
    for node, root, semantic, pose in parts:
        info = dict(instance_id=root, semantic=semantic, part_id=node)
        world.graph.update(frame_to=node, geometry="panel", matrix=pose, metadata={"tactics": info})
    return support.frame_3d(world, t)


class ChannelContractUnitTests(unittest.TestCase):
    def test_partial_or_misaligned_channels_rejected(self):
        base = support.render_result(3, 2)
        normals = np.zeros_like(base.rgb, dtype="f4")
        with self.assertRaises(ValueError):
            replace(base, normals=normals)
        with self.assertRaises(ValueError):
            replace(
                base,
                normals=normals,
                motion_px=np.zeros((2, 3, 2), "f4"),
                semantic=np.zeros((2, 3), "u2"),
                instance=np.ones((3, 2), "u4"),
            )


@support.requires_opengl
class CameraTruthIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.camera = support.camera(support.open_renderer(self), 32, 24, 16)
        self.actor = support.vehicle(8, lambda t: (5, t / 200), size_m=(2, 2, 2), kind="car")
        self.wall = ("wall", "building", "building", translation_matrix([4, 0, 0]))
        self.near = ("car", "car", "vehicle", translation_matrix([2, 0, 0]))

    def test_occlusion_new_surface_static_background_and_camera_motion(self):
        hidden = self.camera.capture(_frame(0, [self.near, self.wall]))
        wall = _frame(50, [self.wall])
        revealed = self.camera.capture(wall, previous=hidden)
        self.assertTrue(np.isnan(revealed.motion_px).all())
        self.assertEqual(revealed.instance_catalog[revealed.instance[12, 16]], "building")
        np.testing.assert_array_equal(revealed.normals[12, 16], [-1, 0, 0])
        self.assertFalse(revealed.normals[0].any())
        self.assertFalse(revealed.semantic[0].any())
        shifted = replace(self.camera, pose=translation_matrix([0, 0.5, -0.25]))
        image = shifted.capture(_frame(100, [self.wall]), previous=revealed)
        np.testing.assert_allclose(image.motion_px[12, 16], [2, -1], atol=1e-5)
        self.assertEqual(image.motion_from_ms, 50)
        with self.assertRaises(ValueError):
            self.camera.capture(wall, previous=image)

    def test_cross_view_occlusion_and_reveal_survive_readback(self):
        # A 0.75 m baseline shifts the wall by 3 px and the foreground by 6 px.
        wall = (*self.wall[:3], self.wall[3] @ np.diag([1, 6, 2, 1]))
        frame = _frame(0, [wall, self.near])
        side = replace(self.camera, sensor_id="side", pose=translation_matrix([0, 0.75, 0]))
        front, left = self.camera.capture(frame), side.capture(frame)
        (record,) = support.round_trip(Capture(frame, {"front": front, "side": left}))
        saved = record.observations
        forward = match_surfaces(saved["front"], saved["side"])
        reverse = match_surfaces(saved["side"], saved["front"])

        # The foreground covers columns [8, 24) and [14, 30) respectively.
        expected = np.full(32, Visibility.MATCHED)
        expected[24:27] = Visibility.OCCLUDED
        expected[29:] = Visibility.OUTSIDE
        np.testing.assert_array_equal(forward.status[12], expected)
        revealed = np.full(32, Visibility.MATCHED)
        revealed[11:14] = Visibility.OCCLUDED
        revealed[:3] = Visibility.OUTSIDE
        np.testing.assert_array_equal(reverse.status[12], revealed)

    def test_rotating_part_motion_and_file_round_trip(self):
        pose = translation_matrix([4, 0, 0])
        body = ("body", "actor", "vehicle", translation_matrix([4, 2, 0]))
        wheel = ("rim", "actor", "wheel", pose)
        turn = (*wheel[:3], pose @ rotation_matrix(np.pi / 2, [1, 0, 0]))
        old = self.camera.capture(_frame(10, [body, wheel]))
        self.assertTrue(np.isnan(old.motion_px).all())
        frame = _frame(60, [turn, body])
        image = self.camera.capture(frame, previous=old)
        np.testing.assert_allclose(image.motion_px[12, 17], [1, 2], atol=1e-5)
        np.testing.assert_array_equal(image.motion_px[12, 8], [0, 0])
        np.testing.assert_array_equal(image.instance > 0, np.isfinite(image.depth_m))
        np.testing.assert_array_equal(image.instance[12, [8, 17]], instance_index("actor"))
        self.assertEqual(image.semantic[12, 8], semantic_index("vehicle"))
        self.assertEqual(image.semantic[12, 17], semantic_index("wheel"))
        (record,) = support.round_trip(Capture(frame, {"front": image}))
        saved = record.observations["front"]
        self.assertEqual(saved.motion_from_ms, 10)
        self.assertEqual(saved.instance_catalog, image.instance_catalog)
        support.assert_channels_equal(self, saved, image, bitwise=True)

    @support.requires_raycasting
    def test_mounted_camera_and_lidar_agree_on_depth_and_labels(self):
        frame = _frame(10, [self.wall])
        frame.scene_3d.graph.update(frame_to="ego", translation=[2, 0.2, -1])
        mount = dict(parent_node="ego", pose=translation_matrix([0, 0, 1]))
        camera = replace(self.camera, width=33, height=25, cx_px=16.5, cy_px=12.5, **mount)
        # Match the centre of each pixel on the optical axis row, including misses.
        angles = np.arctan((16 - np.arange(camera.width)) / camera.fx_px)
        lidar = Lidar(
            sensor_id="roof",
            backend=Open3DRaycaster(),
            azimuth_rad=angles,
            elevation_rad=[0],
            intensity_threshold=0,
            **mount,
        )
        image, scan = camera.capture(frame), lidar.capture(frame)
        np.testing.assert_array_equal(np.isfinite(image.depth_m[12]), scan.detected[0])
        np.testing.assert_allclose(image.depth_m[12], scan.ranges_m[0] * np.cos(angles), atol=1e-6)
        self.assertAlmostEqual(image.depth_m[12, 12], 2.0)
        self.assertEqual(image.instance[12, 16], instance_index(scan.instance[0, 16]))
        self.assertEqual(image.semantic[12, 16], semantic_index(scan.semantic[0, 16]))

    @support.requires_scene
    def test_camera_cadence_repeated_read_and_seek(self):
        front = replace(self.camera, pose=translation_matrix([0, 0, 1]))
        side = replace(
            front, sensor_id="side", fx_px=8, fy_px=8, pose=translation_matrix([0, 0.25, 1])
        )
        rig = {"front": front, "side": side}
        actors = {8: self.actor}
        with Replay(
            Scene(), actors, [0, 50, 100, 150, 200, 250], sensors=rig, every_n_frames={"side": 2}
        ) as run:
            start = run.capture(0)
            run.capture(50)
            current = run.capture(100)
            obs = current.observations
            self.assertEqual(obs["front"].motion_from_ms, 50)
            self.assertEqual(obs["side"].motion_from_ms, 0)
            for name, image in run.capture(100).observations.items():
                np.testing.assert_allclose(image.motion_px[12, 16], [-1, 0], atol=1e-5)
                np.testing.assert_array_equal(image.motion_px, obs[name].motion_px)
            # At 4 m the actor moves 0.5 m left and the side camera sits 0.25 m left.
            # Its focal length halves the pixel offsets from the optical axis.
            pair = start.observations["front"], obs["side"]
            moved = match_surfaces(*pair, frames=(start.frame, current.frame))
            self.assertEqual(moved.status[12, 16], Visibility.MATCHED)
            np.testing.assert_allclose(moved.target_px[12, 16], [15.75, 12.25])
            self.assertIsNone(run.capture(250).observations["front"].motion_from_ms)
            self.assertIsNone(run.capture(0).observations["side"].motion_from_ms)
            direct = capture_frame(run.scene, actors, 100, rig, previous=start)
            np.testing.assert_allclose(direct.observations["front"].motion_px[12, 16], [-2, 0])

    @support.requires_scene
    def test_control_decision_reference_resets_between_episodes(self):
        with ClosedLoop(support.replay_env(self.actor), sensors={"front": self.camera}) as loop:
            loop.reset()
            loop.step(lambda _: 0)
            for _ in range(2):
                self.assertEqual(loop.capture().observations["front"].motion_from_ms, 0)
            loop.reset()
            self.assertIsNone(loop.capture().observations["front"].motion_from_ms)
