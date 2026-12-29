"""Map triangulation, shared surface ownership and local participant footprints."""

import unittest
from importlib.util import find_spec
from types import SimpleNamespace

import numpy as np
import support
from trimesh.transformations import rotation_matrix
from trimesh.visual.material import PBRMaterial

from tactics.scene import Scene, capture_frame, instance_index, semantic_index

if support.HAS_SCENE:
    from shapely import LineString, Polygon, box, polygons, union_all

    from tactics.scene.geometry import map_surfaces, participant_mesh


def _area(shape, semantic="road"):
    return SimpleNamespace(geometry=shape, subtype=semantic)


def _line(kind, height=None, *, path=((-2, 0), (2, 0)), subtype="solid", width=1):
    return SimpleNamespace(
        geometry=LineString(path), type_=kind, subtype=subtype, width=width, height=height
    )


def _map(lanes=None, areas=None, lines=None):
    return SimpleNamespace(lanes=lanes or {}, areas=areas or {}, roadlines=lines or {})


def _world(road):
    return Scene(map_=road).update({}, 0, build_3d=True).scene_3d


def _parts(world):
    for node, info in support.child_metadata(world, "map").items():
        yield info, world.geometry[node]


@support.requires_scene
class SurfaceIntegrationTests(unittest.TestCase):
    def test_repaired_lane_keeps_disconnected_parts_and_source_geometry(self):
        crossing = Polygon([(0, 0), (2, 2), (2, 0), (0, 2)]).exterior
        map_ = _map({4: _area(crossing, "highway")})
        surfaces = list(map_surfaces(map_))
        self.assertEqual([s[:3] for s in surfaces], [("lane", 4, "road")] * 2)
        self.assertIs(map_.lanes[4].geometry, crossing)
        self.assertEqual(sum(m.area for *_, m in surfaces), 2)
        for _, _, _, polygon, mesh in surfaces:
            triangles = polygons(mesh.triangles[:, :, :2])
            self.assertTrue(union_all(triangles).equals(polygon))
            self.assertTrue((mesh.face_normals[:, 2] > 0).all())
            np.testing.assert_array_equal(mesh.visual.uv, mesh.vertices[:, :2])
            self.assertIsInstance(mesh.visual.material, PBRMaterial)

    def test_roadline_width_height_dashes_and_virtual_boundaries(self):
        line = _line("line_thin", 0, path=[(0, 0), (5, 0)], subtype="dashed", width="0.4")
        corner = _line("line_thick", path=[(0, 0), (1, 0), (1, 1)], width=None)
        map_ = _map(lines={1: line, 2: corner, 3: SimpleNamespace(type_="virtual")})
        first, second, joined = list(map_surfaces(map_))
        self.assertEqual(first[:3], ("roadline", 1, "marking"))
        self.assertAlmostEqual(first[-1].area + second[-1].area, 1.2)
        self.assertTrue((first[-1].vertices[:, 2] == 0).all())
        self.assertAlmostEqual(joined[-1].area, 0.48)
        line.width = 0
        with self.assertRaisesRegex(ValueError, "roadline.*1"):
            list(map_surfaces(map_))

    def test_partial_and_triple_overlaps_preserve_coverage_and_native_keys(self):
        lanes = {
            7: _area(box(0, 0, 4, 1), "driving"),
            "7": _area(box(1, 0, 5, 1), "highway"),
            "a+@": _area(box(2, 0, 3, 1)),
            # An overlap of one floating-point step must not create another patch.
            8: _area(box(np.nextafter(5.0, 0.0), 0, 6, 1)),
        }
        world = _world(_map(lanes))

        def _snapshot(world):
            return {mesh.bounds[0, 0]: info for info, mesh in _parts(world)}

        parts = _snapshot(world)
        reverse = _map(dict(reversed(lanes.items())))
        self.assertEqual(parts, _snapshot(_world(reverse)))
        self.assertEqual(len({p["instance_id"] for p in parts.values()}), 6)
        self.assertEqual(parts[0]["instance_id"], "map/lane/int:7")
        self.assertEqual(parts[4]["instance_id"], "map/lane/str:7")
        self.assertLess(instance_index(parts[0]["instance_id"]), 1 << 24)
        self.assertGreaterEqual(instance_index(parts[1]["instance_id"]), 1 << 31)
        pair = (("lane", 7), ("lane", "7"))
        self.assertEqual(parts[1]["source_2d_ids"], pair)
        self.assertEqual(parts[3]["source_2d_ids"], pair)
        self.assertCountEqual(parts[2]["source_2d_ids"], (*pair, ("lane", "a+@")))
        self.assertIsNone(parts[2]["source_2d_id"])
        self.assertEqual(parts[0]["semantic"], "driving")
        self.assertEqual(parts[1]["source_semantics"], ("driving", "road"))
        self.assertEqual(parts[1]["semantic"], "road")
        self.assertEqual(world.metadata["tactics"]["map_conflicts"], {})
        self.assertAlmostEqual(sum(mesh.area for _, mesh in _parts(world)), 6)

    def test_nested_rings_preserve_holes_and_exclude_unrelated_islands(self):
        ring = Polygon(box(0, 0, 8, 8).exterior, [box(2, 2, 6, 6).exterior])
        island = box(3, 3, 5, 5)
        road = _map({1: _area(ring), 2: _area(ring)}, {"i": _area(island, "walkway")})
        world = _world(road)
        self.assertEqual(len(world.geometry), 2)
        for info, mesh in _parts(world):
            xy = union_all(polygons(mesh.triangles[:, :, :2]))
            expected = ring if info["semantic"] == "road" else island
            self.assertTrue(xy.equals(expected))
            self.assertAlmostEqual(mesh.area, expected.area)

    def test_markings_and_kerbs_only_take_priority_at_matching_heights(self):
        lines = {1: _line("line_thin"), 2: _line("road_border"), 3: _line("curbstone", 0.1)}
        road = _map(lines=lines)
        world = _world(road)
        layers = {mesh.vertices[0, 2]: info for info, mesh in _parts(world)}
        self.assertEqual(layers[0.012]["semantic"], "marking")
        self.assertEqual(layers[0.012]["source_semantics"], ("marking", "road_border"))
        self.assertEqual(layers[0.1]["source_2d_id"], 3)
        lines[3].height = 0.012
        ((part, mesh),) = _parts(_world(road))
        self.assertEqual(part["semantic"], "curbstone")
        self.assertAlmostEqual(mesh.area, 4)

    def test_unresolved_layers_report_their_sources(self):
        for a, b in (("mud", "road"), ("parking", "bicycle_lane")):
            with self.subTest(a=a, b=b):
                shape = box(-1, -1, 1, 1)
                road = _map(areas={1: _area(shape, a), 2: _area(shape, b)})
                world = _world(road)
                ((info, mesh),) = _parts(world)
                self.assertEqual(info["semantic"], "unknown")
                self.assertEqual(mesh.area, 4)
                self.assertEqual(
                    world.metadata["tactics"]["map_conflicts"],
                    {info["instance_id"]: (("area", 1, a), ("area", 2, b))},
                )

    @support.requires_backends
    def test_both_sensors_identify_the_same_visible_patch(self):
        from tactics.backend import Open3DRaycaster

        pose = rotation_matrix(np.pi / 2, [0, 1, 0])
        pose[2, 3] = 2
        front = support.camera(support.open_renderer(self), 9, 9, 9, pose=pose)
        lidar = support.forward_lidar(Open3DRaycaster(), pose, sensor_id="row")
        lanes = {1: _area(box(-2, -2, 1, 1)), 2: _area(box(-1, -1, 2, 2))}
        lines = {3: _line("road_border"), 4: _line("line_thin")}
        for road, expected in ((_map(lanes), "road"), (_map(lanes, lines=lines), "marking")):
            shot = capture_frame(Scene(map_=road), {}, 0, {"front": front, "row": lidar})
            image, scan = shot.observations.values()
            key = scan.instance[0, 0]
            self.assertTrue(key.startswith("map/surface/"))
            self.assertEqual(image.instance_catalog[image.instance[4, 4]], key)
            self.assertEqual(scan.semantic[0, 0], expected)
            self.assertEqual(image.semantic[4, 4], semantic_index(expected))
            self.assertAlmostEqual(image.depth_m[4, 4], scan.ranges_m[0, 0], places=5)


@support.requires_scene
class FootprintIntegrationTests(unittest.TestCase):
    def test_local_footprint_and_radius_are_grounded(self):
        outline = Polygon([(0, 0), (1, 0), (3, 0), (3, 1), (1, 1), (1, 3), (0, 3)])
        car = SimpleNamespace(geometry=outline.exterior, height=2.0)
        mesh = participant_mesh(car)
        self.assertTrue(mesh.is_watertight)
        self.assertEqual(mesh.volume, 10.0)
        np.testing.assert_allclose(mesh.bounds, [[0, 0, 0], [3, 3, 2]])
        person = SimpleNamespace(geometry=0.3, height=1.7)
        cylinder = participant_mesh(person)
        np.testing.assert_allclose(cylinder.bounds, [[-0.3, -0.3, 0], [0.3, 0.3, 1.7]])

    @unittest.skipUnless(find_spec("tactics2d"), "requires Tactics2D")
    def test_recorded_vehicle_without_subtype_keeps_visual_height(self):
        from tactics2d.participant.element import Vehicle

        actor = Vehicle(7, type_=None, length=4, width=2)
        np.testing.assert_allclose(participant_mesh(actor).extents, (4, 2, 1.5))
        self.assertIsNone(actor.height)

    def test_unknown_dimensions_do_not_replace_zero(self):
        marker = SimpleNamespace(id_=4, type_="marker", height=2.0)
        np.testing.assert_allclose(participant_mesh(marker).extents, [1, 1, 2])
        truck = SimpleNamespace(id_=3, type_="truck", length=7, width=None, height=None)
        np.testing.assert_allclose(participant_mesh(truck).extents, [7, 1.9, 3])
        self.assertIsNone(truck.height)
        truck.height = 0
        with self.assertRaisesRegex(ValueError, "height.*3"):
            participant_mesh(truck)
