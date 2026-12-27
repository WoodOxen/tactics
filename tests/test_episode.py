"""Replay must preserve episode identity, clocks and the active set."""

import unittest
from dataclasses import replace

from tactics import AgentState2D, Map2D, Replay, WorldState2D


class ReplayTests(unittest.TestCase):
    def setUp(self):
        ego = AgentState2D("ego", "car", (0, 0), 0)
        other = AgentState2D("other", "truck", (5, 0), 0)
        self.first = WorldState2D("a", 0, 0, Map2D("road"), (ego, other), ego_id="ego")
        self.last = replace(self.first, frame_index=1, simulation_time_s=0.04, agents=(ego,))

    def test_seek_in_both_directions(self):
        frames = [self.first, self.last]
        replay = Replay(iter(frames))
        frames.clear()
        self.assertEqual(len(replay), 2)
        self.assertEqual(list(replay), [self.first, self.last])
        self.assertIs(replay.sample(1).map, replay.sample(0).map)
        with self.assertRaises(KeyError):
            replay.sample(1).agent("other")
        self.assertEqual(replay.sample(0).agent("other").semantic, "truck")

    def test_index_bounds(self):
        replay = Replay([self.first])
        for i in (-1, 1):
            with self.assertRaises(IndexError):
                replay.sample(i)
        for i in (0.0, False):
            with self.assertRaises(TypeError):
                replay.sample(i)

    def test_reject_inconsistent_clip(self):
        with self.assertRaises(ValueError):
            Replay([])
        with self.assertRaises(ValueError):
            Replay([replace(self.first, simulation_time_s=1)])
        for changes in (
            {"frame_index": 2},
            {"simulation_time_s": 0.0},
            {"episode_id": "other"},
            {"map": Map2D("another")},
            {"ego_id": None},
            {"seed": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Replay([self.first, replace(self.last, **changes)])
