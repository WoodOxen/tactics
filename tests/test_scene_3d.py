"""Scene assembly, geometry changes and captures across seeks."""

import unittest
from dataclasses import replace
from importlib.util import find_spec
from math import pi
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import support
import trimesh
from trimesh.transformations import translation_matrix

from tactics.backend import Open3DRaycaster
from tactics.scene import (
    Environment,
    GeometryChanges,
    Scene,
    StaticAssetPlacement,
    capture_frame,
    participant_node,
)
from tactics.sensor import SensorMount


def _participant(pid, *positions):
    states = {
        i * 40: SimpleNamespace(frame=i * 40, location=xy, heading=0)
        for i, xy in enumerate(positions)
        if xy is not None
    }
    return support.recorded_participant(
        pid, states, length=4, width=2, height=None, geometry=None, type_="car"
    )


def _registry():
    registry = Mock()
    registry.resolve.return_value = "car"
    registry.load.return_value = support.car_template()
    return registry


@support.requires_scene
class AssemblyIntegrationTests(unittest.TestCase):
    def test_motion_reads_only_the_predecessor_and_recovers_after_edits(self):
        registry = _registry()
        car = _participant(2, *((i / 10, 0) for i in range(6)))
        car.get_state = Mock(wraps=car.get_state)
        scene = Scene(registry)
        actors = {2: car}
        node = participant_node(2) + "/hub"
        for i, stamp in enumerate(car.trajectory.frames):
            car.get_state.reset_mock()
            frame = scene.update(actors, stamp, build_3d=True)
            self.assertLessEqual(car.get_state.call_count, 2)
            self.assertAlmostEqual(frame.scene_3d.graph[node][0][0, 0], np.cos(i / 3))

        # Reseek, correct the just-read sample, then replace the trajectory and
        # change the scale. All paths must agree with a cold assembly.
        for stamp in (40, 80, 120, 160, 40):
            if stamp == 80:
                car.get_state(40).heading = 0.3
            if stamp == 120:
                car.get_state(0).location = (-1, 0)
                car.trajectory.frames = list(car.trajectory.frames)
            if stamp == 160:
                car.height = 1.8
            actual = scene.update(actors, stamp, build_3d=True)
            expected = Scene(registry).update(actors, stamp, build_3d=True)
            np.testing.assert_array_equal(
                actual.scene_3d.graph[node][0], expected.scene_3d.graph[node][0]
            )

    def test_geometry_revisions_follow_changes_not_timestamps(self):
        from shapely import box

        lane = SimpleNamespace(geometry=box(-1, -1, 1, 1).exterior, subtype="road")
        scene = Scene(map_=SimpleNamespace(lanes={8: lane}, areas={}, roadlines={}))
        car = _participant(2, (0, 0), (0, 0))
        source = {2: car}
        root = participant_node(2)
        first = scene.update(source, 0, build_3d=True)
        self.assertEqual(first.geometry_changes, GeometryChanges(1, 1, (root,), (), (), ()))
        self.assertIsNone(scene.update(source, 0).geometry_changes)
        fog = Environment(fog_extinction_per_m=0.1)
        second = scene.update(source, 40, fog, build_3d=True)
        self.assertIs(first.scene_3d, second.scene_3d)
        self.assertEqual(second.geometry_changes, GeometryChanges(1, 1, (), (), (), ()))

        # A caller can correct an existing source sample without advancing time.
        car.get_state(40).location = (2, 3)
        car.get_state(40).heading = pi / 2
        moved = scene.update(source, 40, build_3d=True)
        self.assertEqual(moved.geometry_changes, GeometryChanges(2, 1, (), (root,), (), ()))
        self.assertEqual(first.scene_3d.graph[root][0][0, 3], 0)
        pose = moved.scene_3d.graph[root][0]
        np.testing.assert_allclose(pose[:3, 3], [2, 3, 0])
        np.testing.assert_allclose(pose[:3, 0], [0, 1, 0], atol=1e-12)
        self.assertIsNone(car.height)
        self.assertEqual(moved.scene_3d.geometry[root].extents[2], 1.5)
        self.assertIs(moved.scene_3d.geometry[root], first.scene_3d.geometry[root])

        car.length = 5
        resized = scene.update(source, 40, build_3d=True)
        self.assertEqual(resized.geometry_changes.updated, (root,))
        self.assertEqual(resized.scene_3d.geometry[root].extents[0], 5)
        self.assertEqual(first.scene_3d.geometry[root].extents[0], 4)
        empty = scene.update(source, 120, build_3d=True)
        self.assertEqual(empty.geometry_changes, GeometryChanges(4, 1, (), (), (root,), ()))
        self.assertNotIn(root, empty.scene_3d.graph.nodes)
        (road_node,) = support.child_metadata(empty.scene_3d, "map")
        self.assertEqual(list(empty.scene_3d.geometry), [road_node])
        self.assertIs(empty.scene_3d.geometry[road_node], first.scene_3d.geometry[road_node])

    def test_wheel_motion_changes_geometry_even_when_root_returns_to_start(self):
        registry = _registry()
        # A complete circle brings the body back to its starting pose.
        car = _participant(2, (0, 0), (1, 1), (0, 2), (-1, 1), (0, 0))
        car.get_state(40).heading = pi / 2
        car.get_state(80).heading = pi
        car.get_state(120).heading = -pi / 2
        scene = Scene(registry)
        first = scene.update({2: car}, 0, build_3d=True)
        root = participant_node(2)
        initial = first.scene_3d.graph[root + "/hub"][0].copy()
        last = scene.update({2: car}, 160, build_3d=True)
        self.assertEqual(last.geometry_changes.updated, (root,))
        self.assertFalse(np.allclose(last.scene_3d.graph[root + "/hub"][0], initial))
        np.testing.assert_array_equal(first.scene_3d.graph[root + "/hub"][0], initial)

    def test_shared_template_keeps_instance_scale_and_motion_off_sensor_roots(self):
        registry = _registry()
        model = registry.load.return_value
        before = model.graph.to_edgelist()
        actors = {8: _participant(8, (0, 0), (0.6, 0)), "8": _participant("8", (5, 0), (5, 0))}
        actors[8].length, actors[8].height = 6, 1.8
        root, still = participant_node(8), participant_node("8")
        mount = SensorMount(
            sensor_id="front",
            pose=translation_matrix([1, 0, 2]),
            parent_node=root,
        )
        scene = Scene(registry)
        self.assertIsNone(scene.update(actors, 0).scene_3d)
        registry.load.assert_not_called()
        last = scene.update(actors, 40, build_3d=True)
        first = scene.update(actors, 0, build_3d=True)
        world = last.scene_3d
        roots = {
            v["source_2d_id"]: k for k, v in support.child_metadata(world, "participants").items()
        }
        self.assertEqual(roots, {8: root, "8": still})
        for node in roots.values():
            part = support.child_metadata(world, node)[node + "/body"]
            self.assertEqual((part["instance_id"], part["part_id"]), (node, "panel"))
            self.assertIs(world.geometry[world.graph[node + "/body"][1]], model.geometry["paint"])
        for frame, x in ((first, 0), (last, 0.6)):
            graph = frame.scene_3d.graph
            np.testing.assert_allclose(mount.world_pose(frame)[:3, 3], [1 + x, 0, 2])
            np.testing.assert_allclose(graph[root + "/hub"][0][:3, 3], [1.5 + x, 0.8, 0.36])
            self.assertAlmostEqual(graph[root + "/wheel"][0][0, 0], 1.2 * np.cos(x / 0.36))
            np.testing.assert_array_equal(graph[still + "/hub"][0][:3, :3], np.eye(3))
        self.assertEqual(model.graph.to_edgelist(), before)

    def test_moving_rigid_model_never_reads_history_or_uses_vehicle_parts(self):
        # A radius is useful for other objects too. It must not imply a wheel rig.
        model = trimesh.Scene()
        model.metadata["tactics"] = dict(key="marker", revision="m1", dimensions_m=(1, 1, 1))
        model.add_geometry(
            trimesh.creation.box(),
            node_name="lamp",
            geom_name="glass",
            transform=translation_matrix([0, 0, 0.5]),
            metadata={"tactics": {"part_id": "lamp", "semantic": "signal", "radius_m": 0.25}},
        )
        registry = Mock()
        registry.resolve.return_value = "marker"
        registry.load.return_value = model
        actor = _participant(2, (0, 0), (3, 4))
        actor.type_ = "marker"
        actor.length, actor.width, actor.height = 2, 1, 3
        actor.get_state = Mock(wraps=actor.get_state)
        scene = Scene(registry)
        frame = scene.update({2: actor}, 40, build_3d=True)
        actor.get_state.assert_called_once_with(40)
        root = participant_node(2)
        graph = frame.scene_3d.graph
        np.testing.assert_array_equal(graph[root][0][:3, 3], [3, 4, 0])
        pose = graph[root + "/lamp"][0]
        np.testing.assert_array_equal(pose[:3, 3], [3, 4, 1.5])
        np.testing.assert_array_equal(pose[:3, :3], np.diag((2, 1, 3)))
        self.assertEqual(
            support.child_metadata(frame.scene_3d, root)[root + "/lamp"]["semantic"], "signal"
        )

    def test_failed_template_load_does_not_publish_or_fall_back(self):
        registry = _registry()
        registry.load.side_effect = FileNotFoundError("missing.glb")
        scene = Scene(registry)
        previous = scene.update({}, 0)
        actors = {4: _participant(4, (0, 0))}
        with self.assertRaises(FileNotFoundError):
            scene.update(actors, 0, build_3d=True)
        self.assertIs(scene.frame, previous)
        registry.resolve.return_value = "replacement"
        self.assertEqual(scene.update(actors, 0).asset_keys[4], "replacement")

    @unittest.skipUnless(find_spec("tactics2d"), "requires Tactics2D")
    def test_placement_validation_and_containment_on_later_frames(self):
        from shapely import box
        from tactics2d.participant.element import Vehicle
        from tactics2d.participant.trajectory import State

        lane = SimpleNamespace(geometry=box(-5, -1, 5, 1).exterior, subtype="road")
        road = SimpleNamespace(lanes={1: lane}, areas={}, roadlines={})
        registry = _registry()
        registry.resolve.return_value = None
        parked = StaticAssetPlacement("parked", "car", (0, 6))
        # Touching counts as an overlap. Pick the first offending source ID
        # even when another footprint has several intersections.
        touching = StaticAssetPlacement("touching", "car", (4, 6))
        between = StaticAssetPlacement("between", "car", (2, 6))
        with self.assertRaisesRegex(ValueError, "touching.*overlaps"):
            Scene(registry, placements=[parked, touching, between]).update({}, 0, build_3d=True)
        near = StaticAssetPlacement("near", "car", (0, 2.2))
        with self.assertRaisesRegex(ValueError, "road"):
            Scene(registry, map_=road, placements=[near]).update({}, 0, build_3d=True)

        # A visible overlay cannot remove the original road's placement exclusion.
        covered = SimpleNamespace(
            lanes=road.lanes,
            areas={2: SimpleNamespace(geometry=lane.geometry, subtype="walkway")},
            roadlines={},
        )
        with self.assertRaisesRegex(ValueError, "road"):
            Scene(
                registry, map_=covered, placements=[StaticAssetPlacement("near", "car", (0, 0))]
            ).update({}, 0, build_3d=True)
        scene = Scene(registry, map_=road, placements=[parked])
        car = Vehicle(7, length=6, width=3)
        car.add_state(State(0, x=0, y=0))
        car.add_state(State(40, x=0, y=6))
        first = scene.update({7: car}, 0, build_3d=True)
        self.assertIsNone(
            support.child_metadata(first.scene_3d, "static")["static/str:parked"]["source_2d_id"]
        )
        car.add_state(State(80, x=0, y=6, heading=None, vx=1, vy=0))
        for stamp in (40, 80):
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, "parked.*overlaps"):
                scene.update({7: car}, stamp, build_3d=True)
            self.assertIs(scene.frame, first)


@support.requires_placements
class SceneUpdateIntegrationTests(unittest.TestCase):
    def setUp(self):
        tyre = trimesh.creation.box(extents=(0.4, 0.2, 0.4))
        self.models = {level: support.car_template(level=level, tyre=tyre) for level in range(3)}
        self.assets = support.lod_registry("car", self.models)
        self.actors = {
            5: _participant(5, (0, 0), (11, 0), (15.5, 0)),
            "5": _participant("5", (0, 4), None, (15.5, 4)),
        }
        self.actors["5"].length, self.actors["5"].height = 6, 1.8

        renderer = Mock()
        renderer.render.return_value = support.render_result(64, 48)
        self.camera = support.camera(
            renderer,
            64,
            48,
            256,
            parent_node=participant_node(5),
            pose=translation_matrix([0, 0, 0.75]),
        )

    def _scene(self):
        return Scene(
            self.assets,
            placements=[StaticAssetPlacement(str(x), "car", (x, 0)) for x in (20, 25)],
        )

    def _capture(self, scene, stamp):
        return capture_frame(scene, self.actors, stamp, {"front": self.camera}).frame

    @support.requires_opengl
    def test_batch_matches_fresh_draws_after_motion_detail_changes_and_seek(self):
        renderer = support.open_renderer(self)
        scene = self._scene()
        frames = [self._capture(scene, t) for t in (0, 40, 80)]
        pose = translation_matrix([-4, 0, 0.75])
        fixed = replace(self.camera.view_at(frames[0]), pose=pose, fx_px=48, fy_px=48)
        views = (fixed, replace(fixed, cx_px=25))
        # A cached view with a new near plane must see past the ego car.
        renderer.render_many(frames[0], views[::-1])
        full, clipped = renderer.render_many(frames[0], (fixed, replace(fixed, near_m=8)))
        self.assertAlmostEqual(full.depth_m[24, 32], 2, places=4)
        self.assertAlmostEqual(clipped.depth_m[24, 32], 22, places=4)

        sequence = [*frames, frames[0], frames[2]]
        batches = [renderer.render_many(frame, views) for frame in sequence]
        self.assertNotEqual(batches[0][0].depth_m[24, 32], batches[1][0].depth_m[24, 32])
        for frame, images in zip(sequence, batches, strict=True):
            reference = self._capture(self._scene(), frame.timestamp_ms)
            for view, image in zip(views, images, strict=True):
                support.assert_channels_equal(self, image, renderer.render(reference, view))

    def test_motion_reentry_and_detail_changes_survive_seeks(self):
        scene = self._scene()
        first, middle, last, repeated, back = (self._capture(scene, t) for t in (0, 40, 80, 80, 0))
        self.assertEqual(back.scene_3d.graph.to_edgelist(), first.scene_3d.graph.to_edgelist())
        self.assertEqual(middle.geometry_changes.removed, (participant_node("5"),))
        self.assertEqual(last.geometry_changes.added, (participant_node("5"),))
        self.assertEqual(middle.geometry_changes.updated, (participant_node(5),))
        self.assertEqual(middle.geometry_changes.lod_changed, ("static/str:20",))
        self.assertEqual(last.geometry_changes.lod_changed, ("static/str:20", "static/str:25"))
        self.assertEqual(last.geometry_changes.static_revision, 3)
        # At full detail the parked and moving cars share a mesh, never their wheel pose.
        graph = last.scene_3d.graph
        self.assertEqual(graph["static/str:20/body"][1], graph[participant_node(5) + "/body"][1])
        parked = graph["static/str:20/hub"][0]
        np.testing.assert_allclose(parked[:3, 3], [21, 0.8, 0.3])
        np.testing.assert_array_equal(parked[:3, :3], np.eye(3))
        self.assertIs(repeated.scene_3d, last.scene_3d)
        self.assertEqual(repeated.geometry_changes.revision, last.geometry_changes.revision)
        self.assertFalse(repeated.geometry_changes.lod_changed)

    def test_failed_level_change_leaves_previous_frame_and_allows_retry(self):
        scene = self._scene()
        previous = self._capture(scene, 0)
        # The first parked car returns to full detail before the second needs level 1.
        missing = self.models.pop(1)
        with self.assertRaises(KeyError):
            self._capture(scene, 80)
        self.models[1] = missing
        self.assertIs(scene.frame, previous)
        retried = self._capture(scene, 80)
        self.assertEqual(retried.geometry_changes.revision, previous.geometry_changes.revision + 1)
        self.assertEqual(retried.geometry_changes.lod_changed, ("static/str:20", "static/str:25"))
        for frame, expected in ((previous, [2, 2]), (retried, [0, 1])):
            static = support.child_metadata(frame.scene_3d, "static")
            self.assertEqual([info.get("lod", 0) for info in static.values()], expected)

    @support.requires_raycasting
    def test_mounted_lidar_preserves_ranges_when_revisiting_a_frame(self):
        lidar = support.forward_lidar(
            Open3DRaycaster(),
            translation_matrix([2.1, 0, 0.75]),
            sensor_id="front",
            parent_node=participant_node(5),
            intensity_threshold=0,
        )
        scene = self._scene()
        first = self._capture(scene, 0)
        moved = self._capture(scene, 40)
        # Camera-selected detail changes for the first parked car only.
        # The LiDAR must still hit its rear face at x=18 m in both snapshots.
        for frame, distance in ((first, 15.9), (moved, 4.9), (first, 15.9)):
            with self.subTest(timestamp_ms=frame.timestamp_ms):
                scan = lidar.capture(frame)
                self.assertAlmostEqual(scan.ranges_m.item(), distance, places=5)
                self.assertEqual(scan.instance.item(), "static/str:20")
        self.assertIs(scene.frame, moved)
