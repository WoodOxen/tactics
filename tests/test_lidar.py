"""Verify LiDAR measurement and point-cloud export on a known firing grid."""

import unittest
from dataclasses import fields, replace
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import support
import trimesh
from trimesh.transformations import translation_matrix

from tactics.backend import Open3DRaycaster, RayHits, RayPart
from tactics.scene import (
    Environment,
    Scene,
    capture_frame,
    participant_node,
    semantic_index,
)
from tactics.sensor import Lidar

CAR = "participants/int:9"


def _lidar(backend):
    return Lidar(
        sensor_id="front",
        backend=backend,
        pose=np.eye(4),
        azimuth_rad=(0.0, np.pi / 2, np.pi),
        elevation_rad=(0.0,),
        semantic_reflectance={"unknown": 0.4, "vehicle": 0.8, "wheel": 0.3},
        material_reflectance={"rubber": 0.2},
    )


class LidarUnitTests(unittest.TestCase):
    def setUp(self):
        # The part table deliberately differs from firing order. The last beam misses.
        def _trace(scene, origins, directions, limit):
            return RayHits(
                np.array([[5.0, 6.0, np.inf]]),
                np.array([[[-1.0, 0, 0], [0, -1.0, 0], [np.nan] * 3]]),
                np.array([[1, 0, 2]]),
                (
                    RayPart(CAR, "tyre", "wheel", "rubber"),
                    RayPart(CAR, "body", "van"),
                    RayPart(),
                ),
            )

        self.frame = support.frame_3d(trimesh.Scene(), 40)
        self.lidar = _lidar(SimpleNamespace(trace=_trace))

    def test_invalid_calibration_or_missing_geometry(self):
        with self.assertRaisesRegex(ValueError, "build_3d"):
            self.lidar.capture(replace(self.frame, scene_3d=None))
        for invalid in (
            dict(semantic_reflectance={"road": 0.1}),
            dict(semantic_reflectance={"unknown": np.nan}),
            dict(elevation_rad=[np.inf]),
            dict(seed=-1),
            dict(pose=np.eye(3)),
            dict(min_range_m=10, max_range_m=5),
            dict(azimuth_rad=()),
            dict(range_noise_std_m=np.nan),
            dict(material_reflectance={"rubber": -1}),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(self.lidar, **invalid)

    def test_part_labels_and_material_override_follow_hit_indices(self):
        scan = self.lidar.capture(self.frame)
        self.assertEqual((scan.sensor_id, scan.timestamp_ms), ("front", 40))
        np.testing.assert_array_equal(scan.instance, [[CAR, CAR, ""]])
        np.testing.assert_array_equal(scan.part_id, [["body", "tyre", ""]])
        np.testing.assert_array_equal(scan.semantic, [["vehicle", "wheel", ""]])
        np.testing.assert_allclose(scan.intensities, [[0.8, 0.2, 0]], atol=1e-6)
        np.testing.assert_allclose(scan.ranges_m, [[5, 6, np.inf]], atol=1e-6)
        np.testing.assert_allclose(scan.points_m[0, :2], [[5, 0, 0], [0, 6, 0]], atol=1e-6)
        self.assertTrue(np.isnan(scan.points_m[0, 2]).all())
        for field in fields(scan):
            data = getattr(scan, field.name)
            if isinstance(data, np.ndarray):
                self.assertFalse(data.flags.writeable, field.name)
        with patch.dict("sys.modules", {"open3d": None}):
            with self.assertRaisesRegex(ImportError, "raycasting"):
                scan.to_point_cloud()

    def test_reflectance_respects_subtypes_and_custom_namespaces(self):
        # Subtypes can override the family response. Custom lanes and areas
        # stay distinct, while a known driving lane uses the road response.
        kinds = ("truck", "custom", "lane:custom", "area:custom", "lane:driving")
        parts = (RayPart(semantic="truck", material_role="rubber"),) + tuple(
            RayPart(semantic=kind) for kind in kinds
        )

        def _trace(world, origins, directions, limit):
            indices = np.arange(len(parts))[None, :]
            return RayHits(np.ones(indices.shape), -directions, indices, parts)

        sensor = replace(
            self.lidar,
            backend=SimpleNamespace(trace=_trace),
            azimuth_rad=np.arange(len(parts)) * 0.1,
            semantic_reflectance={
                **self.lidar.semantic_reflectance,
                "truck": 0.7,
                "lane:custom": 0.6,
                "area:custom": 0.3,
                "road": 0.8,
            },
        )
        scan = sensor.capture(self.frame)
        np.testing.assert_allclose(scan.intensities, [[0.2, 0.7, 0.4, 0.6, 0.3, 0.8]])
        self.assertEqual(
            scan.semantic.tolist(),
            [["vehicle", "vehicle", "custom", "lane:custom", "area:custom", "road"]],
        )

    def test_range_and_fog_filter_returns_before_point_export(self):
        near = replace(self.lidar, max_range_m=5.5).capture(self.frame)
        far = replace(self.lidar, min_range_m=5.5).capture(self.frame)
        np.testing.assert_array_equal(near.detected, [[True, False, False]])
        np.testing.assert_array_equal(far.detected, [[False, True, False]])
        np.testing.assert_array_equal(far.geometric_hits, [[True, True, False]])

        fog = replace(self.frame, environment=Environment(fog_extinction_per_m=0.4))
        scan = self.lidar.capture(fog)
        np.testing.assert_array_equal(scan.geometric_hits, [[True, True, False]])
        np.testing.assert_allclose(scan.intensities[0, 0], 0.8 * np.exp(-2 * 0.4 * 5), atol=1e-6)
        self.assertFalse(scan.detected.any())
        self.assertTrue(np.isinf(scan.ranges_m).all())
        self.assertTrue(np.isnan(scan.points_m).all())

    def test_noise_replays_by_timestamp_independently_of_capture_order(self):
        sensor = replace(self.lidar, seed=17, range_noise_std_m=0.1, intensity_noise_std=0.01)
        first = sensor.capture(self.frame)
        later = sensor.capture(replace(self.frame, timestamp_ms=80))
        replay = sensor.capture(self.frame)
        self.assertFalse(np.array_equal(first.ranges_m, later.ranges_m))
        np.testing.assert_array_equal(first.ranges_m, replay.ranges_m)
        np.testing.assert_array_equal(first.intensities, replay.intensities)


@support.requires_raycasting
class LidarIntegrationTests(unittest.TestCase):
    def test_point_cloud_keeps_only_detected_rays_and_their_grid_indices(self):
        frame = support.frame_3d(trimesh.Scene(), 40)
        for role, center in (("paint", (5.5, 0, 0)), ("rubber", (0, 6.5, 0))):
            frame.scene_3d.add_geometry(
                trimesh.creation.box().apply_translation(center),
                metadata={"tactics": dict(semantic="vehicle", material_role=role)},
            )
        sensor = replace(
            _lidar(Open3DRaycaster()),
            elevation_rad=(0.0, 0.05),
            intensity_threshold=0.5,
        )
        scan = sensor.capture(frame)
        np.testing.assert_array_equal(scan.geometric_hits, [[True, True, False]] * 2)
        np.testing.assert_array_equal(scan.detected, [[True, False, False]] * 2)
        cloud = scan.to_point_cloud()
        np.testing.assert_array_equal(cloud.point.ray_indices.numpy(), [[0, 0], [1, 0]])
        np.testing.assert_allclose(cloud.point.positions.numpy(), scan.points_m[scan.detected])
        expected = scan.intensities[scan.detected][:, None]
        np.testing.assert_allclose(cloud.point.intensities.numpy(), expected)
        empty = sensor.capture(replace(frame, scene_3d=trimesh.Scene()))
        self.assertEqual(empty.to_point_cloud().point.positions.shape[0], 0)

    @support.requires_scene
    @support.requires_opengl
    def test_vehicle_height_and_reflectance_keep_subtypes_across_sensors(self):
        # Identical footprints and shared labels must not alias the cached meshes.
        car = support.vehicle(1, lambda _: (8, 4), size_m=(4, 2, None), kind="car")
        trailer = support.vehicle(2, lambda _: (8, 0), size_m=(4, 2, None), kind="trailer")
        pose = translation_matrix([0, 0, 2.4])
        lidar = support.forward_lidar(Open3DRaycaster(), pose, sensor_id="top")
        front = support.camera(support.open_renderer(self), 17, 9, 12, pose=pose)
        shot = capture_frame(Scene(), {1: car, 2: trailer}, 40, {"front": front, "top": lidar})
        for pid, height in ((1, 1.5), (2, 3.0)):
            self.assertEqual(shot.frame.scene_3d.geometry[participant_node(pid)].extents[2], height)
        image, scan = shot.observations.values()
        self.assertEqual(trailer.type_, "trailer")
        self.assertEqual(scan.instance[0, 0], participant_node(2))
        self.assertEqual(scan.semantic[0, 0], "vehicle")
        self.assertEqual(image.semantic[4, 8], semantic_index("vehicle"))
        self.assertAlmostEqual(scan.intensities[0, 0], 0.55)
        tailored = replace(
            lidar, semantic_reflectance={"trailer": 0.8, "vehicle": 0.5, "unknown": 0.4}
        )
        self.assertAlmostEqual(tailored.capture(shot.frame).intensities[0, 0], 0.8)
