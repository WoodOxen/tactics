"""Verify offline simplification and sidecar loading without external assets."""

import json
import sys
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import support
import trimesh
from trimesh.visual.material import PBRMaterial

from tactics.asset import AssetRegistry, load_glb
from tactics.asset.simplify import simplify, write_lods


def _sphere(subdivisions=3):
    # A unit sphere has known normals, so the fixture needs no sparse solver.
    mesh = trimesh.creation.icosphere(subdivisions=subdivisions)
    mesh.vertex_normals = mesh.vertices.copy()
    return mesh


class SimplificationUnitTests(unittest.TestCase):
    def setUp(self):
        self.path = support.temporary_directory(self) / "model.glb"

    def test_optional_dependency_and_pass_through(self):
        mesh = _sphere()
        box = trimesh.creation.box()
        with patch.dict(sys.modules, {"meshoptimizer": None}):
            self.assertIs(simplify(box, 0.1), box)
            self.assertIs(simplify(mesh, 1), mesh)
            with self.assertRaisesRegex(ImportError, r"tactics\[simplify\]"):
                simplify(mesh, 0.25)
            mesh.visual.vertex_colors = [220, 100, 40, 255]
            self.assertIs(simplify(mesh, 0.25), mesh)
            mesh.visual = trimesh.visual.TextureVisuals(uv=mesh.vertices[:, :2])
            mesh.visual.vertex_attributes["color"] = np.ones((len(mesh.vertices), 4))
            self.assertIs(simplify(mesh, 0.25), mesh)
            box.export(self.path)
            sidecar = write_lods(self.path)
            self.assertEqual(json.loads(sidecar.read_bytes())["lods"], {})
            self.assertFalse(list(self.path.parent.glob("*.npz")))

    def test_invalid_ratios_and_unrelated_template(self):
        mesh = trimesh.creation.box()
        for value in (0, 1.5, float("nan")):
            with self.subTest(ratio=value), self.assertRaisesRegex(ValueError, "ratio"):
                simplify(mesh, value)
        for ratios in ((), (0.25, 0.5), (1,), (0.2, 0.2)):
            with self.subTest(ratios=ratios), self.assertRaisesRegex(ValueError, "ratio"):
                write_lods(self.path, ratios=ratios)
        mesh.export(self.path)
        template = load_glb(self.path)
        _sphere().export(self.path)
        with self.assertRaisesRegex(ValueError, "does not match"):
            write_lods(self.path, template=template)
        self.assertFalse(self.path.with_suffix(".lod.json").exists())

    def test_custom_reducer_and_failed_regeneration(self):
        scene = trimesh.Scene({"ball": _sphere(), "box": trimesh.creation.box()})
        scene.export(self.path)
        template = load_glb(self.path)

        # The far level must reuse the medium sphere when the reducer returns its input.
        medium = _sphere(2)

        def _reduce(source, ratio):
            return medium if source is template.geometry["ball"] and ratio > 0.2 else source

        sidecar = write_lods(self.path, template=template, reducer=_reduce)
        saved = sidecar.read_bytes()
        # A failed second level must not publish the changed first level.
        smaller = _sphere(1)
        outside = _sphere(1).apply_translation([30, 0, 0])
        with self.assertRaisesRegex(ValueError, "bounds"):
            write_lods(self.path, reducer=lambda mesh, ratio: smaller if ratio > 0.2 else outside)
        self.assertEqual(sidecar.read_bytes(), saved)
        registry = AssetRegistry()
        base = registry.register_glb("sample", self.path)
        for level in (1, 2):
            reduced = registry.load("sample", lod=level)
            self.assertEqual(len(reduced.geometry["ball"].faces), len(medium.faces))
            self.assertIs(reduced.geometry["box"], base.geometry["box"])
        with self.assertRaisesRegex(ValueError, "original source"):
            write_lods(self.path, template=registry.load("sample", lod=1))

    def test_retry_after_degenerate_triangles(self):
        mesh = _sphere()
        collapsed = len(mesh.faces) // 8

        def _collapse(out, indices, *args, target_index_count, **kwargs):
            size = target_index_count.value
            out[:size] = indices[:size]
            # The same seam triangles collapse at any target size.
            out[: 3 * collapsed] = 0
            return size

        mock = SimpleNamespace(simplify_with_attributes=_collapse)
        with patch.dict(sys.modules, {"meshoptimizer": mock}):
            reduced = simplify(mesh, 0.25)
        self.assertTrue(reduced.nondegenerate_faces().all())
        self.assertGreaterEqual(len(reduced.faces), 0.25 * len(mesh.faces))
        self.assertLess(len(reduced.faces), len(mesh.faces))


@unittest.skipUnless(find_spec("meshoptimizer"), "requires tactics[simplify]")
class SimplificationIntegrationTests(unittest.TestCase):
    def test_textured_levels_retain_extrema_vertex_data_and_shared_graph(self):
        path = support.temporary_directory(self) / "model.glb"
        mesh = _sphere()
        mesh.visual = trimesh.visual.TextureVisuals(
            uv=(mesh.vertices[:, :2] + 1.0) / 2.0, material=PBRMaterial(name="paint")
        )
        scene = trimesh.Scene()
        scene.add_geometry(mesh, node_name="left", geom_name="ball")
        scene.graph.update(frame_to="right", geometry="ball", translation=[4, 0, 0])
        scene.export(path)
        source = path.read_bytes()
        written = write_lods(path)
        self.assertEqual(written.read_bytes(), write_lods(path).read_bytes())
        self.assertEqual(source, path.read_bytes())
        registry = AssetRegistry()
        base = registry.register_glb("model", path, up_axis="Z", metres_per_unit=0.25)
        ball = base.geometry["ball"]
        previous_count = len(ball.faces)
        xyz = {tuple(p): i for i, p in enumerate(ball.vertices)}
        for level in (1, 2):
            loaded = registry.load("model", lod=level)
            reduced = loaded.geometry["ball"]
            self.assertLess(len(reduced.faces), previous_count)
            previous_count = len(reduced.faces)
            self.assertEqual(loaded.graph["right"][1], loaded.graph["left"][1])
            np.testing.assert_allclose(loaded.bounds, base.bounds)
            self.assertIs(reduced.visual.material, ball.visual.material)
            indices = [xyz[tuple(p)] for p in reduced.vertices]
            np.testing.assert_allclose(reduced.visual.uv, ball.visual.uv[indices], atol=1e-6)
            np.testing.assert_allclose(
                reduced.vertex_normals, ball.vertex_normals[indices], atol=1e-6
            )
