"""Scene sampling, asset binding and replay on the native traffic clock."""

import unittest
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import support

from tactics.asset.objects.binding import fallback_dimensions
from tactics.scene import (
    SEMANTIC_CLASSES,
    Environment,
    Replay,
    Scene,
    StaticAssetPlacement,
    participant_node,
    semantic_index,
)
from tactics.sensor import Camera


def _participant(pid, *times):
    states = {t: SimpleNamespace(frame=t, velocity=None) for t in times}
    return support.recorded_participant(pid, states)


class SceneUnitTests(unittest.TestCase):
    def test_direct_placement_validation_and_copied_coordinates(self):
        xy = [1, 2]
        item = StaticAssetPlacement("tree", "oak", xy)
        xy[0] = 100
        self.assertEqual(item.position_m, (1, 2))
        for coords in ((1,), (True, 1), (float("inf"), 0), {1, 2}, {1: "x", 2: "y"}):
            with self.subTest(coords=coords), self.assertRaisesRegex(ValueError, "position_m"):
                StaticAssetPlacement("tree", "oak", coords)
        with self.assertRaisesRegex(ValueError, "unknown asset"):
            Scene({}, placements=[item])

        placements = [item]
        scene = Scene({"oak": object()}, placements=placements)
        placements.clear()
        self.assertEqual(scene.placements, (item,))
        self.assertIsNone(scene.frame)
        for name in ("assets", "map_", "episode_id", "placements"):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(scene, name, None)

    def test_participant_nodes_encode_type_and_path_separators(self):
        self.assertEqual(participant_node(8), "participants/int:8")
        self.assertEqual(participant_node("8"), "participants/str:8")
        self.assertEqual(participant_node("a/b%"), "participants/str:a%2Fb%25")

    def test_participant_subtypes_share_labels_but_keep_dimensions(self):
        for label, kinds in (
            ("vehicle", ("medium_car", "sports_coupe", "Truck", "bus", "trailer", "moped")),
            ("bicycle", ("cyclist", "bicycle")),
            ("pedestrian", ("adult_male", "children_six_year_old")),
            ("unknown", ("custom",)),
        ):
            for kind in kinds:
                with self.subTest(kind=kind):
                    self.assertEqual(SEMANTIC_CLASSES[semantic_index(kind)], label)
        for label in ("vehicle", "wheel", "glass", "lamp"):
            self.assertEqual(SEMANTIC_CLASSES[semantic_index(label)], label)
        for kind in ("truck", "bus", "trailer"):
            actor = SimpleNamespace(type_=kind, length=4, width=2)
            with self.subTest(kind=kind):
                self.assertEqual(fallback_dimensions(actor), (4, 2, 3.0))
                actor.height = 2.2
                self.assertEqual(fallback_dimensions(actor), (4, 2, 2.2))

    def test_native_states_and_asset_bindings_across_gaps_and_seeks(self):
        actor = _participant(8, 0, 80)
        actor.get_state(80).velocity = (0, 0)
        actors = {8: actor, "8": _participant("8", 0)}
        assets = Mock()
        assets.resolve.side_effect = ["car", None, "bus"]
        scene = Scene(assets, episode_id="trip", seed=19)
        first = scene.update(actors, 0)
        self.assertEqual(first.asset_keys, {8: "car", "8": None})
        with self.assertRaises(TypeError):
            first.asset_keys[8] = "changed"
        with self.assertRaises(FrozenInstanceError):
            first.timestamp_ms = 80
        self.assertEqual([p.id_ for p, _ in first.participant_states], [8, "8"])
        self.assertIs(first.participant_states[0][0], actor)
        self.assertIs(first.participant_states[0][1], actor.get_state(0))
        self.assertIsNone(first.participant_states[0][1].velocity)
        gap = scene.update(actors, 40)
        self.assertEqual((gap.participant_states, gap.asset_keys), ((), {}))
        self.assertEqual(scene.update(actors, 80).asset_keys, {8: "car"})
        self.assertEqual(scene.timestamp_ms, 80)
        self.assertEqual(scene.participant_states[0][1].velocity, (0, 0))
        self.assertEqual(scene.update(actors, 0), first)
        self.assertEqual(
            assets.resolve.call_args_list,
            [call("trip", actor, 19), call("trip", actors["8"], 19)],
        )
        other = Scene(assets, episode_id="next", seed=19)
        self.assertEqual(other.update(actors, 80).asset_keys, {8: "bus"})

    def test_reject_invalid_sample_before_binding(self):
        assets = Mock()
        scene = Scene(assets)
        previous = scene.update({}, 0)
        actor = _participant(1, 0)
        for invalid in (None, False, 0.0):
            with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                scene.update({1: actor}, invalid)
        with self.assertRaises(ValueError):
            scene.update({2: actor}, 40)
        other = _participant(2, 0)
        other.get_state(0).frame = 40
        with self.assertRaises(ValueError):
            scene.update({1: actor, 2: other}, 0)
        assets.resolve.assert_not_called()
        self.assertIs(scene.frame, previous)

    def test_failed_resolution_leaves_no_partial_bindings(self):
        assets = Mock()
        assets.resolve.side_effect = ["unused", LookupError(), "car", "bike"]
        scene = Scene(assets)
        actors = {1: _participant(1, 0), 2: _participant(2, 0)}
        with self.assertRaises(LookupError):
            scene.update(actors, 0)
        self.assertIsNone(scene.frame)
        self.assertEqual(scene.update(actors, 0).asset_keys, {1: "car", 2: "bike"})


class ReplayUnitTests(unittest.TestCase):
    def setUp(self):
        self.actors = {8: _participant(8, 201, 268), "8": _participant("8", 234)}
        self.times = [201, 234, 268, 301]

    def test_native_scenario_keeps_the_absolute_grid_and_object_identity(self):
        scenario = SimpleNamespace(
            id_="trip", map_=object(), participants=self.actors, frames=self.times, validate=Mock()
        )
        assets = Mock()
        assets.resolve.return_value = "car"
        air = Environment(fog_extinction_per_m=0.005)
        with Replay.from_scenario(scenario, assets=assets, seed=7, environment=air) as run:
            scenario.validate.assert_called_once_with()
            self.assertIs(run.scenario, scenario)
            self.assertIsNone(run.scene.frame)
            self.assertEqual(run.timestamps_ms, tuple(self.times))
            last = run.sample(np.int64(268))
            self.assertIs(last.map_, scenario.map_)
            self.assertIs(last.environment, air)
            self.assertIs(last.participant_states[0][0], self.actors[8])
            self.assertEqual(last.asset_keys, {8: "car"})
            assets.resolve.assert_called_once_with("trip", self.actors[8], 7)
            for _ in range(2):
                results = list(run)
                self.assertEqual([x.frame.timestamp_ms for x in results], self.times)
                self.assertTrue(all(x.frame.scene_3d is None for x in results))
        self.assertEqual(scenario.frames, self.times)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            run.sample(201)

    def test_schedule_is_indexed_by_source_not_number_of_calls(self):
        views = Mock()
        views.render.side_effect = lambda frame, view: (frame, view)
        sensors = {name: Camera(name, views) for name in ("left", "right")}
        with Replay(
            Scene(), self.actors, self.times, sensors=sensors, every_n_frames={"left": 2}
        ) as run:
            sensors.clear()
            self.times.clear()
            self.actors.clear()
            self.assertIsNone(run.sample(201).asset_keys[8])
            views.render.assert_not_called()
            for t in (268, 201, 234, 268, 301):
                result = run.capture(t)
                self.assertIsNone(result.frame.scene_3d)
                self.assertIs(result.frame, run.scene.frame)
                self.assertEqual(
                    set(result.observations), {"left", "right"} if t in (268, 201) else {"right"}
                )
                for key, (frame, view) in result.observations.items():
                    self.assertIs(frame, result.frame)
                    self.assertEqual(view, key)
            with self.assertRaises(TypeError):
                result.observations["other"] = None
        views.close.assert_not_called()

    def test_invalid_queries_leave_last_frame_unchanged(self):
        run = Replay(Scene(), self.actors, self.times)
        frame = run.sample(201)
        for t, error in ((235, ValueError), (201.0, TypeError), (True, TypeError)):
            with self.subTest(t=t):
                with self.assertRaises(error):
                    run.capture(t)
                self.assertIs(run.scene.frame, frame)

    def test_reject_ambiguous_inputs_before_sampling(self):
        for times in ([], [1, 1], [1, 0], [1.0], [True]):
            with self.subTest(times=times), self.assertRaises((ValueError, TypeError)):
                Replay(Scene(), {}, times)
        for actors in ({1: _participant(True)}, {False: _participant(0)}, {8: self.actors["8"]}):
            with self.subTest(actors=actors), self.assertRaisesRegex(ValueError, "participant"):
                Replay(Scene(), actors, self.times)
        for sensors, strides in (
            ({"front": SimpleNamespace(sensor_id="rear")}, {}),
            ({"": Camera("left", None)}, {}),
            ({}, {"missing": 2}),
            ({"left": Camera("left", None)}, {"left": False}),
            ({"left": Camera("left", None)}, {"left": -1}),
        ):
            with self.subTest(sensors=sensors, strides=strides), self.assertRaises(ValueError):
                Replay(Scene(), {}, self.times, sensors=sensors, every_n_frames=strides)
        with self.assertRaises(TypeError):
            Replay(Scene(), {}, self.times, sensors={"front": object()})
