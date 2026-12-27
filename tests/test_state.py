"""Contract tests for the standalone 2D value types."""

import unittest
from dataclasses import FrozenInstanceError, replace
from math import inf, nan

from tactics.state import AgentState2D, Map2D, MapFeature2D, SignalState2D, WorldState2D


class StateTests(unittest.TestCase):
    def setUp(self):
        self.car = AgentState2D("a", "car", (1, 2), 0.1, length_m=4.2, width_m=1.8)
        self.frame = WorldState2D("trip", 0, 0, Map2D("rev"), (self.car,), ego_id="a")

    def test_map_geometry_is_frozen_and_shared(self):
        points = [[0, 0], [8, 0], [0, 8], [0, 0]]
        hole = [[1, 1], [1, 2], [2, 1]]
        area = MapFeature2D("f:0", "road", points, holes_m=[hole])
        road = Map2D("rev2", [area])
        state = replace(self.frame, map=road)
        points.clear()
        hole[0][0] = 8
        self.assertEqual(area.points_m, ((0, 0), (8, 0), (0, 8)))
        self.assertEqual(area.holes_m[0][0], (1, 1))
        self.assertIs(state.map, road)
        with self.assertRaises(FrozenInstanceError):
            state.frame_index = 1

    def test_shapes_and_identity(self):
        line = MapFeature2D("line", "edge", ((0, 0), (1, 0)), "polyline")
        with self.assertRaises(ValueError):
            replace(line, kind="polygon")
        with self.assertRaises(ValueError):
            replace(line, holes_m=(((0, 0), (1, 0), (0, 1)),))
        with self.assertRaises(ValueError):
            Map2D("rev", (line, line))

    def test_unknown_values_do_not_acquire_defaults(self):
        self.assertIsNone(self.car.velocity_mps)
        self.assertIsNone(self.car.height_m)
        self.assertIsNone(self.car.footprint_m)
        self.assertIsNone(self.frame.signals)
        self.assertEqual(replace(self.frame, signals=[]).signals, ())
        self.assertEqual(replace(self.car, velocity_mps=(0, 0)).velocity_mps, (0, 0))

    def test_local_polygon_and_circle_are_alternatives(self):
        polygon = [[-2, -1], [2, -1], [2, 1], [-2, 1]]
        box = replace(self.car, footprint_m=polygon, footprint_source="measured")
        polygon[0][0] = 0
        self.assertEqual(box.footprint_m[0], (-2, -1))
        with self.assertRaises(ValueError):
            replace(box, radius_m=1)
        disk = AgentState2D("b", "pedestrian", (0, 1), 0, radius_m=0.3)
        self.assertEqual(disk.radius_m, 0.3)

    def test_only_present_agents_are_addressable(self):
        agents = [self.car]
        frame = replace(self.frame, agents=agents, source_time_us=340_000_000)
        agents.clear()
        self.assertEqual(frame.simulation_time_s, 0)
        self.assertEqual(frame.source_time_us, 340_000_000)
        self.assertIs(frame.agent("a"), self.car)
        with self.assertRaises(KeyError):
            frame.agent("missing")
        with self.assertRaises(ValueError):
            replace(frame, agents=())
        with self.assertRaises(ValueError):
            replace(frame, agents=(self.car, self.car))
        signal = SignalState2D("s1", "red")
        with self.assertRaises(ValueError):
            replace(frame, signals=(signal, signal))

    def test_invalid_times_and_measurements(self):
        for changes in (
            {"frame_index": -1},
            {"simulation_time_s": -1},
            {"simulation_time_s": nan},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.frame, **changes)
        for changes in (
            {"agent_id": ""},
            {"yaw_rad": nan},
            {"position_m": (inf, 0)},
            {"velocity_mps": (0, nan)},
            {"height_m": -1},
            {"radius_m": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.car, **changes)
