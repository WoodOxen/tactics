"""Verify same-frame scheduling with a caller-owned render context."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import support
import trimesh
from trimesh.transformations import translation_matrix

from tactics.backend import Open3DRaycaster, OpenGLRenderer
from tactics.scene import ClosedLoop, Scene, capture_frame, participant_node
from tactics.scene.runtime.capture import _capture_frame


def _rig(renderer, caster, parent):
    mount = dict(parent_node=parent, pose=translation_matrix([1.5, 0, 0.5]))
    front = support.camera(renderer, 9, 3, 6, **mount)
    laser = support.forward_lidar(caster, intensity_threshold=0, **mount)
    return {
        "roof": laser,
        "front": front,
        "other": replace(laser, sensor_id="other", range_noise_std_m=0.1),
        "wide": replace(front, sensor_id="wide", fx_px=4),
    }


class ParallelCaptureUnitTests(unittest.TestCase):
    def setUp(self):
        # Exercise the native sensor methods without requiring either optional driver.
        self.renderer = object.__new__(OpenGLRenderer)
        self.caster = object.__new__(Open3DRaycaster)
        self.image = support.render_result(9, 3)
        self.hits = support.single_hit()
        self.renderer.render = Mock(return_value=self.image)
        self.renderer.render_many = Mock(return_value=(self.image, self.image))
        self.caster.prepare = Mock()
        self.caster.trace = Mock(return_value=self.hits)
        self.sensors = _rig(self.renderer, self.caster, "ego")
        world = trimesh.Scene()
        world.graph.update(frame_to="ego", translation=[3, 2, 1])
        self.scene = Scene()
        self.frame = support.frame_3d(world, 50)
        self.scene.update = Mock(return_value=self.frame)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)

    def _capture(self, sensors=None):
        rig = self.sensors if sensors is None else sensors
        return _capture_frame(self.scene, {}, 50, rig, executor=self.pool)

    def test_batch_and_serial_scans_overlap_on_one_committed_frame(self):
        owner = get_ident()
        overlap = Barrier(2, timeout=5)
        workers = []

        def _trace(world, origins, directions, distance):
            self.assertIs(world, self.frame.scene_3d)
            self.assertNotEqual(get_ident(), owner)
            np.testing.assert_array_equal(origins[0, 0], [4.5, 2, 1.5])
            if not workers:
                overlap.wait()
            workers.append(get_ident())
            return self.hits

        def _draw(frame, views):
            self.assertIs(frame, self.frame)
            self.assertEqual(get_ident(), owner)
            overlap.wait()
            return self.image, self.image

        self.caster.trace.side_effect = _trace
        self.renderer.render_many.side_effect = _draw
        self.caster.prepare.side_effect = lambda world: self.assertEqual(owner, get_ident())
        shot = self._capture()
        self.scene.update.assert_called_once()
        self.caster.prepare.assert_called_once_with(self.frame.scene_3d)
        self.assertEqual(len(workers), 2)
        self.assertEqual(workers[0], workers[1])
        self.assertEqual(list(shot.observations), list(self.sensors))

    def test_camera_failure_waits_for_scan_and_worker_failure_is_reported(self):
        drawing = Event()

        def _trace(*args):
            self.assertTrue(drawing.wait(5))
            return self.hits

        def _fail(*args):
            drawing.set()
            raise ValueError("drawing failed")

        self.caster.trace.side_effect = _trace
        self.renderer.render_many.side_effect = _fail
        with self.assertRaisesRegex(ValueError, "drawing failed"):
            self._capture()
        self.assertEqual(self.caster.trace.call_count, 2)
        self.renderer.render_many.side_effect = None
        self.caster.trace.side_effect = RuntimeError("trace failed")
        with self.assertRaisesRegex(RuntimeError, "trace failed"):
            self._capture()
        self.caster.trace.side_effect = None
        self.assertEqual(list(self._capture().observations), list(self.sensors))

    def test_custom_sensor_backend_and_single_modality_stay_on_caller(self):
        class CustomCaster(Open3DRaycaster):
            pass

        custom = object.__new__(CustomCaster)
        custom.trace = self.caster.trace
        front, roof = self.sensors["front"], self.sensors["roof"]
        other = SimpleNamespace(capture=lambda frame: get_ident())
        for case, sensors in (
            ("custom backend", {"front": front, "roof": replace(roof, backend=custom)}),
            ("custom sensor", {"front": front, "roof": roof, "other": other}),
            ("cameras", {"front": front, "wide": self.sensors["wide"]}),
            ("lidars", {"roof": roof, "other": self.sensors["other"]}),
        ):
            with self.subTest(case=case), patch.object(self.pool, "submit") as submit:
                self.assertEqual(list(self._capture(sensors).observations), list(sensors))
                submit.assert_not_called()
        self.caster.prepare.assert_not_called()


@support.requires_scene
@support.requires_backends
class ParallelBackendIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.sensors = _rig(support.open_renderer(self), Open3DRaycaster(), participant_node(1))
        self.actors = {
            1: support.vehicle(1, lambda t: (t / 50, 0), size_m=(2, 2, 1)),
            2: support.vehicle(2, lambda _: (8, 0), size_m=(2, 2, 1)),
        }

    def test_future_background_motion_cannot_change_current_action(self):
        ego, other = self.actors.values()
        initial = other.get_state(0)

        def _policy(inputs):
            depth = inputs.observations["front"].depth_m[1, 4]
            distance = inputs.observations["roof"].ranges_m[0, 0]
            return float((depth + distance) / 2)

        decisions = []
        with ClosedLoop(support.replay_env(ego, other), sensors=self.sensors) as loop:
            for future_x, expected in ((6, 2.5), (12, 8.5)):
                # The background recording exposes a future state before the traffic clock reaches it.
                other.current_state = SimpleNamespace(frame=50, heading=0, location=(future_x, 0))
                other.get_state = {0: initial, 50: other.current_state}.__getitem__
                loop.reset()
                decisions.append(loop.step(_policy))
                successor = loop.capture().observations["roof"].ranges_m[0, 0]
                np.testing.assert_allclose(successor, expected, atol=1e-5)
        first, second = decisions
        self.assertAlmostEqual(first.action, 5.5, places=5)
        self.assertEqual(first.action, second.action)
        for name in ("front", "roof"):
            support.assert_channels_equal(
                self, first.capture.observations[name], second.capture.observations[name]
            )

    def test_moving_mount_matches_serial_measurements_and_retains_previous_results(self):
        actors, sensors = self.actors, self.sensors
        scene = Scene()
        with ThreadPoolExecutor(max_workers=1) as pool:
            shots = [_capture_frame(scene, actors, t, sensors, executor=pool) for t in (0, 50, 0)]
        for shot in shots:
            stamp = shot.frame.timestamp_ms
            expected = capture_frame(Scene(), actors, stamp, sensors)
            for name in sensors:
                with self.subTest(timestamp_ms=stamp, sensor=name):
                    support.assert_channels_equal(
                        self, shot.observations[name], expected.observations[name]
                    )
            self.assertAlmostEqual(
                shot.observations["roof"].ranges_m[0, 0], 5.5 - stamp / 50, places=5
            )
