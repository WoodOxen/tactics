"""Verify both measurement paths without a graphics context or an Open3D installation."""

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import support
import trimesh

from tactics.backend import RayHits, RayPart
from tactics.scene import Scene, capture_frame
from tactics.sensor import PinholeCamera, SensorMount


def _image(view):
    return support.render_result(view.width, view.height, rgb=view.width, depth_m=view.fx_px)


class _Renderer:
    __hash__ = None

    def __init__(self):
        self.batches = []
        self.singles = []

    def render(self, scene, view):
        self.singles.append((scene, view))
        return _image(view)

    def render_many(self, scene, views):
        self.batches.append((scene, views))
        return tuple(_image(view) for view in views)


def _camera(name, renderer):
    return support.camera(renderer, 5, 3, 4, sensor_id=name)


class SensorUnitTests(unittest.TestCase):
    def setUp(self):
        self.frame = support.frame_3d(trimesh.Scene(), 80)
        self.camera = _camera("front", _Renderer())

    def test_fixed_camera_preserves_input_and_calibration(self):
        pose = trimesh.transformations.rotation_matrix(np.deg2rad(8), [0, 1, 0]).astype(np.float32)
        expected = pose.copy()
        camera = replace(self.camera, pose=pose)
        pose[0, 3] = 50
        image = camera.capture(self.frame)
        np.testing.assert_array_equal(image.view.pose, expected)
        self.assertEqual((image.sensor_id, image.timestamp_ms), ("front", 80))
        self.assertEqual((image.view.cx_px, image.view.cy_px), (2.5, 1.5))
        self.assertEqual(image.rgb.shape, (3, 5, 3))
        self.assertEqual(image.depth_m.shape, (3, 5))
        for array in (camera.pose, image.view.pose, image.rgb, image.depth_m):
            self.assertFalse(array.flags.writeable)

    def test_mount_is_shared_across_sensor_types_and_recomputed_on_seek(self):
        scene = self.frame.scene_3d
        scene.graph.update(frame_to="ego", translation=[2, 0, 0])
        turn = trimesh.transformations.rotation_matrix(np.pi / 2, [0, 0, 1])
        turn[:3, 3] = [1, 2, 0]
        later = replace(self.frame, timestamp_ms=120, scene_3d=trimesh.Scene())
        later.scene_3d.graph.update(frame_to="ego", matrix=turn)

        def _trace(world, origins, directions, limit):
            np.testing.assert_array_equal(origins[0, 0], image.view.pose[:3, 3])
            np.testing.assert_array_equal(directions[0, 0], image.view.pose[:3, 0])
            return RayHits(np.array([[4.0]]), -directions, np.array([[0]]), (RayPart("wall"),))

        pose = trimesh.transformations.translation_matrix([1, 0, 2])
        lidar = support.forward_lidar(SimpleNamespace(trace=_trace), pose, parent_node="ego")
        camera = replace(self.camera, pose=pose, parent_node="ego")
        pose[0, 3] = 50
        for frame, origin, forward in (
            (self.frame, [3, 0, 2], [1, 0, 0]),
            (later, [1, 3, 2], [0, 1, 0]),
            (self.frame, [3, 0, 2], [1, 0, 0]),
        ):
            image = camera.capture(frame)
            scan = lidar.capture(frame)
            self.assertEqual(image.timestamp_ms, scan.timestamp_ms)
            np.testing.assert_allclose(image.view.pose[:3, 3], origin)
            np.testing.assert_allclose(image.view.pose[:3, 0], forward, atol=1e-8)
            np.testing.assert_allclose(scan.points_m[0, 0], origin + 4 * np.array(forward))
        with self.assertRaisesRegex(ValueError, "ego"):
            lidar.capture(replace(self.frame, scene_3d=trimesh.Scene()))
        with self.assertRaisesRegex(ValueError, "build_3d"):
            camera.capture(replace(self.frame, scene_3d=None))

    def test_reject_invalid_sensor_transforms(self):
        for row, col, value in (
            (0, 0, -1),  # reflection
            (1, 3, np.nan),
            (2, 3, np.inf),
            (3, 0, 2e-8),  # perspective
            (0, 1, 1e-3),  # shear
            (2, 2, 1.01),  # scale
        ):
            pose = np.eye(4)
            pose[row, col] = value
            with self.subTest(row=row, col=col, value=value):
                with self.assertRaisesRegex(ValueError, "rigid"):
                    SensorMount(sensor_id="left", pose=pose)

    def test_reject_bad_calibration_or_renderer_grid(self):
        for invalid in (
            dict(width=0),
            dict(height=True),
            dict(fx_px=-1),
            dict(fy_px=np.inf),
            dict(cx_px=np.nan),
            dict(near_m=0),
            dict(far_m=0.1),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(self.camera, **invalid)
        bad = support.render_result(1, 1)
        with patch.object(self.camera.renderer, "render", return_value=bad):
            with self.assertRaisesRegex(ValueError, "size"):
                self.camera.capture(self.frame)


class CameraBatchUnitTests(unittest.TestCase):
    def test_interleaved_renderers_preserve_order_calibration_and_custom_capture(self):
        class CustomCamera(PinholeCamera):
            def capture(self, scene):
                return scene

        one, two = _Renderer(), _Renderer()
        left = _camera("left", one)
        rear = replace(left, sensor_id="rear", width=11, cx_px=5.1, fx_px=21, far_m=15)
        custom = CustomCamera(
            sensor_id="custom", renderer=one, pose=np.eye(4), width=2, height=3, fx_px=2, fy_px=2
        )
        wide = _camera("wide", two)
        cameras = (left, wide, custom, rear, replace(wide, sensor_id="zoom", fx_px=12))
        sensors = {sensor.sensor_id: sensor for sensor in cameras}
        shot = capture_frame(Scene(), {}, 10, sensors, build_3d=False)
        self.assertEqual(list(shot.observations), list(sensors))
        self.assertIs(shot.observations["custom"], shot.frame)
        for renderer, names in ((one, ("left", "rear")), (two, ("wide", "zoom"))):
            self.assertFalse(renderer.singles)
            ((frame, views),) = renderer.batches
            self.assertIs(frame, shot.frame)
            for name, view in zip(names, views, strict=True):
                image = shot.observations[name]
                expected = sensors[name].view_at(frame)
                for actual in (view, image.view):
                    np.testing.assert_array_equal(
                        actual.clip_from_world(), expected.clip_from_world()
                    )
                self.assertEqual((image.sensor_id, image.timestamp_ms), (name, 10))
                np.testing.assert_array_equal(image.rgb, expected.width)
                np.testing.assert_array_equal(image.depth_m, expected.fx_px)

    def test_single_view_fallback_respects_custom_renderers_and_dynamic_proxies(self):
        class Filter(_Renderer):
            def render(self, scene, view):
                return super().render(scene, replace(view, fx_px=99))

        custom = Filter()
        proxy = Mock()
        proxy.render.side_effect = custom.render
        for renderer in (custom, proxy):
            with self.subTest(renderer=type(renderer)):
                custom.singles.clear()
                sensors = {name: _camera(name, renderer) for name in ("left", "right")}
                shot = capture_frame(Scene(), {}, 10, sensors, build_3d=False)
                self.assertEqual(len(custom.singles), 2)
                self.assertFalse(custom.batches)
                for image in shot.observations.values():
                    np.testing.assert_array_equal(image.depth_m, 99)

    def test_batch_errors_do_not_retry_or_return_partial_observations(self):
        renderer = _Renderer()
        sensors = {name: _camera(name, renderer) for name in ("left", "right")}
        wrong = _image(replace(sensors["left"].view_at(None), width=3))
        for result, error, reason in (
            ((), ValueError, "render_many"),
            ((wrong, wrong), ValueError, "calibration"),
            (RuntimeError("readback"), RuntimeError, "readback"),
        ):
            with (
                self.subTest(reason=reason),
                patch.object(renderer, "render_many", side_effect=[result]) as render,
            ):
                with self.assertRaisesRegex(error, reason):
                    capture_frame(Scene(), {}, 10, sensors, build_3d=False)
                render.assert_called_once()
                self.assertFalse(renderer.singles)
