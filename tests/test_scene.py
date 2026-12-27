"""Exercise the scene boundary with a small recording renderer."""

import unittest
from math import pi

from tactics import AgentState2D, Map2D, WorldState2D
from tactics.environment import Environment
from tactics.scene import SceneBuilder
from tactics.sensor import Camera


class Catalog:
    def resolve(self, episode_id, agent_id, semantic, seed):
        return f"{episode_id}/{agent_id}/{semantic}/{seed}"


class RecordingRenderer:
    def render(self, scene, view):
        return scene, view


class SceneTests(unittest.TestCase):
    def setUp(self):
        agent = AgentState2D(
            "a",
            "car",
            (2, 3),
            pi / 2,
            footprint_m=((-2, -1), (2, -1), (2, 1), (-2, 1)),
            footprint_source="measured",
            reference_point="center",
        )
        self.world = WorldState2D("trip", 0, 0, Map2D("r"), (agent,), seed=19)

    def test_single_transform(self):
        builder = SceneBuilder(Catalog())
        (instance,) = builder.update(self.world).instances
        self.assertIs(instance.agent, self.world.agent("a"))
        self.assertEqual(instance.asset_key, "trip/a/car/19")
        self.assertAlmostEqual(instance.polygon_m[0][0], 3.0)
        self.assertAlmostEqual(instance.polygon_m[0][1], 1.0)
        self.assertEqual(instance.agent.footprint_m[0], (-2, -1))

    def test_views_share_scene(self):
        sun = Environment(0.0, 0.6)
        scene = SceneBuilder().update(self.world, sun)
        for view in ("front", "rear"):
            captured, name = Camera(view, RecordingRenderer()).capture(scene)
            self.assertIs(captured, scene)
            self.assertIs(captured.environment, sun)
            self.assertIs(captured.world, self.world)
            self.assertEqual(name, view)
        self.assertIsNone(scene.instances[0].asset_key)

    def test_sun_direction(self):
        for angles in [(1, None), (None, 1), (0, pi), (float("nan"), 1)]:
            with self.assertRaises(ValueError):
                Environment(*angles)
