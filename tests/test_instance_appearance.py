"""Appearance changes stay local to an instance and its source frame."""

import unittest
from dataclasses import replace

import numpy as np
import support
import trimesh
from PIL import Image

from tactics.backend import Open3DRaycaster
from tactics.scene import Capture, Environment, Scene, participant_node
from tactics.sensor import Lidar

_LEFT, _RIGHT = participant_node(8), participant_node("8")


def _frame():
    # Both instances share one painted panel and one mesh for two distinct lamp roles.
    world = trimesh.Scene()
    lamp = trimesh.creation.box((0.1, 0.6, 0.6))
    paint = lamp.copy()
    lamp.visual.face_colors = [64, 64, 64, 255]
    paint.metadata["tactics"] = {"instance_tint": True}
    paint.visual = trimesh.visual.TextureVisuals(
        uv=np.zeros((len(paint.vertices), 2)),
        material=trimesh.visual.material.PBRMaterial(
            baseColorTexture=Image.new("RGB", (1, 1), (128, 128, 128))
        ),
    )
    world.geometry.update({"body": paint, "lamp": lamp})
    for key, y in ((_LEFT, 1), (_RIGHT, -1)):
        for role, z in (("paint", 0), ("rear", 1), ("front", -1)):
            data = dict(
                instance_id=key,
                part_id=role,
                material_role=role,
                semantic="lamp" if z else "vehicle",
            )
            world.graph.update(
                frame_to=f"{key}/{role}",
                geometry="lamp" if z else "body",
                translation=[4, y, z],
                metadata={"tactics": data},
            )
    return support.frame_3d(world)


class AppearanceUnitTests(unittest.TestCase):
    def test_frame_owns_frozen_colors_and_keeps_geometry(self):
        frame = _frame()
        tint = np.array([0.25, 1, 0])
        lamps = {"rear": [1, 0, 0]}
        painted = frame.with_appearance(_LEFT, tint=tint, emission=lamps)
        lamps["rear"][0] = 0
        tint[:] = 1
        self.assertIs(painted.scene_3d, frame.scene_3d)
        self.assertFalse(frame.appearance)
        parts = painted.appearance[_LEFT]
        self.assertEqual(parts[f"{_LEFT}/rear"][1], (1, 0, 0))
        self.assertEqual(parts[f"{_LEFT}/paint"][0], (0.25, 1, 0))
        self.assertNotIn(f"{_LEFT}/front", parts)
        with self.assertRaises(TypeError):
            painted.appearance[_LEFT] = {}
        with self.assertRaises(TypeError):
            parts[f"{_LEFT}/rear"] = ()
        both = painted.with_appearance(_RIGHT, tint=(1, 0, 0))
        self.assertEqual(both.with_appearance(_RIGHT).appearance, painted.appearance)

    def test_reject_invalid_bindings_and_channels(self):
        frame = _frame()
        with self.assertRaisesRegex(ValueError, "3D"):
            Scene().update({}, 0).with_appearance(_LEFT)
        with self.assertRaisesRegex(ValueError, "instance"):
            frame.with_appearance("missing", tint=(1, 0, 0))
        with self.assertRaisesRegex(ValueError, "material role"):
            frame.with_appearance(_LEFT, emission={"rear": (1, 0, 0), "missing": (0, 0, 0)})
        for bad in ([1, 0], [1, 2, 0], [True, 1, 0]):
            with self.subTest(tint=bad), self.assertRaisesRegex(ValueError, "tint"):
                frame.with_appearance(_LEFT, tint=bad)
        for bad in ([1, -1, 0], [1, np.nan, 0], {1, 2, 3}):
            with self.subTest(emission=bad), self.assertRaisesRegex(ValueError, "emission"):
                frame.with_appearance(_LEFT, emission={"rear": bad})
        frame.scene_3d.geometry["body"].metadata["tactics"].clear()
        with self.assertRaisesRegex(ValueError, "instance_tint"):
            frame.with_appearance(_LEFT, tint=(1, 0, 0))

    def test_recorded_appearance_changes_only_asset_identity(self):
        frame = _frame()
        colored = frame.with_appearance(_LEFT, tint=(1, 0, 0))
        versions = (frame, colored, colored.with_appearance(_LEFT))
        saved = support.round_trip(Capture(version, {}) for version in versions)
        before, painted, restored = (item.provenance for item in saved)
        self.assertNotEqual(before["assets_sha256"], painted["assets_sha256"])
        self.assertEqual(before["world_sha256"], painted["world_sha256"])
        self.assertEqual(before, restored)


@support.requires_raycasting
class LidarAppearanceIntegrationTests(unittest.TestCase):
    def test_lidar_ignores_visual_overrides(self):
        lidar = Lidar(
            sensor_id="scan",
            pose=np.eye(4),
            backend=Open3DRaycaster(),
            azimuth_rad=[-0.25, 0.25],
            elevation_rad=[0, 0.24],
            intensity_threshold=0,
        )
        frame = _frame()
        before = lidar.capture(frame)
        after = lidar.capture(
            frame.with_appearance(_LEFT, tint=(0, 0, 0), emission={"rear": (1, 0, 0)})
        )
        self.assertTrue(before.detected.all())
        support.assert_channels_equal(self, after, before)


@support.requires_opengl
class AppearanceRenderingIntegrationTests(unittest.TestCase):
    def test_batched_overrides_are_per_instance_and_material_role(self):
        renderer = support.open_renderer(self)
        front = support.camera(renderer, 48, 48, 32)
        frame = _frame()
        old = front.capture(frame)
        texture = frame.scene_3d.geometry["body"].visual.material.baseColorTexture
        for light in (Environment(), Environment(0, 0.5)):
            current = replace(frame, timestamp_ms=40, environment=light)
            base = front.capture(current, previous=old)
            edited = current.with_appearance(_LEFT, tint=(1, 0.25, 0), emission={"rear": (1, 0, 0)})
            shot = front.capture(edited, previous=old)
            support.assert_channels_equal(self, shot, base, exclude=("rgb",))
            self.assertTrue(np.isfinite(shot.motion_px[24, 16]).all())
            np.testing.assert_array_equal(shot.rgb[:, 24:], base.rgb[:, 24:])
            np.testing.assert_array_equal(shot.rgb[32, 16], base.rgb[32, 16])
            self.assertEqual(shot.rgb[16, 16, 0], 255)
            self.assertLess(shot.rgb[24, 16, 1], base.rgb[24, 16, 1])
            if light.sun_direction is None:
                np.testing.assert_allclose(shot.rgb[24, 16], [128, 66, 0], atol=1)
                np.testing.assert_array_equal(shot.rgb[16, 16], [255, 64, 64])
            both = edited.with_appearance(_RIGHT, tint=(0, 1, 1), emission={"front": (0, 1, 0)})
            # Each independently edited half must survive batching with the other.
            right = front.capture(both.with_appearance(_LEFT))
            self.assertLess(right.rgb[24, 32, 0], base.rgb[24, 32, 0])
            self.assertEqual(right.rgb[32, 32, 1], 255)
            np.testing.assert_array_equal(right.rgb[:, :24], base.rgb[:, :24])
            expected = np.concatenate((shot.rgb[:, :24], right.rgb[:, 24:]), axis=1)
            for image in renderer.render_many(both, (base.view, base.view)):
                np.testing.assert_array_equal(image.rgb, expected)
        np.testing.assert_array_equal(front.capture(frame).rgb, old.rgb)
        self.assertEqual(texture.getpixel((0, 0)), (128, 128, 128))
