"""Daylight changes RGB only, even when shadow casters are off camera."""

import unittest
from dataclasses import replace
from math import pi
from unittest.mock import patch

import numpy as np
import support
import trimesh
from PIL import Image
from trimesh.transformations import rotation_matrix, translation_matrix

from tactics.backend import RenderView
from tactics.scene import Environment, Scene


class EnvironmentUnitTests(unittest.TestCase):
    def test_invalid_sun_angles_and_fog(self):
        for angles in ((1, None), (None, 1), (0, pi), (np.nan, 1)):
            with self.subTest(angles=angles), self.assertRaises(ValueError):
                Environment(*angles)
        for fog in (np.nan, -0.01):
            with self.subTest(fog=fog), self.assertRaises(ValueError):
                Environment(fog_extinction_per_m=fog)

    def test_map_direction_towards_sun(self):
        self.assertIsNone(Environment().sun_direction)
        for angles, vector in [
            ((0, 0), (1, 0, 0)),
            ((pi / 2, 0), (0, 1, 0)),
            ((-pi, pi / 2), (0, 0, 1)),
            ((0, -pi / 2), (0, 0, -1)),
        ]:
            with self.subTest(angles=angles):
                np.testing.assert_allclose(Environment(*angles).sun_direction, vector, atol=1e-12)


@support.requires_opengl
class LightingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.renderer = support.open_renderer(self)
        pose = rotation_matrix(pi / 2, (0, 1, 0))
        pose[2, 3] = 6
        self.view = RenderView(65, 65, 100, 100, 32.5, 32.5, pose, 0.1, 20)
        self.world = trimesh.Scene()
        self.ground = trimesh.Trimesh(
            vertices=[[-4, -4, 0], [4, -4, 0], [4, 4, 0], [-4, 4, 0]],
            faces=[[0, 1, 2], [0, 2, 3]],
            process=False,
        )
        self.ground.visual.face_colors = [160, 160, 160, 255]
        self.world.add_geometry(self.ground)
        self.frame = support.frame_3d(self.world)

    def _render(self, azimuth, elevation):
        frame = replace(self.frame, environment=Environment(azimuth, elevation))
        return self.renderer.render(frame, self.view)

    def test_unknown_and_below_horizon_do_not_allocate_shadow_map(self):
        unlit = self._render(None, None)
        np.testing.assert_array_equal(unlit.rgb, 160)
        dark = self._render(0, -0.5)
        np.testing.assert_array_equal(dark.rgb, self._render(pi, 0).rgb)
        self.assertTrue(((0 < dark.rgb) & (dark.rgb < unlit.rgb)).all())
        self.assertIsNone(self.renderer._shadows)

    def test_off_camera_caster_sun_and_motion(self):
        # The box is above the image, yet the 45 degree sun projects it on the centre.
        self.world.add_geometry(
            trimesh.creation.box(extents=(0.6, 0.6, 0.2)),
            node_name="caster",
            geom_name="box",
            transform=translation_matrix([2, 0, 2]),
        )
        plain = self._render(None, None)
        shade = self._render(0, pi / 4)
        other = self._render(pi, pi / 4)
        np.testing.assert_allclose(plain.depth_m, 6, atol=1e-5)
        support.assert_channels_equal(self, shade, plain, exclude=("rgb",))
        self.assertLess(int(shade.rgb[32, 32, 0]), int(other.rgb[32, 32, 0]) - 40)
        np.testing.assert_array_equal(shade.rgb[32, 12], other.rgb[32, 12])
        self.world.graph.update(frame_to="caster", geometry="box", translation=[2, 1.2, 2])
        moved = self._render(0, pi / 4)
        np.testing.assert_array_equal(moved.rgb[32, 32], other.rgb[32, 32])
        np.testing.assert_array_equal(moved.rgb[32, 12], shade.rgb[32, 32])
        np.testing.assert_array_equal(self._render(None, None).rgb, plain.rgb)
        self.renderer.close()
        self.assertIsNone(self.renderer._shadows)

    def test_packed_material_is_linear_and_separate_from_color(self):
        image = Image.new("RGB", (1, 1), (128, 128, 128))
        self.ground.visual = trimesh.visual.TextureVisuals(
            uv=np.zeros((4, 2)),
            material=trimesh.visual.material.PBRMaterial(
                baseColorTexture=image,
                metallicRoughnessTexture=image,
                occlusionTexture=image,
                roughnessFactor=1,
                metallicFactor=0,
            ),
        )
        np.testing.assert_allclose(self._render(None, None).rgb, 128, atol=1)
        # 128 sRGB -> 0.216 linear, times 0.25 ambient and 128/255 occlusion.
        np.testing.assert_allclose(self._render(0, 0).rgb, 46, atol=1)
        matte = self._render(0, pi / 2)
        self.ground.visual.material.metallicFactor = 1
        metal = self._render(0, pi / 2)
        self.assertGreater(metal.rgb[32, 32, 0], matte.rgb[32, 32, 0])
        self.ground.visual.material.roughnessFactor = 0.5
        smooth = self._render(0, pi / 2)
        self.assertGreater(smooth.rgb[32, 32, 0], metal.rgb[32, 32, 0])

    @support.requires_scene
    def test_shadow_cache_shared_by_views_until_geometry_or_sun_changes(self):
        # A plain Trimesh scene is mutable. Only a published scene snapshot can be reused.
        actor = support.vehicle(1, lambda t: (0, t // 100), size_m=(1, 1, 1))
        scene = Scene()
        sun = Environment(0, pi / 4)
        views = (self.view, replace(self.view, fx_px=80))
        first = scene.update({1: actor}, 0, sun, build_3d=True)
        reference = self.renderer.render(first, self.view)
        shadows = self.renderer._shadows
        with patch.object(shadows, "_draw", wraps=shadows._draw) as draw:
            still = scene.update({1: actor}, 50, sun, build_3d=True)
            self.renderer.render_many(still, views)
            draw.assert_not_called()
            moved = scene.update({1: actor}, 100, sun, build_3d=True)
            self.renderer.render_many(moved, views)
            draw.assert_called_once()
            self.renderer.render_many(replace(moved, environment=Environment(pi, pi / 4)), views)
            self.assertEqual(draw.call_count, 2)
        np.testing.assert_array_equal(reference.rgb, self.renderer.render(first, self.view).rgb)
