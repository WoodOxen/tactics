"""Closed-loop control with synthetic traffic and optional native Tactics2D scenarios."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import support

from tactics.backend import RenderView
from tactics.scene import ClosedLoop
from tactics.sensor import CameraObservation


class _Traffic:
    """Minimal environment exposing a committed millisecond clock."""

    def __init__(self):
        self.stop = 3
        self.truncated = False
        self.close = Mock()

    def reset(self, *, seed=0):
        self.actions = []
        self.state = SimpleNamespace(frame=100, x=seed)
        actor = SimpleNamespace(
            id_=8,
            current_state=self.state,
            is_active=lambda _: True,
            get_state=lambda _: self.state,
        )
        self.scenario_manager = SimpleNamespace(
            agent=actor, map_=object(), participants={8: actor}, step_size=50
        )
        return seed, {"seed": seed}

    def step(self, action):
        self.actions.append(action)
        self.state = SimpleNamespace(frame=self.state.frame + 50, x=self.state.x + action)
        self.scenario_manager.agent.current_state = self.state
        end = len(self.actions) == self.stop
        return self.state.x, 1.0, end and not self.truncated, end and self.truncated, {}


class _Sensor:
    def capture(self, frame):
        return frame.participant_states[0][1].x


class _Camera:
    def capture(self, frame):
        return CameraObservation(
            rgb=np.full((1, 2, 3), 9, "u1"),
            depth_m=np.ones((1, 2)),
            sensor_id="front",
            timestamp_ms=frame.timestamp_ms,
            view=RenderView(2, 1, 1, 1, 1, 0.5, np.eye(4), 0.1, 10),
        )


class _Model:
    temporal_scope = "causal"

    def __init__(self):
        self.close = Mock()
        self.buffer = np.zeros((1, 2, 3), "u1")

    def enhance(self, image, scene):
        self.scene = scene
        image[:] = 0
        self.buffer += 1
        return self.buffer


class ClosedLoopUnitTests(unittest.TestCase):
    def setUp(self):
        self.env = _Traffic()
        self.sensor = _Sensor()
        self.loop = ClosedLoop(self.env, sensors={"x": self.sensor})
        self.addCleanup(self.loop.close)

    def test_control_uses_current_measurement_and_commits_once(self):
        loop = self.loop
        with self.assertRaisesRegex(RuntimeError, "reset"):
            loop.capture()
        self.assertEqual(loop.reset(seed=2), (2, {"seed": 2}))
        self.assertEqual(loop.period_ms, 50)
        first = loop.capture()
        self.assertEqual(first.observations, loop.capture().observations)
        self.assertFalse(self.env.actions)

        def _policy(inputs):
            self.assertFalse(hasattr(inputs, "frame"))
            self.assertEqual(inputs.timestamp_ms, self.env.state.frame)
            with self.assertRaises(TypeError):
                inputs.observations["x"] = -1
            return inputs.observations["x"]

        results = [loop.step(_policy) for _ in range(3)]
        self.assertEqual(self.env.actions, [2, 4, 8])
        self.assertEqual([r.capture.frame.timestamp_ms for r in results], [100, 150, 200])
        self.assertEqual([r.timestamp_ms for r in results], [150, 200, 250])
        self.assertEqual(results[-1].env_observation, 16)
        self.assertTrue(results[-1].terminated)
        self.assertFalse(results[-1].truncated)
        self.assertEqual(loop.capture().observations["x"], 16)
        with self.assertRaisesRegex(RuntimeError, "ended"):
            loop.step(_policy)
        self.assertEqual(len(self.env.actions), 3)
        loop.reset(seed=1)
        self.assertIsNot(loop.scene.map_, first.frame.map_)
        self.assertEqual(loop.capture().observations["x"], 1)
        self.assertEqual(first.observations["x"], 2)

    def test_slow_sensor_keeps_deadlines_and_truncation_stops_run(self):
        clock = [0]
        self.env.truncated = True
        self.env.stop = 4
        self.loop.reset()

        def _slow(frame):
            if frame.timestamp_ms == 100:
                clock[0] += 130_000_000
            return frame.timestamp_ms

        def _sleep(seconds):
            clock[0] += round(seconds * 1e9)

        with (
            patch("tactics.scene.runtime.loop.perf_counter_ns", lambda: clock[0]),
            patch("tactics.scene.runtime.loop.sleep", _sleep),
            patch.object(self.sensor, "capture", _slow),
        ):
            results = list(self.loop.run(lambda c: c.observations["x"], steps=12))
        self.assertEqual(self.env.actions, [100, 150, 200, 250])
        self.assertTrue(results[-1].truncated)
        self.assertEqual([r.timing.elapsed_ms for r in results], [130, 80, 30, 0])
        self.assertEqual([r.timing.overrun_ms for r in results], [80, 30, 0, 0])
        self.assertEqual(clock[0], 150_000_000)

    def test_reset_or_external_step_invalidates_a_suspended_run(self):
        for reset in (True, False):
            with self.subTest(reset=reset):
                self.loop.reset()
                stream = self.loop.run(lambda _: 1, steps=3)
                next(stream)
                if reset:
                    self.loop.reset()
                else:
                    self.loop.step(lambda _: 2)
                with self.assertRaisesRegex(RuntimeError, "outside"):
                    next(stream)
                self.assertEqual(self.env.actions, [] if reset else [1, 2])

    def test_rejects_mismatched_clocks_and_partial_commits(self):
        with ClosedLoop(self.env, sensors={}, period_ms=40) as other:
            with self.assertRaisesRegex(ValueError, "step_size"):
                other.reset()
        self.loop.reset()
        self.env.step(1)
        with self.assertRaisesRegex(RuntimeError, "traffic time"):
            self.loop.step(lambda _: 2)
        self.assertEqual(self.env.actions, [1])
        self.loop.reset()
        with patch.object(self.env, "step", return_value=(None, 0, False, False, {})):
            with self.assertRaisesRegex(RuntimeError, "traffic time"):
                self.loop.step(lambda _: 3)
        with self.assertRaisesRegex(RuntimeError, "reset"):
            self.loop.step(lambda _: 3)

    def test_participant_sequence_is_reread_and_duplicate_ids_rejected(self):
        self.loop.reset()
        manager = self.env.scenario_manager
        manager.participants = [manager.agent]
        self.assertEqual(self.loop.capture().observations["x"], 0)
        manager.participants.append(SimpleNamespace(id_=8))
        policy = Mock()
        with self.assertRaisesRegex(ValueError, "Duplicate participant ID"):
            self.loop.step(policy)
        policy.assert_not_called()
        self.assertFalse(self.env.actions)

    def test_policy_cannot_change_interval_before_commit(self):
        self.loop.reset()

        def _change_interval(_):
            self.env.scenario_manager.step_size = 100
            return 1

        with self.assertRaisesRegex(RuntimeError, "step_size"):
            self.loop.step(_change_interval)
        self.assertFalse(self.env.actions)

    def test_failure_does_not_repeat_policy_or_action(self):
        self.loop.reset()
        with patch.object(self.sensor, "capture", side_effect=ValueError("sensor")):
            policy = Mock()
            with self.assertRaisesRegex(ValueError, "sensor"):
                self.loop.step(policy)
            policy.assert_not_called()
        self.loop.reset()
        with self.assertRaisesRegex(ValueError, "policy"):
            self.loop.step(Mock(side_effect=ValueError("policy")))
        self.assertEqual(self.env.actions, [])
        self.loop.reset()
        commit = self.env.step

        def _fail(action):
            commit(action)
            raise RuntimeError("after commit")

        with patch.object(self.env, "step", _fail):
            with self.assertRaisesRegex(RuntimeError, "after commit"):
                self.loop.step(lambda _: 7)
        with self.assertRaisesRegex(RuntimeError, "reset"):
            self.loop.step(lambda _: 7)
        self.assertEqual(self.env.actions, [7])

    def test_reentrancy_thread_ownership_and_borrowed_resources(self):
        self.loop.reset()
        self.sensor.close = Mock()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaisesRegex(RuntimeError, "owning thread"):
                pool.submit(self.loop.capture).result()
        with self.assertRaisesRegex(RuntimeError, "already processing"):
            self.loop.step(lambda _: self.loop.reset())
        self.assertFalse(self.env.actions)
        self.loop.close()
        self.loop.close()
        self.sensor.close.assert_not_called()
        self.env.close.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self.loop.reset()

    def test_enhancement_keeps_raw_recordings_and_resets_history(self):
        models = [_Model(), _Model()]
        with ClosedLoop(
            self.env,
            sensors={"front": _Camera()},
            enhancers={"front": Mock(side_effect=models)},
        ) as loop:
            loop.reset()

            def _policy(c):
                return int(c.enhanced_rgb["front"][0, 0, 0])

            first = loop.step(_policy)
            loop.capture()
            (saved,) = support.round_trip(first.capture)
            self.assertEqual((saved.timestamp_ms, loop.timestamp_ms), (100, 150))
            np.testing.assert_array_equal(saved.observations["front"].rgb, 9)
            second = loop.step(_policy)
            self.assertEqual((first.action, second.action), (1, 2))
            self.assertFalse(models[0].scene.participant_states)
            self.assertIsNone(models[0].scene.map_)
            self.assertFalse(first.enhanced_rgb["front"].flags.writeable)
            np.testing.assert_array_equal(first.enhanced_rgb["front"], 1)
            np.testing.assert_array_equal(first.capture.observations["front"].depth_m, 1)
            loop.reset()
            models[0].close.assert_called_once()
            self.assertEqual(loop.step(_policy).action, 1)
        models[1].close.assert_called_once()

    def test_wrong_sensor_or_previous_image_cannot_drive_an_action(self):
        camera = _Camera()
        with ClosedLoop(self.env, sensors={"front": camera}) as loop:
            for wrong_name in (False, True):
                with self.subTest(wrong_name=wrong_name):
                    loop.reset()
                    old = loop.step(lambda _: 1).capture.observations["front"]
                    if wrong_name:
                        old = replace(old, sensor_id="other", timestamp_ms=loop.timestamp_ms)
                    policy = Mock()
                    with patch.object(camera, "capture", return_value=old):
                        with self.assertRaisesRegex(ValueError, "front.*150 ms"):
                            loop.step(policy)
                    policy.assert_not_called()
                    self.assertEqual(self.env.actions, [1])

    def test_offline_or_invalid_enhancement_prevents_action(self):
        for offline in (True, False):
            with self.subTest(offline=offline):
                model = _Model()
                model.enhance = Mock(return_value=np.zeros((1, 2, 3)))
                if offline:
                    model.temporal_scope = "offline"
                with ClosedLoop(
                    self.env, sensors={"front": _Camera()}, enhancers={"front": lambda: model}
                ) as loop:
                    with self.assertRaisesRegex(ValueError, "causal" if offline else "uint8"):
                        loop.reset()
                        loop.step(lambda _: 1)
                    self.assertFalse(self.env.actions)
                    if offline:
                        model.enhance.assert_not_called()
                    model.close.assert_called_once()


class _Positions:
    def capture(self, frame):
        return {actor.id_: state.x for actor, state in frame.participant_states}


class ScenarioEnvIntegrationTests(unittest.TestCase):
    def _environment(self):
        try:
            from tactics2d.envs import ScenarioEnv
        except ImportError as exc:
            raise unittest.SkipTest("Requires Gymnasium and Tactics2D with ScenarioEnv") from exc

        from tactics2d.participant.element import Vehicle
        from tactics2d.participant.trajectory import State
        from tactics2d.scenario import ScenarioBuilder

        ego = Vehicle(0, length=4, width=2)
        other = Vehicle("0", length=4, width=2)
        # At 30 Hz, each third interval spans 34 ms instead of 33 ms.
        for i in range(6):
            t = 1000 + i * 1000 // 30
            ego.add_state(State(t, x=t / 1000, speed=1))
            if i != 1:
                other.add_state(State(t, x=t / 1000 + 5, speed=1))
        scenario = ScenarioBuilder({0: ego, "0": other}).build(
            start_time_ms=1000, duration_s=0.2, fps=30, ego_id=0, max_gap_ms=0
        )
        env = ScenarioEnv(scenario)
        self.addCleanup(env.close)
        return env

    def test_control_follows_native_grid_and_preserves_recording(self):
        env = self._environment()
        source = env.scenario_manager.scenario
        times = source.frames
        policy = Mock(return_value=np.array([0, 1], np.float32))
        with ClosedLoop(env, sensors={"x": _Positions()}) as loop:
            loop.reset()
            self.assertEqual(loop.scene.episode_id, source.id_)
            with patch("tactics.scene.runtime.loop.sleep"):
                results = list(loop.run(policy, steps=len(times)))
            self.assertEqual(len(results), len(times) - 1)
            origin = results[0].timing.scheduled_ns
            for i, (step, call) in enumerate(zip(results, policy.call_args_list, strict=True)):
                t, successor = times[i : i + 2]
                inputs = call.args[0]
                self.assertEqual(inputs.timestamp_ms, t)
                self.assertEqual((step.timestamp_ms, step.info["frame"]), (successor, successor))
                self.assertEqual(step.timing.period_ms, successor - t)
                self.assertEqual(step.timing.scheduled_ns, origin + (t - times[0]) * 10**6)
                self.assertEqual(step.terminated, successor == times[-1])
                positions = inputs.observations["x"]
                self.assertEqual(list(positions), [0] if i == 1 else [0, "0"])
                if i:
                    self.assertEqual(positions[0], results[i - 1].env_observation["ego"][0])
                if i != 1:
                    self.assertEqual(positions["0"], t / 1000 + 5)
                self.assertEqual(source.ego.get_state(t).x, t / 1000)
            terminal = loop.capture()
            self.assertEqual(loop.period_ms, times[-1] - times[-2])
            self.assertEqual(terminal.frame.timestamp_ms, times[-1])
            self.assertEqual(source.ego.get_state(times[-1]).x, times[-1] / 1000)
            self.assertGreater(terminal.observations["x"][0], times[-1] / 1000)
            loop.reset()
            self.assertEqual(loop.timestamp_ms, times[0])
            self.assertEqual(loop.capture().observations["x"], {0: 1, "0": 6})

    def test_fixed_period_rejects_longer_interval_before_action(self):
        env = self._environment()
        policy = Mock(return_value=np.zeros(2, np.float32))
        with ClosedLoop(env, sensors={}, period_ms=33, episode_id="default") as loop:
            loop.reset()
            # An explicit "default" overrides the ID in the source recording.
            self.assertEqual(loop.scene.episode_id, "default")
            for _ in range(2):
                self.assertEqual(loop.step(policy).timing.period_ms, 33)
            # The next interval is 34 ms. Reject it before calling the policy.
            with self.assertRaisesRegex(ValueError, "period_ms"):
                loop.step(policy)
            self.assertEqual(policy.call_count, 2)
            self.assertEqual(env.scenario_manager.frame, 1066)
