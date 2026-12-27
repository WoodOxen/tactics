"""Replay adapter tests that require neither Tactics2D nor real data."""

import unittest
from types import SimpleNamespace

from tactics.adapters import sample_agents


class Participant:
    type_ = "cyclist"
    length = 1.8
    width = 0.65

    def __init__(self, *times):
        self.states = {
            t: SimpleNamespace(frame=t, x=t / 1000, y=8.0, heading=1.0, velocity=None)
            for t in times
        }

    def is_active(self, frame):
        return frame in self.states

    def get_state(self, frame):
        return self.states[frame]


class SampleAgentsTest(unittest.TestCase):
    def test_exact_time_and_gaps(self):
        actors = {8: Participant(0, 80), "2": Participant(0)}
        first = sample_agents(actors, 0)
        self.assertEqual([a.agent_id for a in first], ["2", "8"])
        self.assertEqual(first[1].position_m, (0.0, 8.0))
        self.assertEqual(sample_agents(actors, 40), ())
        self.assertEqual([a.agent_id for a in sample_agents(actors, 80)], ["8"])
        self.assertEqual(sample_agents(actors, 0), first)

    def test_unknown_and_stationary_velocities_are_distinct(self):
        actor = Participant(0, 40, 80)
        actor.states[40].velocity = (0, 0)
        actor.states[80].velocity = (2, 1)
        self.assertIsNone(sample_agents({8: actor}, 0)[0].velocity_mps)
        self.assertEqual(sample_agents({8: actor}, 40)[0].velocity_mps, (0, 0))
        corrected = sample_agents({8: actor}, 80, velocity_y_scale=-1.25)[0]
        self.assertEqual(corrected.velocity_mps, (2, -1.25))
        self.assertEqual(corrected.position_m, (0.08, 8))
        self.assertEqual(corrected.yaw_rad, 1)
        self.assertEqual(sample_agents({8: actor}, 80)[0].velocity_mps, (2, 1))

    def test_template_is_not_a_measurement(self):
        actors = {8: Participant(40)}
        unknown = sample_agents(actors, 40)[0]
        self.assertIsNone(unknown.length_m)
        self.assertIsNone(unknown.width_m)
        self.assertIsNone(unknown.footprint_m)
        self.assertEqual(unknown.semantic, "cyclist")

        data = {"class": "bicycle", "semantic": "cyclist", "length_m": 1.6, "width_m": 0.7}
        self.assertIsNone(sample_agents(actors, 40, metadata={"8": data})[0].footprint_m)
        data["reference_point"] = "center"
        measured = sample_agents(actors, 40, metadata={"8": data})[0]
        self.assertEqual(measured.source_class, "bicycle")
        self.assertEqual(measured.semantic, "cyclist")
        self.assertEqual(measured.footprint_source, "measured")
        self.assertIn((0.8, 0.35), measured.footprint_m)
        self.assertIsNone(measured.height_m)

    def test_reject_colliding_ids_even_when_actors_never_meet(self):
        with self.assertRaises(ValueError):
            sample_agents({8: Participant(0), "8": Participant(40)}, 0)

    def test_reject_ambiguous_time_and_identity(self):
        actor = Participant(0)
        for invalid in (None, False, 0.0):
            with self.assertRaises(TypeError):
                sample_agents({8: actor}, invalid)
        with self.assertRaises(ValueError):
            sample_agents({8: actor, "8": actor}, 0)
        actor.states[0].frame = 40
        with self.assertRaises(ValueError):
            sample_agents({8: actor}, 0)
