"""Verify calibrated EGL rasterization on synthetic, unlit triangles."""

import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np
import support
import trimesh
from PIL import Image
from trimesh.transformations import rotation_matrix, translation_matrix

from tactics.backend import OpenGLRenderer, RenderView
from tactics.backend.readback import _TransferError


def _textured_panel(image, factor=None):
    mesh = support.panel()
    # The first vertex projects to the bottom right. Trimesh UVs start at bottom left.
    mesh.visual = trimesh.visual.TextureVisuals(
        uv=[[1, 0], [1, 1], [0, 1], [0, 0]],
        material=trimesh.visual.material.PBRMaterial(
            baseColorTexture=image, baseColorFactor=factor
        ),
    )
    return mesh


class OpenGLUnitTests(unittest.TestCase):
    def test_missing_moderngl_reports_extra(self):
        with patch.dict("sys.modules", {"moderngl": None}):
            with self.assertRaisesRegex(ImportError, r"tactics\[opengl\]"):
                OpenGLRenderer()

    def test_world_points_on_near_and_far_planes(self):
        pose = rotation_matrix(np.pi / 2, [0, 0, 1])
        pose[:3, 3] = [3, 4, 1]
        view = RenderView(16, 12, 8, 4, 9.5, 5.5, pose, 1, 8)
        # Looking along world +Y, the near point is on axis. The far point
        # is two metres left and two metres up, shifting it two pixels left and one up.
        world = np.array([[3, 5, 1, 1], [1, 12, 3, 1]])
        clip = world @ view.clip_from_world().T
        np.testing.assert_allclose(clip[:, 3], [1, 8])
        ndc = clip[:, :3] / clip[:, 3:]
        np.testing.assert_allclose(ndc[:, 2], [-1, 1])
        pixels = (ndc[:, :2] * [1, -1] + 1) * [view.width, view.height] / 2
        np.testing.assert_allclose(pixels, [[9.5, 5.5], [7.5, 4.5]])


@support.requires_opengl
class OpenGLIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.renderer = support.open_renderer(self)
        self.world = trimesh.Scene()
        self.frame = support.frame_3d(self.world, 20)
        self.view = RenderView(12, 10, 8, 4, 7, 6, np.eye(4), 0.1, 10)

    def test_only_visible_meshes_upload_and_stay_resident_until_eviction(self):
        mesh = _textured_panel(Image.new("RGB", (1, 1), (12, 34, 56)))
        self.world.geometry["tile"] = mesh
        # Place copies beyond each clip plane. Moving the camera left reveals two.
        outside = (
            [0.05, 0, 0],
            [11, 0, 0],
            [-2, 0, 0],
            [2, -3, 0],
            [2, 3, 0],
            [2, 4, 0],
            [2, 0, -4],
            [2, 0, 4],
        )
        for i, position in enumerate(outside):
            self.world.graph.update(frame_to=str(i), geometry="tile", translation=position)
        shifted = replace(self.view, pose=translation_matrix([0, 3, 0]))
        ctx = self.renderer._ctx
        with (
            patch.object(ctx, "vertex_array", wraps=ctx.vertex_array) as arrays,
            patch.object(ctx, "texture", wraps=ctx.texture) as textures,
        ):
            self.assertTrue(np.isposinf(self.renderer.render(self.frame, self.view).depth_m).all())
            arrays.assert_not_called()
            textures.assert_not_called()
            first = self.renderer.render(self.frame, shifted)
            np.testing.assert_allclose(first.rgb[5, [2, 6]], [[12, 34, 56]] * 2, atol=1)
            self.renderer.render(self.frame, self.view)
            np.testing.assert_array_equal(self.renderer.render(self.frame, shifted).rgb, first.rgb)
            arrays.assert_called_once()
            textures.assert_called_once()

            mesh.visual.material.baseColorTexture = Image.new("RGB", (1, 1), (200, 30, 80))
            changed = self.renderer.render(self.frame, shifted)
            np.testing.assert_allclose(changed.rgb[5, 6], [200, 30, 80], atol=1)
            self.assertEqual(len(self.renderer._textures), 1)
        owner = self.renderer._meshes[id(mesh)].buffers
        with patch.object(owner, "close", wraps=owner.close) as release:
            self.renderer.render(replace(self.frame, scene_3d=trimesh.Scene()), shifted)
            release.assert_called_once()
        self.assertFalse(self.renderer._textures)
        np.testing.assert_array_equal(self.renderer.render(self.frame, shifted).rgb, changed.rgb)

    def test_surfaces_crossing_the_eye_and_screen_are_not_culled(self):
        # A surface can cover the entire image without any corner inside it.
        large = support.panel(side_m=20, rgb=(1, 2, 3))
        self.world.add_geometry(large, transform=translation_matrix([3, 0, 0]))
        crossing = support.panel(rgb=(200, 30, 50))
        crossing.vertices[:, 0] = [-1, -1, 2, 2]
        self.world.add_geometry(crossing)
        result = self.renderer.render(self.frame, self.view)
        self.assertEqual(set(result.rgb[..., 0].ravel()), {1, 200})
        # The background is at 3 m. The crossing panel is always closer.
        background = result.rgb[..., 0] == 1
        np.testing.assert_allclose(result.depth_m[background], 3, atol=1e-6)
        self.assertTrue((result.depth_m[~background] < 3).all())

    def test_mesh_and_uv_edits_invalidate_upload_and_bounds(self):
        texels = np.array([[[255, 0, 0], [0, 255, 0]]], dtype=np.uint8)
        mesh = _textured_panel(Image.fromarray(texels))
        mesh.visual.uv[:] = (0.25, 0.5)
        self.world.add_geometry(mesh, transform=translation_matrix([2, 0, 0]))
        first = self.renderer.render(self.frame, self.view)
        np.testing.assert_array_equal(first.rgb[5, 6], [255, 0, 0])
        mesh.visual.uv[:, 0] = 0.75
        changed = self.renderer.render(self.frame, self.view)
        np.testing.assert_array_equal(changed.rgb[5, 6], [0, 255, 0])
        mesh.vertices[:, 0] = -3
        hidden = self.renderer.render(self.frame, self.view)
        self.assertTrue(np.isposinf(hidden.depth_m).all())
        mesh.vertices[:, 0] = 1
        visible = self.renderer.render(self.frame, self.view)
        self.assertAlmostEqual(visible.depth_m[5, 6], 3, places=5)
        mesh.faces[0, 0] = len(mesh.vertices)
        with self.assertRaisesRegex(ValueError, "Invalid triangle indices"):
            self.renderer.render(self.frame, self.view)

    def test_textured_panel_requires_finite_uv_per_vertex(self):
        mesh = _textured_panel(Image.new("RGB", (1, 1)))
        pose = translation_matrix([2, 0, 0])
        self.world.add_geometry(mesh, transform=pose)
        for uv in (np.zeros((3, 2)), np.full((4, 2), np.nan), None):
            mesh.visual.uv = uv
            with self.subTest(uv=uv), self.assertRaisesRegex(ValueError, "(?i)uv"):
                self.renderer.render(self.frame, self.view)

    def _check_batch(self, views):
        results = self.renderer.render_many(self.frame, views)
        for i, (view, image) in enumerate(zip(views, results, strict=True)):
            with self.subTest(view=i):
                support.assert_channels_equal(self, image, self.renderer.render(self.frame, view))
        return results

    def test_batch_matches_single_views_with_mixed_sizes_mounts_and_clipping(self):
        texels = np.array([[[128, 192, 64], [0, 255, 0]], [[0, 0, 255], [64, 128, 192]]], "u1")
        texture = Image.fromarray(texels)
        tile = _textured_panel(texture, [255] * 4)
        vertices = tile.vertices.copy()
        self.world.geometry["tile"] = tile
        for i, position in enumerate(([2, 0, 0], [2, 1.5, 0], [-3, 0, 0])):
            self.world.graph.update(frame_to=str(i), geometry="tile", translation=position)
        tinted = _textured_panel(texture, [128, 64, 255, 255])
        self.world.add_geometry(tinted, transform=translation_matrix([2, -1.5, 0]))
        # Clipping the nearest tile must expose the farther panel and its untextured material.
        far = support.panel()
        material = trimesh.visual.material.PBRMaterial(baseColorFactor=[200, 80, 5, 255])
        far.visual = trimesh.visual.TextureVisuals(material=material)
        self.world.add_geometry(far, transform=translation_matrix([4, 0, 0]))

        front = replace(self.view, fx_px=4)
        rear = replace(front, pose=rotation_matrix(np.pi, [0, 0, 1]))
        narrow = RenderView(7, 9, 6, 4, 2.5, 3.5, translation_matrix([0, 1.5, 0]), 0.1, 10)
        views = (
            front,
            narrow,
            replace(front, near_m=2.5, cx_px=6.5, cy_px=5.5),
            rear,
            replace(narrow, far_m=1),
        )
        results = self._check_batch(views)
        # The off-centre view places three 2 x 2 tiles at a common axial depth.
        depth = np.full((10, 12), np.inf)
        for column in (3, 6, 9):
            depth[5:7, column : column + 2] = 2
        np.testing.assert_allclose(results[0].depth_m, depth, atol=1e-6)
        np.testing.assert_array_equal(tile.vertices, vertices)
        np.testing.assert_allclose(results[0].rgb[5:7, 6:8], texels, atol=1)
        # Shared texture, independent linear gain. Half of sRGB 128 in linear space is 93.
        np.testing.assert_allclose(results[0].rgb[5, 9], [93, 102, 64], atol=1)
        with OpenGLRenderer(textured=False) as flat:
            baseline = flat.render(self.frame, front)
        np.testing.assert_array_equal(baseline.rgb[5:7, 6:8], 255)
        np.testing.assert_array_equal(results[0].depth_m, baseline.depth_m)
        self.assertAlmostEqual(results[1].depth_m[3, 2], 2, places=5)
        self.assertAlmostEqual(results[2].depth_m[5, 6], 4, places=5)
        np.testing.assert_array_equal(results[2].rgb[5, 6], [200, 80, 5])
        self.assertAlmostEqual(results[3].depth_m[5, 6], 3, places=5)
        self.assertTrue(np.isposinf(results[4].depth_m).all())
        self.assertFalse(results[4].rgb.any())

    def test_batch_preserves_draw_order_for_interleaved_coplanar_instances(self):
        red, green = (250, 12, 34), (11, 235, 87)
        self.world.geometry["a"] = support.panel(rgb=red)
        self.world.geometry["b"] = support.panel(rgb=green)
        # Fill one shader batch with more distant red panels. Dropping the next red
        # panel, or sorting the coplanar panels by mesh, changes the winning colour.
        for i in range(len(self.renderer._transforms)):
            self.world.graph.update(frame_to=str(i), geometry="a", translation=[3, 1, 0])
        for i, (key, y) in enumerate((("a", 1), ("b", -1), ("a", -1), ("b", 1))):
            self.world.graph.update(frame_to=f"front{i}", geometry=key, translation=[2, y, 0])
        views = (self.view, replace(self.view, fx_px=4))
        images = self.renderer.render_many(self.frame, views)
        for view, image in zip(views, images, strict=True):
            offset = int(view.fx_px / 2)
            np.testing.assert_array_equal(image.rgb[5, [7 - offset, 7 + offset]], [red, green])

    def _fences(self):
        fences = self.renderer._readback._fences
        if fences is None:
            self.skipTest("EGL sync functions unavailable")
        return fences

    def test_readback_queues_two_views_before_wait_and_recycles_slots(self):
        fences = self._fences()
        transfer = self.renderer._readback
        views = (self.view,) * 3
        queued = []
        finish = fences._finish

        def _wait(fence):
            queued.append(submit.call_count)
            finish(fence)

        with (
            patch.object(fences, "_submit", wraps=fences._submit) as submit,
            patch.object(fences, "_finish", _wait),
        ):
            self.renderer.render_many(self.frame, views)
        self.assertEqual(len(queued), len(views))
        self.assertEqual(submit.call_count, len(views))
        self.assertGreaterEqual(queued[0], 2)
        targets = set(transfer._slots)
        self.renderer.render_many(self.frame, views)
        self.assertEqual(set(transfer._slots), targets)
        self.renderer.render_many(self.frame, (self.view, replace(self.view, width=9)))
        self.assertEqual(len(targets.intersection(transfer._slots)), 1)
        self.renderer.close()
        self.assertFalse(any(transfer._slots))

    def _visible_and_clipped_views(self):
        self.world.add_geometry(
            support.panel(rgb=(91, 72, 53)), transform=translation_matrix([2, 0, 0])
        )
        return self.view, replace(self.view, far_m=1)

    def test_wait_failure_discards_pending_reads_and_retries_current_batch(self):
        fences = self._fences()
        visible, clipped = self._visible_and_clipped_views()
        with (
            patch.object(fences, "_finish", side_effect=_TransferError("timeout")),
            patch.object(fences, "_delete", wraps=fences._delete) as delete,
        ):
            self._check_batch((visible, clipped, visible))
        self.assertEqual(delete.call_count, 2)
        self.assertIsNone(self.renderer._readback._fences)

    def test_draw_failure_cleans_pending_fence_and_propagates(self):
        fences = self._fences()
        views = (self.view, self.view)
        with (
            patch.object(self.renderer, "_draw", side_effect=[None, ValueError("invalid mesh")]),
            patch.object(fences, "_delete", wraps=fences._delete) as delete,
            self.assertRaisesRegex(ValueError, "invalid mesh"),
        ):
            self.renderer.render_many(self.frame, views)
        delete.assert_called_once()
        self.assertEqual(len(self.renderer.render_many(self.frame, views)), 2)
        self.assertIs(self.renderer._readback._fences, fences)

    def test_results_survive_clearing_the_scene_and_closing_the_renderer(self):
        with self.assertRaisesRegex(ValueError, "build_3d"):
            self.renderer.render(replace(self.frame, scene_3d=None), self.view)
        views = self._visible_and_clipped_views()
        first, _ = self.renderer.render_many(self.frame, views)
        rgb, depth = first.rgb.copy(), first.depth_m.copy()
        self.assertTrue(np.isfinite(depth).any())
        empty = replace(self.frame, timestamp_ms=40, scene_3d=trimesh.Scene())
        for image in self.renderer.render_many(empty, views):
            self.assertFalse(image.rgb.any())
            self.assertTrue(np.isposinf(image.depth_m).all())
        self.assertEqual(self.renderer.render_many(empty, ()), ())
        self.renderer.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self.renderer.render(self.frame, self.view)
        np.testing.assert_array_equal(first.rgb, rgb)
        np.testing.assert_array_equal(first.depth_m, depth)
