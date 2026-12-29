"""Calibrated surface transfer on synthetic grids, without a graphics backend."""

import unittest
from dataclasses import replace

import numpy as np
import support
import trimesh
from trimesh.transformations import euler_matrix, translation_matrix

from tactics.backend import RenderView
from tactics.scene import participant_node, semantic_index
from tactics.sensor import CameraObservation, Visibility, match_surfaces

_ID = 0x80000000
_WALL = semantic_index("building")
_VIEW = RenderView(11, 9, 10, 10, 5.5, 4.5, np.eye(4), 0.1, 100)


def _image(name, depth=10.0, *, view=_VIEW, instance=_ID, semantic=_WALL, normal=(0, 0, 0)):
    grid = view.height, view.width
    return CameraObservation(
        np.zeros((*grid, 3), "u1"),
        np.full(grid, depth, "f4"),
        name,
        10,
        view,
        normals=np.full((*grid, 3), normal, "f4"),
        motion_px=np.full((*grid, 2), np.nan, "f4"),
        instance=np.full(grid, instance, "u4"),
        semantic=np.full(grid, semantic, "u2"),
    )


class CorrespondenceUnitTests(unittest.TestCase):
    def test_translation_rotation_and_different_calibrations(self):
        # Intersect an independently rotated optical axis with world plane X=10.
        pose = translation_matrix((1.5, 0.5, 0.25)) @ euler_matrix(0, -0.06, 0.12)
        depth = 8.5 / pose[0, 0]
        point = pose[:3, 3] + pose[:3, 0] * depth
        source = _image("new", depth, view=replace(_VIEW, pose=pose))
        view = RenderView(15, 13, 12, 9, 8, 6, np.eye(4), 0.1, 100)
        result = match_surfaces(source, _image("wide", view=view))
        self.assertEqual(result.status[4, 5], Visibility.MATCHED)
        np.testing.assert_allclose(result.target_px[4, 5], [8 - 1.2 * point[1], 6 - 0.9 * point[2]])
        for data in result.status, result.target_px, result.depth_error_m:
            self.assertFalse(data.flags.writeable)

    def test_inverse_depth_on_a_slanted_plane_and_mixed_taps(self):
        # X - Y = 10. Interpolating depth directly would miss by over 2 cm.
        depth = 1 / (0.1 + 0.01 * (np.arange(11) - 5))
        target = _image("old", depth, normal=np.array([-1, 1, 0]) / np.sqrt(2))
        pose = translation_matrix((1.5, 0.5, 0))
        source = _image("new", 9, view=replace(target.view, pose=pose))
        result = match_surfaces(source, target, tolerance_m=1e-5, relative_tolerance=0)
        self.assertEqual(result.status[4, 5], Visibility.MATCHED)
        self.assertAlmostEqual(result.depth_error_m[4, 5], 0, places=5)
        # Two rows below the centre, scale both offsets at the target depth of 10.5 m.
        np.testing.assert_allclose(result.target_px[6, 5], [5.5 - 5 / 10.5, 4.5 + 18 / 10.5])
        for key, value in (("instance", _ID + 1), ("semantic", 7), ("depth_m", np.inf)):
            data = getattr(target, key).copy()
            data[4, 4] = value
            mixed = match_surfaces(source, replace(target, **{key: data}))
            self.assertEqual(mixed.status[4, 5], Visibility.BOUNDARY)
            self.assertTrue(np.isnan(mixed.depth_error_m[4, 5]))

    def test_one_instance_cannot_bridge_a_gap_between_parallel_surfaces(self):
        # A half-way inverse-depth blend would invent a surface at exactly 8 m.
        # Farther source depths must not turn a gap in another object into an occluder.
        for depth, owner in ((8, _ID), (25, _ID + 1)):
            with self.subTest(depth=depth):
                source = _image("source", depth)
                target = _image(
                    "target",
                    [6] * 6 + [12] * 5,
                    view=replace(source.view, cx_px=6),
                    instance=owner,
                    normal=(-1, 0, 0),
                )
                result = match_surfaces(source, target)
                self.assertEqual(result.status[4, 5], Visibility.BOUNDARY)
                self.assertTrue(np.isnan(result.depth_error_m[4, 5]))

    def test_exact_centres_do_not_consult_adjacent_samples(self):
        # One row spans the cases. Adjacent uint32 IDs would alias through float32.
        depth, owner, semantic, expected = zip(
            (6, _ID + 1, _WALL, Visibility.OCCLUDED),
            (6, _ID, _WALL, Visibility.DEPTH_MISMATCH),
            (12, _ID + 1, _WALL, Visibility.DEPTH_MISMATCH),
            (np.inf, _ID, _WALL, Visibility.MISSING),
            (0.01, _ID, _WALL, Visibility.MISSING),
            (10.02, _ID, _WALL, Visibility.MATCHED),
            (10.04, _ID, _WALL, Visibility.DEPTH_MISMATCH),
            (10, _ID + 1, _WALL, Visibility.INSTANCE_MISMATCH),
            (10, _ID, _WALL + 1, Visibility.SEMANTIC_MISMATCH),
            (10, 0, _WALL, Visibility.MISSING),
            (6, _ID, 0, Visibility.MISSING),
        )
        source = _image("front")
        target = _image("other", depth, instance=owner, semantic=semantic)
        result = match_surfaces(source, target)
        np.testing.assert_array_equal(result.status[4], expected)
        np.testing.assert_allclose(result.depth_error_m[4, :3], [4, 4, -2])
        reverse = match_surfaces(target, source)
        np.testing.assert_array_equal(reverse.status[4, [3, 9, 10]], Visibility.BACKGROUND)
        np.testing.assert_array_equal(np.flatnonzero(reverse.status[4] == Visibility.OCCLUDED), [2])

    def test_frustum_and_missing_depth_are_not_reveals(self):
        source = _image("front")
        for view in (
            replace(source.view, pose=euler_matrix(0, 0, np.pi)),
            replace(source.view, near_m=11),
            replace(source.view, far_m=9),
        ):
            result = match_surfaces(source, _image("other", view=view))
            self.assertTrue((result.status == Visibility.CLIPPED).all())
            self.assertTrue(np.isnan(result.target_px).all())
        view = replace(source.view, cx_px=3.25)
        result = match_surfaces(source, _image("side", view=view))
        self.assertTrue((result.status[:, :2] == Visibility.OUTSIDE).all())
        self.assertTrue((result.status[:, 2] == Visibility.BOUNDARY).all())

    def test_reciprocal_needs_all_reverse_taps_and_half_pixel_round_trip(self):
        a = _image("a")
        b = _image("b", view=replace(a.view, cx_px=5.75))
        ab, ba = match_surfaces(a, b), match_surfaces(b, a)
        keep = ab.reciprocal(ba)
        self.assertTrue(keep[:, 1:-1].all())
        self.assertFalse(keep[:, [0, -1]].any())
        self.assertFalse(keep.flags.writeable)
        status = ba.status.copy()
        status[1, 2] = Visibility.MISSING
        positions = ba.target_px.copy()
        positions[2, 1:3, 0] += 0.6
        filtered = ab.reciprocal(replace(ba, status=status, target_px=positions))
        self.assertFalse(filtered[1, 1])
        self.assertFalse(filtered[2, 1])
        np.testing.assert_array_equal(filtered[3:], keep[3:])
        with self.assertRaisesRegex(ValueError, "reverse"):
            ab.reciprocal(match_surfaces(replace(b, view=a.view), a))

    def test_time_requires_motion_for_participants_but_not_static_assets(self):
        root = participant_node(8)
        labels = [_ID, 2, 3, 3, 4, 5]
        catalog = {_ID: "map/surface/test", 2: "static/car", 3: root, 4: participant_node(9)}
        source = _image(
            "front",
            instance=labels + [0] * 5,
            semantic=[_WALL] * 3 + [semantic_index("wheel")] + [_WALL] * 7,
        )
        source = replace(source, instance_catalog=catalog)
        target = replace(source, timestamp_ms=20)
        result = match_surfaces(source, target)
        self.assertTrue((result.status[:, :2] == Visibility.MATCHED).all())
        self.assertTrue((result.status[:, 2:6] == Visibility.MOTION_UNAVAILABLE).all())

        world = trimesh.Scene()
        world.graph.update(frame_to=root, matrix=np.eye(4))
        frames = tuple(support.frame_3d(world, t) for t in (10, 20))
        moved = match_surfaces(source, target, frames=frames)
        self.assertTrue((moved.status[:, :3] == Visibility.MATCHED).all())
        self.assertTrue((moved.status[:, 3:6] == Visibility.MOTION_UNAVAILABLE).all())
        with self.assertRaisesRegex(ValueError, "timestamps"):
            match_surfaces(source, target, frames=frames[::-1])
        other = trimesh.Scene(metadata={"tactics": {"episode_id": "unrelated"}})
        with self.assertRaisesRegex(ValueError, "episode"):
            match_surfaces(source, target, frames=(frames[0], replace(frames[1], scene_3d=other)))

    def test_incomplete_channels_conflicting_ids_and_invalid_tolerances(self):
        a = _image("front")
        b = CameraObservation(a.rgb, a.depth_m, "plain", a.timestamp_ms, a.view)
        for pair in ((a, b), (b, a)):
            with self.assertRaisesRegex(ValueError, "semantic and instance"):
                match_surfaces(*pair)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            match_surfaces(
                replace(a, instance_catalog={_ID: "a"}), replace(a, instance_catalog={_ID: "b"})
            )
        for invalid in (dict(tolerance_m=-1), dict(relative_tolerance=np.nan)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                match_surfaces(a, a, **invalid)
