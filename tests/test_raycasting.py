"""Verify metric ray queries and per-part identity across scene updates."""

import unittest
from unittest.mock import patch

import numpy as np
import support
import trimesh
from trimesh.transformations import translation_matrix

from tactics.backend import Open3DRaycaster
from tactics.backend.raycasting import RayHits, RayPart
from tactics.scene import Scene, StaticAssetPlacement, capture_frame, participant_node

MISS = np.iinfo(np.uint32).max


def _vehicle_scene(reverse=False):
    scene = trimesh.Scene()
    scene.geometry["shared"] = trimesh.Trimesh(
        vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0]], faces=[[0, 1, 2]], process=False
    )
    scene.graph.update(frame_to="car", translation=[1, 0, 1])
    # All placements hit local triangle zero. Only the node identifies the surface.
    parts = [
        ("car", "car", "body", "vehicle", "paint", 0),
        ("car", "car", "tyre", "wheel", "rubber", 2),
        ("world", 16_000_000, "body", "vehicle", "paint", 5),
    ]
    for parent, instance, part, semantic, role, x in reversed(parts) if reverse else parts:
        info = dict(instance_id=instance, part_id=part, semantic=semantic, material_role=role)
        scene.graph.update(
            frame_from=parent,
            frame_to=f"{instance}/{part}",
            geometry="shared",
            translation=[x, 0, 0],
            metadata={"tactics": info},
        )
    return scene


class RaycastingUnitTests(unittest.TestCase):
    def test_original_import_only_requires_open3d_on_construction(self):
        with patch.dict("sys.modules", {"open3d": None}):
            from tactics.backend.raycasting import Open3DRaycaster as OriginalRaycaster

            self.assertIs(OriginalRaycaster, Open3DRaycaster)
            with self.assertRaisesRegex(ImportError, r"tactics\[raycasting\]"):
                OriginalRaycaster()

    def test_read_only_views_leave_callers_arrays_writable(self):
        grid = (1, 2)
        distance = np.ones(grid)
        normals = np.broadcast_to([0.0, 0.0, 1.0], (*grid, 3)).copy()
        indices = np.zeros(grid, dtype=np.int32)
        hits = RayHits(distance, normals, indices, (RayPart(),))
        for array in (hits.distance_m, hits.normals, hits.part_indices):
            self.assertFalse(array.flags.writeable)
        for array in (distance, normals, indices):
            self.assertTrue(array.flags.writeable)

    def test_reject_invalid_hit_grids(self):
        distance = np.ones(1)
        normals = np.array([[0.0, 0.0, 1.0]])
        parts = (RayPart(),)
        for invalid in (np.array([2]), np.array([-1.0]), np.array([np.nan])):
            with self.subTest(distance=invalid), self.assertRaisesRegex(ValueError, "distance"):
                RayHits(invalid, normals, np.array([0]), parts)
        with self.assertRaisesRegex(ValueError, "grid"):
            RayHits(distance, normals[0], np.array([0]), parts)
        for indices in (np.array([[0]]), np.array([-1]), np.array([1]), np.array([0.0])):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                RayHits(distance, normals, indices, parts)


@support.requires_raycasting
class RaycastingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.caster = Open3DRaycaster()
        self.origins = np.array([[x, 0.25, 3] for x in (1.25, 3.25, 5.25, 7.25)], np.float32)
        self.down = np.broadcast_to([0, 0, -4], self.origins.shape)
        self.grid = self.origins.reshape(2, 2, 3), self.down.reshape(2, 2, 3)

    def test_shared_mesh_labels_survive_scene_replacement(self):
        with self.assertRaises(RuntimeError):
            self.caster.cast(self.origins, self.down)

        # The same triangle belongs to three nodes. Reordering cannot change a hit.
        scene = _vehicle_scene()
        before = scene.geometry["shared"].vertices.copy()
        original = self.caster.trace(scene, *self.grid)
        np.testing.assert_array_equal(scene.geometry["shared"].vertices, before)
        reordered = self.caster.trace(_vehicle_scene(reverse=True), *self.grid)
        raw = self.caster.cast(self.origins, self.down)
        np.testing.assert_array_equal(raw["primitive_ids"], [0, 0, 0, MISS])
        ids = raw["geometry_ids"][:3]
        self.assertEqual(
            [self.caster.nodes[i] for i in ids], ["car/body", "car/tyre", "16000000/body"]
        )
        with self.assertRaises(TypeError):
            self.caster.nodes[ids[0]] = "other"
        with self.assertRaises(TypeError):
            self.caster.metadata[ids[0]] = {}
        with self.assertRaises(TypeError):
            self.caster.metadata[ids[0]]["semantic"] = "glass"

        empty = self.caster.trace(trimesh.Scene(), self.origins, self.down)
        self.assertFalse(self.caster.nodes)
        self.assertFalse(self.caster.metadata)
        self.assertFalse(self.caster.occluded(self.origins, self.down).any())
        self.assertTrue(np.isinf(empty.distance_m).all())
        self.assertEqual(empty.parts, (RayPart(),))
        expected = [
            RayPart("car", "body", "vehicle", "paint"),
            RayPart("car", "tyre", "wheel", "rubber"),
            RayPart(16_000_000, "body", "vehicle", "paint"),
            RayPart(),
        ]
        for hits in (original, reordered):
            np.testing.assert_allclose(hits.distance_m, [[2, 2], [3, np.inf]])
            np.testing.assert_allclose(hits.normals[0, 0], [0, 0, 1])
            self.assertTrue(np.isnan(hits.normals[1, 1]).all())
            self.assertEqual([hits.parts[i] for i in hits.part_indices.flat], expected)

    def test_grid_clipping_barycentric_coordinates_and_occlusion(self):
        scene = _vehicle_scene()
        # A fourth triangle has no Tactics metadata but still blocks the last ray.
        scene.graph.update(frame_to="plain", geometry="shared", translation=[7, 0, 1.5])
        origins, down = self.grid
        clipped = self.caster.trace(scene, origins, down, max_distance_m=2.5)
        self.assertEqual(clipped.parts[clipped.part_indices[1, 0]], RayPart())
        self.assertTrue(np.isinf(clipped.distance_m[1, 0]))
        hits = self.caster.cast(origins, down, max_distance_m=2.5)
        np.testing.assert_allclose(hits["t_hit"], [[2, 2], [np.inf, 1.5]])
        self.assertEqual(self.caster.metadata[hits["geometry_ids"][1, 1]], {})
        for field in ("geometry_ids", "primitive_ids"):
            self.assertEqual(hits[field].dtype, np.uint32)
            self.assertEqual(hits[field][1, 0], MISS)
        np.testing.assert_allclose(hits["primitive_uvs"][0], [[0.25, 0.25]] * 2)
        np.testing.assert_allclose(hits["primitive_normals"][0], [[0, 0, 1]] * 2)
        self.assertTrue(np.isnan(hits["primitive_normals"][1, 0]).all())
        self.assertTrue(np.isnan(hits["primitive_uvs"][1, 0]).all())
        mask = self.caster.occluded(origins, down, max_distance_m=2.5)
        self.assertEqual(mask.dtype, np.bool_)
        np.testing.assert_array_equal(mask, np.isfinite(hits["t_hit"]))
        self.assertFalse(self.caster.occluded(origins, -down).any())

    def test_failed_update_keeps_previous_frame(self):
        self.caster.update(_vehicle_scene())
        before = self.caster.cast(self.origins, self.down)
        with self.assertRaisesRegex(ValueError, "build_3d"):
            self.caster.update(None)
        broken = _vehicle_scene()
        broken.geometry["shared"].faces[0, 0] = 100
        with self.assertRaisesRegex(ValueError, "car/body"):
            self.caster.prepare(broken)
        hits = self.caster.cast(self.origins, self.down)
        self.assertEqual(self.caster.metadata[hits["geometry_ids"][1]]["semantic"], "wheel")
        for key in before:
            np.testing.assert_array_equal(hits[key], before[key], err_msg=key)
        # A repaired mesh at a different height must replace the retained result.
        broken.geometry["shared"].faces[0, 0] = 0
        broken.geometry["shared"].apply_translation([0, 0, 0.5])
        self.caster.prepare(broken)
        np.testing.assert_allclose(
            self.caster.cast(self.origins, self.down)["t_hit"], [1.5, 1.5, 2.5, np.inf]
        )

    def test_reject_invalid_rays_and_ranges(self):
        self.caster.update(_vehicle_scene())
        cases = {
            "grid mismatch": (self.origins, self.down[:2], np.inf),
            "two coordinates": (self.origins[:, :2], self.down[:, :2], np.inf),
            "zero direction": (self.origins, np.zeros_like(self.down), np.inf),
            "infinite direction": (self.origins, np.full_like(self.origins, np.inf), np.inf),
            "invalid origin": (np.full_like(self.origins, np.nan), self.down, np.inf),
            "invalid range": (self.origins, self.down, np.nan),
            "zero range": (self.origins, self.down, 0),
        }
        for case, args in cases.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.caster.cast(*args)
        with self.assertRaises(ValueError):
            self.caster.occluded(*cases["zero direction"])


def _template(level):
    template = trimesh.Scene()
    template.metadata["tactics"] = dict(
        key="box",
        revision="v1",
        dimensions_m=(2, 2, 2),
        available_lods=(0, 2),
        lod_sha256=str(level),
    )
    # Moving the front face makes a stale level observable in the range itself.
    for part, z, length in (("body", 0.5, 1 if level else 2), ("top", 1.5, 1)):
        template.add_geometry(
            trimesh.creation.box(extents=(length, 2, 1)),
            node_name=part,
            geom_name=part,
            transform=translation_matrix([0, 0, z]),
            metadata={"tactics": dict(part_id=part, semantic="vehicle", material_role=part)},
        )
    return template


def _coarse_frame(scene, actors, stamp, caster, *, x=0):
    """Use a short scan so distant placements select their coarse geometry."""
    laser = support.forward_lidar(
        caster, translation_matrix([x, 0, 0.6]), sensor_id="short", max_range_m=3
    )
    return capture_frame(scene, actors, stamp, {"short": laser}).frame


@support.requires_raycasting
@support.requires_placements
class RayUpdateIntegrationTests(unittest.TestCase):
    def setUp(self):
        from tactics2d.participant.element import Vehicle
        from tactics2d.participant.trajectory import State

        self.caster = Open3DRaycaster()
        models = {level: _template(level) for level in (0, 2)}
        self.assets = support.lod_registry("box", models)
        self.actors = {i: Vehicle(i, length=2, width=2, height=2) for i in (5, "5")}
        for stamp, y in ((0, 0), (50, 4), (100, 4), (150, 0)):
            self.actors[5].add_state(State(stamp, x=4, y=y, heading=0.3 if y else 0))
            if stamp in (0, 150):
                self.actors["5"].add_state(State(stamp, x=20, y=0, heading=0))
        self.origins = np.array(
            [
                [[0, 0.2, 0.6], [0, 4.2, 0.6], [0, 0.2, 1.6]],
                [[32, 0.2, 0.6], [18, 0.2, 0.6], [14, 0.2, 0.6]],
            ]
        )
        self.directions = np.zeros_like(self.origins)
        self.directions[..., 0] = [[2, 2, 2], [-2, -2, 2]]

    def _scene(self, x=12):
        return Scene(
            self.assets,
            placements=[
                StaticAssetPlacement("near", "box", (x, 0)),
                StaticAssetPlacement("far", "box", (28, 0)),
            ],
        )

    def _large_layout(self, start):
        return Scene(
            self.assets,
            placements=[StaticAssetPlacement(str(i), "box", (start + 4 * i, 0)) for i in range(40)],
        )

    def _trace(self, frame):
        """Compare a retained index against a fresh query of the same snapshot."""
        hits = self.caster.trace(frame.scene_3d, self.origins, self.directions)
        expected = Open3DRaycaster().trace(frame.scene_3d.copy(), self.origins, self.directions)
        np.testing.assert_array_equal(hits.distance_m, expected.distance_m)
        np.testing.assert_array_equal(hits.normals, expected.normals)
        self.assertEqual(
            [hits.parts[i] for i in hits.part_indices.flat],
            [expected.parts[i] for i in expected.part_indices.flat],
        )
        return hits

    def test_motion_removal_detail_and_retained_frames(self):
        scene = self._scene()
        first = scene.update(self.actors, 0, build_3d=True)
        before = self._trace(first)
        far = self.caster._index.partitions["static/str:far"]

        # Only the near placement changes detail. Inspect partition identity because
        # a full rebuild would return the same distances as selective reuse.
        middle = _coarse_frame(scene, self.actors, 50, Open3DRaycaster(), x=28)
        after = self._trace(middle)
        self.assertAlmostEqual(after.distance_m[0, 0], 11.5, places=5)
        self.assertEqual(after.parts[after.part_indices[0, 0]].instance_id, "static/str:near")
        self.assertIs(self.caster._index.partitions["static/str:far"], far)
        self._trace(scene.update(self.actors, 150, build_3d=True))
        reordered = scene.update(dict(reversed(self.actors.items())), 150, build_3d=True)
        self._trace(reordered)
        self.assertEqual(list(self.caster.nodes.values()), reordered.scene_3d.graph.nodes_geometry)
        self._trace(scene.update({}, 200, build_3d=True))
        self._trace(middle)
        self._trace(first)
        self.assertEqual(before.parts[before.part_indices[0, 2]].part_id, "top")
        self.assertEqual(before.parts[before.part_indices[1, 2]].instance_id, participant_node("5"))

    def test_skipped_changes_and_unrelated_scenes_with_matching_revisions(self):
        scene = self._scene()
        self._trace(scene.update(self.actors, 0, build_3d=True))
        scene.update(self.actors, 50, build_3d=True)
        unchanged = scene.update(self.actors, 100, build_3d=True)
        self.assertFalse(unchanged.geometry_changes.updated)
        self._trace(unchanged)
        # Equal episode IDs, placement names and revision counters, different world poses.
        other = self._scene(x=10)
        other.update(self.actors, 0, build_3d=True)
        different = other.update(self.actors, 100, build_3d=True)
        self.assertEqual(different.geometry_changes.revision, unchanged.geometry_changes.revision)
        self.assertAlmostEqual(self._trace(different).distance_m[0, 0], 9, places=5)
        self.assertAlmostEqual(self._trace(unchanged).distance_m[0, 0], 11, places=5)

    def test_coplanar_parts_resolve_exact_ties_by_node_order(self):
        # The body and trim share a material partition. Only the trim and top
        # overlap, so the top wins even though its partition is visited last.
        template = self.assets.load("box")
        template.metadata["tactics"]["available_lods"] = (0,)
        template.graph.update(
            frame_to="trim",
            geometry="top",
            matrix=template.graph["top"][0],
            metadata={"tactics": dict(part_id="trim", semantic="vehicle", material_role="body")},
        )
        frame = self._scene().update({}, 0, build_3d=True)
        hits = self.caster.trace(frame.scene_3d, [[10, 0.2, 1.6]], [[1, 0, 0]])
        self.assertEqual(hits.parts[hits.part_indices.item()].part_id, "top")
        self.assertAlmostEqual(hits.distance_m.item(), 1.5, places=6)

    def test_stationary_scan_reuses_only_unclipped_static_hits(self):
        scene = self._large_layout(start=12)
        ego = {5: self.actors[5]}
        args = [[0, 0.2, 0.6]], [[1, 0, 0]]
        # The car at 3 m is inside the blind zone but still occludes the static box at 11 m.
        sensor = support.forward_lidar(
            self.caster,
            translation_matrix(args[0][0]),
            sensor_id="blind",
            min_range_m=4,
            intensity_threshold=0,
        )
        first = scene.update(ego, 0, build_3d=True)
        near = self.caster.trace(first.scene_3d, *args, max_distance_m=4)
        self.assertAlmostEqual(near.distance_m.item(), 3, places=5)
        with patch("tactics.backend.open3d._candidates", side_effect=AssertionError):
            moved = scene.update(ego, 50, build_3d=True)
            clear = sensor.capture(moved)
            self.assertEqual(clear.instance.item(), "static/str:0")
            blocked = sensor.capture(scene.update(ego, 150, build_3d=True))
            self.assertTrue(blocked.geometric_hits.item())
            self.assertFalse(blocked.detected.item())
            self.assertTrue(np.isinf(blocked.ranges_m.item()))
        self.assertAlmostEqual(clear.ranges_m.item(), 11, places=5)

        # A change in the static geometry invalidates even identical rays.
        reduced = _coarse_frame(scene, {}, 200, Open3DRaycaster())
        self.assertAlmostEqual(
            self.caster.trace(reduced.scene_3d, *args).distance_m.item(), 11.5, places=5
        )
        shifted = self.caster.cast([[1, 0.2, 0.6]], args[1])
        self.assertAlmostEqual(shifted["t_hit"].item(), 10.5, places=5)
        self.caster.prepare(trimesh.Scene())
        self.assertTrue(np.isinf(self.caster.cast(*args)["t_hit"].item()))

    def test_many_placements_preserve_inside_grazing_and_missed_rays(self):
        scene = self._large_layout(start=0)
        first = scene.update({}, 0, build_3d=True)
        # One origin lies inside the box. Its exit is beyond the short range
        # while a surface of the actual geometry is still within range.
        origins = np.array([[0, 0, 1.5], [6, 0.99999, 0.8], [0, 9, 1], [60, 3, 0.8]])
        directions = np.array([[1, 0, 0], [1, 0, 0], [0, 0, 1], [0, -1, 0]])
        changed = _coarse_frame(scene, {}, 50, self.caster)
        for frame in (changed, scene.update({}, 100, build_3d=True), first):
            self.caster.prepare(frame.scene_3d)
            reference = Open3DRaycaster()
            reference.update(frame.scene_3d.copy())
            for limit in (0.6, 200):
                actual = self.caster.cast(origins, directions, limit)
                expected = reference.cast(origins, directions, limit)
                for key in expected:
                    np.testing.assert_array_equal(actual[key], expected[key], err_msg=key)
                np.testing.assert_array_equal(
                    self.caster.occluded(origins, directions, limit), np.isfinite(actual["t_hit"])
                )

        # Float32 rounding at a distant origin can exceed the box padding.
        # Exercise a grazing ray against the corner of the first placement.
        far = [[-83972.94751362, 95387.87497068, 20621.94674172]]
        grazing = [[83973.94750978, -95386.87494429, -20621.54674368]]
        reference.update(first.scene_3d)
        expected = reference.cast(far, grazing)["t_hit"]
        np.testing.assert_array_equal(self.caster.cast(far, grazing)["t_hit"], expected)
        np.testing.assert_array_equal(self.caster.occluded(far, grazing), np.isfinite(expected))
