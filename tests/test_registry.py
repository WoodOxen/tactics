"""Load standalone GLBs and select, validate and cache catalog templates."""

import json
import math
import unittest
from io import BytesIO
from types import SimpleNamespace

import numpy as np
import support
import trimesh
from PIL import Image
from trimesh.visual.material import PBRMaterial

from tactics.asset import AssetRegistry, load_glb
from tactics.asset.validation import validate_geometry
from tactics.scene import Scene, StaticAssetPlacement


def _rack(case):
    path = support.temporary_directory(case) / "rack.glb"
    mesh = trimesh.creation.box(extents=[4, 3, 2])
    mesh.visual = trimesh.visual.TextureVisuals(
        uv=np.linspace(0, 1, 2 * len(mesh.vertices)).reshape(-1, 2),
        material=PBRMaterial(
            baseColorTexture=Image.new("RGB", (1, 1), (25, 50, 75)),
            metallicFactor=0.75,
            roughnessFactor=0.5,
        ),
    )
    model = trimesh.Scene()
    model.graph.update(frame_to="rack", translation=[10, 20, 30])
    model.add_geometry(
        mesh,
        parent_node_name="rack",
        geom_name="box",
        node_name="left",
        metadata={"original": "first"},
    )
    model.graph.update(frame_from="rack", frame_to="right", geometry="box", translation=[8, 0, 0])
    model.export(path)
    return path


class StaticGLBUnitTests(unittest.TestCase):
    def test_normalize_shared_mesh_preserving_material_and_node_extras(self):
        path = _rack(self)
        data = path.read_bytes()
        model = load_glb(path, metres_per_unit=0.5)
        np.testing.assert_allclose(model.bounds, [[-3, -0.5, 0], [3, 0.5, 1.5]], atol=1e-8)
        np.testing.assert_allclose(model.metadata["tactics"]["dimensions_m"], [6, 1, 1.5])
        key = model.graph["left"][1]
        self.assertEqual(key, model.graph["right"][1])
        np.testing.assert_allclose(model.graph["right"][0][:3, 3], [2, 0, 0.75], atol=1e-8)
        children = {
            node: edge["metadata"]
            for parent, node, edge in model.graph.to_edgelist()
            if parent == "rack"
        }
        self.assertEqual(children["left"]["original"], "first")
        self.assertEqual({m["tactics"]["part_id"] for m in children.values()}, {"left", "right"})
        self.assertEqual(path.read_bytes(), data)

        visual = model.geometry[key].visual
        np.testing.assert_allclose(visual.uv, np.linspace(0, 1, 16).reshape(-1, 2), atol=1e-7)
        self.assertEqual(visual.material.baseColorTexture.getpixel((0, 0)), (25, 50, 75))
        self.assertEqual(visual.material.metallicFactor, 0.75)
        self.assertEqual(visual.material.roughnessFactor, 0.5)

    def test_only_successful_static_registration_reserves_the_key(self):
        path = _rack(self)
        assets = AssetRegistry()
        key = "vehicle/dynamic/car"
        for opts in ({"up_axis": "X"}, {"metres_per_unit": 0}, {"metres_per_unit": np.nan}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                assets.register_glb(key, path, **opts)
        broken = path.with_name("broken.glb")
        broken.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "broken.glb"):
            assets.register_glb(key, broken)
        with self.assertRaises(KeyError):
            assets.load(key)

        model = assets.register_glb(key, path, up_axis="Z")
        self.assertIs(assets.load(key), model)
        self.assertEqual(model.metadata["tactics"]["key"], key)
        np.testing.assert_allclose(model.extents, [12, 3, 2])
        self.assertIsNone(assets.resolve("demo", SimpleNamespace(id_=8, type_="car"), 0))
        with self.assertRaisesRegex(ValueError, "already registered"):
            assets.register_glb(key, path)
        for opts in ({}, {"up_axis": "Z", "metres_per_unit": 0.01}):
            with self.subTest(opts=opts):
                other = AssetRegistry().register_glb(key, path, **opts)
                self.assertNotEqual(
                    other.metadata["tactics"]["revision"], model.metadata["tactics"]["revision"]
                )

    def test_reject_invalid_geometry_and_missing_texture_coordinates(self):
        for face, reason in (([0, 0, 0], "Degenerate"), ([0, 1, 99], "Invalid triangle")):
            mesh = trimesh.creation.box()
            mesh.faces[0] = face
            with self.subTest(face=face), self.assertRaisesRegex(ValueError, reason):
                validate_geometry(trimesh.Scene(mesh))
        mesh = trimesh.creation.box()
        mesh.visual = trimesh.visual.TextureVisuals(
            material=PBRMaterial(baseColorTexture=Image.new("RGB", (2, 2)))
        )
        with self.assertRaisesRegex(ValueError, "UV"):
            validate_geometry(trimesh.Scene(mesh))


@support.requires_placements
class StaticGLBIntegrationTests(unittest.TestCase):
    def test_place_two_instances_without_mutating_the_template(self):
        assets = AssetRegistry()
        model = assets.register_glb("rack", _rack(self))
        before = model.graph.to_edgelist()
        scene = Scene(
            assets=assets,
            placements=[
                StaticAssetPlacement("one", "rack", (10, 0)),
                StaticAssetPlacement("two", "rack", (30, 0)),
            ],
        )
        world = scene.update({}, 0, build_3d=True).scene_3d
        (mesh,) = world.geometry.values()
        self.assertIs(mesh, model.geometry["box"])
        self.assertEqual(len(world.graph.nodes_geometry), 4)
        np.testing.assert_allclose(world.bounds, [[4, -1, 0], [36, 1, 3]], atol=1e-8)
        self.assertEqual(model.graph.to_edgelist(), before)


class RegistryUnitTests(unittest.TestCase):
    key = "vehicle/dynamic/sedan"

    def setUp(self):
        self.root = support.temporary_directory(self)
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"assets": {self.key: "."}}))

        image = self.root / "pixel.png"
        Image.new("RGB", (1, 1), (12, 34, 56)).save(image)
        maps = dict.fromkeys(("base_color", "normal", "orm"), support.file_record(image))
        self.uv = [[0, 0], [1, 0], [0, 1]]
        triangle = trimesh.Trimesh(
            vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0]],
            faces=[[0, 1, 2]],
            visual=trimesh.visual.TextureVisuals(
                uv=self.uv, material=PBRMaterial(doubleSided=True)
            ),
            process=False,
        )
        self.source = trimesh.Scene()
        self.source.add_geometry(triangle, geom_name="left_tyre", transform=np.diag([2, 1, 1, 1]))
        self.glb = self.root / "geometry.glb"
        self.source.export(self.glb)
        self.report = {"runtime_admitted": True, "geometry": {"max_steer_deg": 15}}
        self.manifest = {
            "target_asset_id": "vehicle/car",
            "runtime_admitted": True,
            "bbox": [4.5, 1.8, 1.5],
            "geometry": support.file_record(self.glb),
            "materials": {"rubber": {"maps": maps, "roughness": 0.6, "metallic": 0.0}},
            "parts": [{"name": "left_tyre", "semantic": "wheel", "material_role": "rubber"}],
            "wheel_anchors": [
                {
                    "name": "left",
                    "center_m": [1, 2, 0.3],
                    "radius_m": 0.3,
                    "width_m": 0.2,
                    "steer": True,
                }
            ],
        }
        self._write_manifest()

    def _write_manifest(self, directory=None):
        support.write_manifest(directory or self.root, self.manifest, self.report)

    def _write_lod(self, **overrides):
        arrays = {
            "v0": np.array([[0, 0, 0], [1, 0, 0], [0, 0.5, 0]], dtype="f4"),
            "f0": np.array([[0, 1, 2]], dtype="i4"),
            "n0": np.array([[0, 0, 1]] * 3, dtype="f4"),
            "u0": np.array(self.uv, dtype="f4"),
        }
        arrays.update(overrides)
        path = self.root / "geometry.lod2.npz"
        np.savez(path, **{k: v for k, v in arrays.items() if v is not None})
        return path

    def test_inline_lod_checks_on_demand_and_preserves_material_and_wheel_frames(self):
        path = self._write_lod()
        self.manifest["lods"] = {"2": support.file_record(path)}
        self._write_manifest()
        registry = AssetRegistry(self.catalog)
        data = path.read_bytes()
        path.write_bytes(b"corrupt")
        base = registry.load(self.key)
        self.assertEqual(base.metadata["tactics"]["available_lods"], (0, 2))
        for lod in (True, -1, 0.5):
            with self.subTest(lod=lod), self.assertRaises(ValueError):
                registry.load(self.key, lod=lod)
        with self.assertRaisesRegex(KeyError, "LOD 1"):
            registry.load(self.key, lod=1)
        with self.assertRaisesRegex(ValueError, "checksum"):
            registry.load(self.key, lod=2)
        path.write_bytes(data)
        far = registry.load(self.key, lod=2)
        path.unlink()
        self.assertIs(registry.load(self.key, lod=2), far)
        self.assertEqual(
            far.metadata["tactics"]["lod_sha256"], self.manifest["lods"]["2"]["sha256"]
        )
        self.assertEqual(far.graph.to_edgelist(), base.graph.to_edgelist())
        (original,) = base.geometry.values()
        (reduced,) = far.geometry.values()
        self.assertIs(original.visual.material, reduced.visual.material)
        np.testing.assert_allclose(reduced.visual.uv, self.uv)
        self.assertAlmostEqual(original.extents[1], 1)
        self.assertAlmostEqual(reduced.extents[1], 0.5)

    def test_sidecar_is_source_bound_for_standalone_glbs_and_frozen_packs(self):
        sidecar = self.glb.with_suffix(".lod.json")
        doc = {
            "source_sha256": self.manifest["geometry"]["sha256"],
            "lods": {"2": support.file_record(self._write_lod())},
        }
        sidecar.write_text(json.dumps(doc))
        assets = AssetRegistry(self.catalog)
        static = assets.register_glb("standalone", self.glb, metres_per_unit=0.5)
        self.assertEqual(assets.load(self.key, lod=2).metadata["tactics"]["lod"], 2)
        # A smaller standalone mesh still uses the original ground-centering transform.
        far = assets.load("standalone", lod=2)
        self.assertEqual(static.graph.to_edgelist(), far.graph.to_edgelist())
        doc["source_sha256"] = "0" * 64
        sidecar.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, "source checksum"):
            assets.register_glb("stale", self.glb)
        self.assertNotIn("stale", assets)

    def test_reject_invalid_lod_arrays_and_outside_paths(self):
        for changes in (
            {"u0": None},
            {"n0": np.ones((3, 2))},
            {"v0": np.full((3, 3), np.nan)},
            {"v0": np.ones((3, 3)) * 2},
            {"f0": [[0, 1, 3]]},
            {"f0": [[0, 1, 1]]},
            {"f0": [[0.0, 1.0, 2.0]]},
            {"v1": np.zeros((3, 3))},
            {"v0": np.array([None], dtype=object)},
        ):
            self.manifest["lods"] = {"2": support.file_record(self._write_lod(**changes))}
            self._write_manifest()
            assets = AssetRegistry(self.catalog)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "LOD 2"):
                assets.load(self.key, lod=2)
        self.manifest["lods"]["2"]["path"] = "../outside.npz"
        self._write_manifest()
        with self.assertRaisesRegex(ValueError, "outside"):
            AssetRegistry(self.catalog).load(self.key)

    def test_pivot_and_part_metadata_survive_round_trip(self):
        self.source.graph.update(
            frame_to="copy",
            geometry="left_tyre",
            translation=[0, 3, 0],
            metadata={"tactics": {"detail": "second placement"}},
        )
        template = self._load_modified_pack()
        scene = trimesh.load_scene(
            BytesIO(template.export(file_type="glb")), file_type="glb", process=False
        )
        self.assertEqual(scene.metadata["tactics"]["key"], self.key)
        self.assertAlmostEqual(scene.metadata["tactics"]["maximum_steering_rad"], math.radians(15))
        np.testing.assert_allclose(scene.graph["left"][0][:3, 3], [1, 2, 0.3])
        parts = support.child_metadata(scene, "left")
        original, copy = sorted(parts, key=lambda node: "detail" in parts[node])
        self.assertNotEqual(parts[original]["part_id"], parts[copy]["part_id"])
        self.assertEqual(parts[original]["semantic"], "wheel")
        self.assertEqual(parts[copy]["detail"], "second placement")
        pose, geometry = scene.graph[original]
        np.testing.assert_allclose(pose, np.diag([2, 1, 1, 1]), atol=1e-7)
        self.assertEqual(geometry, scene.graph[copy][1])
        visual = scene.geometry[geometry].visual
        np.testing.assert_allclose(visual.uv, self.uv)
        self.assertTrue(visual.material.doubleSided)
        self.assertEqual(visual.material.name, "rubber")
        self.assertEqual(visual.material.normalTexture.getpixel((0, 0)), (12, 34, 56))

    def _load_modified_pack(self):
        self.source.export(self.glb)
        self.manifest["geometry"] = support.file_record(self.glb)
        self._write_manifest()
        return AssetRegistry(self.catalog).load(self.key)

    def test_material_identity_depends_on_role_and_source_index(self):
        rubber = self.manifest["materials"]["rubber"]
        self.manifest["materials"]["trim"] = dict(rubber)
        rubber["instance_tint"] = True
        parts = self.manifest["parts"]
        for name, role in (
            ("left_copy", "rubber"),
            ("left_clear", "rubber"),
            ("left_trim", "trim"),
        ):
            parts.append(dict(parts[0], name=name, material_role=role))
            mesh = self.source.geometry["left_tyre"].copy()
            if name == "left_clear":
                mesh.visual.material.baseColorFactor = [1, 2, 3, 80]
            self.source.add_geometry(mesh, geom_name=name)
        scene = self._load_modified_pack()
        tyre, copy, clear, trim = [m.visual.material for m in scene.geometry.values()]
        self.assertIs(tyre, copy)
        self.assertIsNot(tyre, clear)
        self.assertIsNot(tyre, trim)
        self.assertEqual(list(clear.baseColorFactor), [255, 255, 255, 80])
        self.assertTrue(scene.geometry["part_1"].metadata["tactics"]["instance_tint"])
        self.assertIs(tyre.baseColorTexture, trim.normalTexture)
        self.assertIs(tyre.occlusionTexture, tyre.metallicRoughnessTexture)

    def test_restricted_binding_uses_episode_and_native_id_without_loading(self):
        self.glb.unlink()
        actor = SimpleNamespace(id_=8, type_="car")
        same_text = SimpleNamespace(id_="8", type_="car")
        for scope, denied in (
            ({"compatible_instance_ids": ["8"]}, ("one", 7)),
            ({"episodes": {"one": ["8"]}}, ("two", 8)),
            ({"episode": "one", "compatible_instance_ids": ["8"]}, ("two", 8)),
            # The episode restriction also applies to IDs allowed globally.
            (
                {"compatible_instance_ids": ["8", "9"], "episodes": {"one": ["8"], "two": ["9"]}},
                ("two", 8),
            ),
        ):
            with self.subTest(scope=scope):
                self.report["scope"] = scope
                self._write_manifest()
                self.assertIsNone(AssetRegistry(self.catalog).resolve("one", actor, 0))
                registry = AssetRegistry(self.catalog, bindings={("one", 8): self.key})
                self.assertEqual(registry.resolve("one", actor, 0), self.key)
                self.assertIsNone(registry.resolve("two", actor, 0))
                self.assertIsNone(registry.resolve("one", same_text, 0))
                with self.assertRaisesRegex(ValueError, "not admitted"):
                    AssetRegistry(self.catalog, bindings={denied: self.key})
                with self.assertRaises(FileNotFoundError):
                    registry.load(self.key)

    def test_static_packs_cannot_be_shadowed_or_bound_to_participants(self):
        car, store = "vehicle/static/sedan", "building/retail/store"
        for key, kind in ((car, "car"), (store, "retail")):
            with self.subTest(key=key):
                if key == store:
                    self.manifest.update(
                        target_asset_id="building/retail", usage="static-placement"
                    )
                    self.manifest.pop("wheel_anchors")
                    self.manifest["parts"][0]["semantic"] = "building"
                    self.report.pop("geometry")
                    self._write_manifest()
                self.catalog.write_text(json.dumps({"assets": {key: "."}}))
                registry = AssetRegistry(self.catalog)
                with self.assertRaisesRegex(ValueError, "already registered"):
                    registry.register_glb(key, self.glb)
                info = registry.load(key).metadata["tactics"]
                self.assertEqual("maximum_steering_rad" in info, key == car)
                self.assertIsNone(registry.resolve("one", SimpleNamespace(id_=8, type_=kind), 0))
                with self.assertRaisesRegex(ValueError, "not admitted"):
                    AssetRegistry(self.catalog, bindings={("one", 8): key})

    def test_automatic_selection_uses_class_size_and_stable_tie_breaks(self):
        other = "vehicle/dynamic/long"
        folder = self.root / "long"
        folder.mkdir()
        self.manifest["bbox"][0] = 5.2
        self._write_manifest(folder)
        entries = {self.key: ".", other: "long"}
        self.catalog.write_text(json.dumps({"assets": entries}))
        registry = AssetRegistry(self.catalog)
        actor = SimpleNamespace(id_=1, type_="car", length=5.1)
        self.assertEqual(registry.resolve("one", actor, 5), other)
        actor.length = None
        self.catalog.write_text(json.dumps({"assets": dict(reversed(entries.items()))}))
        reverse = AssetRegistry(self.catalog)
        choices = [registry.resolve("one", actor, seed) for seed in range(16)]
        self.assertEqual(set(choices), set(entries))
        self.assertEqual(choices, [reverse.resolve("one", actor, seed) for seed in range(16)])
        actor.type_ = "pedestrian"
        self.assertIsNone(registry.resolve("one", actor, 5))

    def test_revision_includes_anchors_and_materials(self):
        original = AssetRegistry(self.catalog)
        self.manifest["materials"]["rubber"]["roughness"] = 0.8
        self._write_manifest()
        textured = AssetRegistry(self.catalog)
        self.manifest["wheel_anchors"][0]["radius_m"] = 0.33
        self._write_manifest()

        # Each registry must retain its own manifest even when loaded later.
        models = [r.load(self.key) for r in (original, textured, AssetRegistry(self.catalog))]
        self.assertEqual(len({m.metadata["tactics"]["revision"] for m in models}), 3)
        roughness = [m.geometry["part_0"].visual.material.roughnessFactor for m in models]
        self.assertEqual(roughness, [0.6, 0.8, 0.8])

    def test_invalid_assets_never_enter_cache(self):
        # The normal map has the same digest, but its own path still needs verification.
        image = self.root / "pixel.png"
        normal = self.root / "normal.png"
        normal.write_bytes(image.read_bytes())
        self.manifest["materials"]["rubber"]["maps"]["normal"] = support.file_record(normal)
        self._write_manifest()
        registry = AssetRegistry(self.catalog)
        for path in (self.glb, image, normal):
            original = path.read_bytes()
            path.write_bytes(b"corrupt")
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, f"checksum.*{path.name}"),
            ):
                registry.load(self.key)
            path.write_bytes(original)
        self.assertIsInstance(registry.load(self.key), trimesh.Scene)
        self.manifest["wheel_anchors"][0]["name"] = "right"
        self._write_manifest()
        with self.assertRaisesRegex(ValueError, "wheel anchor"):
            AssetRegistry(self.catalog).load(self.key)

    def test_reject_unapproved_or_corrupt_admission(self):
        (self.root / "admission.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "checksum"):
            AssetRegistry(self.catalog)
        self.report["runtime_admitted"] = False
        self._write_manifest()
        with self.assertRaisesRegex(ValueError, "not admitted"):
            AssetRegistry(self.catalog)
