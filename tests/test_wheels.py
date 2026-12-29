"""Check wheel assembly, motion and clearance on synthetic vehicles."""

import unittest
from itertools import product
from math import atan, cos, hypot, nan, pi, sin
from types import SimpleNamespace

import numpy as np
import support
import trimesh
from trimesh.transformations import rotation_matrix, translation_matrix

from tactics.asset.objects.vehicle import audit_vehicle
from tactics.asset.objects.vehicle.motion import local_transforms, wheel_rotations
from tactics.asset.objects.vehicle.template import group_wheels, prepare_wheels
from tactics.scene.pose import _past_poses


def _wheel_parts():
    anchor = dict(name="front_left", center_m=[1, 0.8, 0.3], radius_m=0.3, width_m=0.2, steer=True)
    scene = trimesh.Scene()
    scene.graph.update(frame_to="body", translation=[1, 0, 0])
    scene.geometry["shared"] = trimesh.creation.box()
    for node in ("tyre", "rim", "brake"):
        part = dict(name=f"front_left_{node}", semantic="wheel" if node != "brake" else "vehicle")
        scene.graph.update(
            frame_from="body",
            frame_to=node,
            geometry="shared",
            translation=[0, 0.8, 0.3],
            metadata={"tactics": part},
        )
    return scene, anchor


class WheelTemplateUnitTests(unittest.TestCase):
    def test_only_rolling_parts_change_parent(self):
        scene, anchor = _wheel_parts()
        poses = {node: scene.graph[node][0] for node in scene.graph.nodes_geometry}
        limit = group_wheels(scene, [anchor], max_steer_deg=30)
        self.assertAlmostEqual(limit, pi / 6)
        parents = {node: parent for parent, node, _ in scene.graph.to_edgelist()}
        self.assertEqual(parents["brake"], "body")
        for node in ("tyre", "rim"):
            self.assertEqual(parents[node], "front_left")
            pose, geometry = scene.graph[node]
            self.assertEqual(geometry, "shared")
            np.testing.assert_allclose(pose, poses[node])

    def test_invalid_rig_leaves_graph_untouched(self):
        scene, anchor = _wheel_parts()
        before = scene.graph.to_edgelist()
        invalid = [[dict(anchor, radius_m=0)]]
        for name in ("front_left", "body", "front", "rear"):
            invalid.append([anchor, dict(anchor, name=name)])
        for anchors in invalid:
            with self.subTest(anchors=anchors), self.assertRaisesRegex(ValueError, "anchor"):
                group_wheels(scene, anchors, max_steer_deg=30)
            self.assertEqual(scene.graph.to_edgelist(), before)
        for value in (-1, nan):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "steering limit"):
                group_wheels(scene, [anchor], max_steer_deg=value)
            self.assertEqual(scene.graph.to_edgelist(), before)

    def test_only_a_small_detached_panel_moves_to_the_body(self):
        tyre = trimesh.creation.cylinder(radius=0.3, height=0.2, sections=16)
        tyre.apply_transform(rotation_matrix(pi / 2, [1, 0, 0]))
        vertices = np.vstack((tyre.vertices, [[0.6, 0, 0], [0.6, 0.1, 0], [0.6, 0, 0.1]]))
        faces = np.vstack((tyre.faces, np.arange(3) + len(tyre.vertices)))
        mesh = trimesh.Trimesh(vertices, faces, process=False)
        mesh.visual = trimesh.visual.TextureVisuals(uv=vertices[:, :2])
        source = support.car_template(tyre=mesh)
        before = source.graph.to_edgelist()
        fixed = prepare_wheels(source)
        self.assertEqual(source.graph.to_edgelist(), before)
        self.assertIs(source.geometry["rubber"], mesh)
        parts = {
            edge["metadata"]["tactics"]["semantic"]: (parent, name)
            for parent, name, edge in fixed.graph.to_edgelist()
            if "geometry" in edge and name != "body"
        }
        self.assertEqual(parts["wheel"][0], "hub")
        self.assertEqual(parts["vehicle"][0], "world")
        pose, key = fixed.graph[parts["vehicle"][1]]
        panel = fixed.geometry[key]
        rolling = fixed.geometry[fixed.graph[parts["wheel"][1]][1]]
        self.assertEqual(len(panel.faces) + len(rolling.faces), len(faces))
        self.assertIs(panel.visual.material, mesh.visual.material)
        np.testing.assert_array_equal(panel.visual.uv, vertices[-3:, :2])
        np.testing.assert_allclose(
            trimesh.transform_points(panel.vertices, pose), vertices[-3:] + [1, 0.8, 0.3]
        )
        # An undersized hub must not cause most of a tyre to detach.
        source.graph.update(
            frame_to="hub",
            translation=[1, 0.8, 0.2],
            metadata={"tactics": {"radius_m": 0.2, "steer": False}},
        )
        self.assertIs(prepare_wheels(source), source)


def _rig(limit_rad):
    scene = trimesh.Scene(metadata={"tactics": {"maximum_steering_rad": limit_rad}})
    for axle, x in (("front", 1.2), ("rear", -1.2)):
        for side, y in (("left", 0.68), ("right", -0.68)):
            scene.graph.update(
                frame_to=f"{axle}_{side}",
                translation=[x, y, 0.32],
                metadata={"tactics": dict(radius_m=0.32, width_m=0.2, steer=x > 0)},
            )
    return scene


class WheelMotionUnitTests(unittest.TestCase):
    def setUp(self):
        self.template = _rig(0.6)

    def test_scaled_radius_and_reverse(self):
        # A radius alone does not make the beacon a fifth wheel.
        self.template.graph.update(frame_to="beacon", metadata={"tactics": {"radius_m": 0.1}})
        poses = [(4, y, pi / 2) for y in (0, 1.1, 0.9, -0.1)]
        rotations = wheel_rotations(poses, self.template, scale=(1, 1, 1.2))
        self.assertEqual(set(rotations), {"front_left", "front_right", "rear_left", "rear_right"})
        angle = -0.1 / (0.32 * 1.2)
        for matrix in rotations.values():
            np.testing.assert_allclose(matrix[:, 3], [0, 0, 0, 1])
            np.testing.assert_allclose(matrix[:3, 2], [sin(angle), 0, cos(angle)], atol=1e-12)

    def test_steering_and_roll_across_wrapped_turns(self):
        # The scaled origin is 1.5 m ahead of the rear axle. The heading wraps at ±π.
        scale = (1.25, 1, 1)
        for radius, direction in product((-8, 8), (-1, 1)):
            with self.subTest(radius=radius, direction=direction):
                turn = np.sign(radius) * direction * 0.4
                theta = pi + np.linspace(-turn / 2, turn / 2, 5)
                poses = zip(
                    radius * np.sin(theta) + 1.5 * np.cos(theta),
                    -radius * np.cos(theta) + 1.5 * np.sin(theta),
                    (theta + pi) % (2 * pi) - pi,
                )
                hubs = local_transforms(self.template, scale, poses)
                for name, transform in hubs.items():
                    centre = self.template.graph[name][0][:3, 3] * scale
                    np.testing.assert_allclose(transform[:3, 3], centre)
                    x, y, _ = centre
                    steer = atan((x + 1.5) / (radius - y))
                    roll = direction * 0.4 * hypot(x + 1.5, radius - y) / 0.32
                    # The top of each tyre rolls along its own steered heading.
                    np.testing.assert_allclose(
                        transform[:3, 2],
                        [sin(roll) * cos(steer), sin(roll) * sin(steer), cos(roll)],
                        atol=1e-12,
                    )

    def test_steering_holds_through_stop_and_reversal(self):
        self.template.metadata["tactics"]["maximum_steering_rad"] = 0.1
        start, end = (0, 0, 0), (1, 0, 0.2)
        poses = [start, end]
        forward = wheel_rotations(poses, self.template)
        stopped = wheel_rotations([*poses, end], self.template)
        back = wheel_rotations([*poses, end, start], self.template)
        for name in forward:
            steer = 0.1 if name.startswith("f") else 0
            self.assertAlmostEqual(forward[name][0, 1], -sin(steer))
            np.testing.assert_allclose(stopped[name], forward[name])
            self.assertAlmostEqual(back[name][0, 1], -sin(steer))
            self.assertAlmostEqual(back[name][2, 0], 0)

    def test_stationary_tracking_jitter_does_not_steer(self):
        poses = []
        for x in (0, 0.003, -0.006, 0.004, 0):
            poses.append((x, x * 0.2, x * 0.3))
            for rotation in wheel_rotations(poses, self.template).values():
                np.testing.assert_array_equal(rotation[:3, 1], [0, 1, 0])
                self.assertLess(abs(0.32 * rotation[0, 2]), 0.01)

    def test_missing_history_and_heading(self):
        # A stopped sample without a heading interrupts history. A later
        # measurement can supply a velocity or an explicit yaw, even in reverse.
        states = [
            SimpleNamespace(frame=0, location=(0, 0), heading=0),
            SimpleNamespace(location=(0, 1), heading=None, vx=0, vy=0),
            SimpleNamespace(location=(0, 2), heading=None, velocity=(0, 1)),
            SimpleNamespace(frame=3, location=(-1, 2), heading=0, velocity=(-1, 0)),
            SimpleNamespace(location=(-2, 2), heading=0),
        ]
        actor = support.recorded_participant(1, dict(enumerate(states)))
        self.assertEqual(list(_past_poses(actor, states[0])), [(0, 0, 0)])
        self.assertEqual(list(_past_poses(actor, states[3])), [(0, 2, pi / 2), (-1, 2, 0)])
        missing = _past_poses(SimpleNamespace(), states[3])
        np.testing.assert_array_equal(
            wheel_rotations(missing, self.template)["front_left"], np.eye(4)
        )
        self.assertEqual(wheel_rotations(_past_poses(actor, states[3]), trimesh.Scene()), {})


def _vehicle(*, missing=None, rim_width=0.08):
    scene = _rig(0.2)
    hubs = list(scene.graph.nodes)
    scene.metadata["tactics"]["dimensions_m"] = [4, 1.8, 1.35]
    scene.add_geometry(
        trimesh.creation.box([4, 1.8, 0.6]),
        node_name="body",
        transform=translation_matrix([0, 0, 1.05]),
    )
    scene.geometry["tyre"] = trimesh.creation.cylinder(radius=0.32, height=0.2, sections=160)
    scene.geometry["rim"] = trimesh.creation.cylinder(radius=0.24, height=rim_width, sections=160)
    for hub in hubs:
        if hub == scene.graph.base_frame:
            continue
        for role in ("tyre", "rim"):
            key = f"{hub}_{role}"
            if key == missing:
                continue
            scene.graph.update(
                frame_to=key,
                frame_from=hub,
                geometry=role,
                matrix=rotation_matrix(pi / 2, [1, 0, 0]),
                metadata={"tactics": dict(part_id=key, semantic="wheel", material_role=role)},
            )
    return scene


class VehicleAuditUnitTests(unittest.TestCase):
    def test_scaled_trial_preserves_template_and_checks_all_wheels(self):
        scene = _vehicle()
        edges = scene.graph.to_edgelist()
        scale = (1.03, 0.97, 1.05)
        # Tight turns in both directions take the front wheels to their limits.
        poses = [local_transforms(scene, scale, [(0, 0, 0), (1, 0, yaw)]) for yaw in (-0.5, 0, 0.5)]
        report = audit_vehicle(scene, scale=scale, hub_transforms=poses)
        self.assertEqual(scene.graph.to_edgelist(), edges)
        self.assertEqual(report.fixed_parts, ("body",))
        self.assertEqual(report.samples, len(poses))
        self.assertEqual(len(report.wheels), 4)
        for wheel in report.wheels:
            self.assertLess(wheel.hub_drift_m, 1e-10)
            self.assertGreaterEqual(wheel.min_contact_z_m, -1e-6)
            self.assertLess(wheel.max_contact_z_m, 0.0001)
            self.assertGreater(wheel.sweep_lower_bound_m, 0)
            self.assertGreater(wheel.box_margin_m, 0)
            self.assertGreaterEqual(wheel.sampled_box_margin_m + 1e-10, wheel.box_margin_m)
            self.assertAlmostEqual(wheel.max_abs_steer_rad, wheel.limit_rad)
            self.assertCountEqual(wheel.parts, [wheel.hub + "_tyre", wheel.hub + "_rim"])

    def test_steering_brings_wide_rim_into_panel_interior(self):
        # The panel vertices are all clear. Only the wider rim sweeps into its interior.
        scene = _vehicle(rim_width=0.28)
        vertices = [[-1, 0.17, -1], [1, 0.17, -1], [0, 0.17, 1]]
        scene.add_geometry(
            trimesh.Trimesh(vertices, [[0, 1, 2]], process=False),
            node_name="panel",
            transform=scene.graph["front_left"][0],
        )
        report = audit_vehicle(scene)
        wheel = report.wheels[0]
        self.assertEqual(wheel.limiting_fixed_part, "panel")
        self.assertAlmostEqual(wheel.straight_lower_bound_m, 0.03)
        self.assertLess(wheel.sweep_lower_bound_m, 0)
        self.assertEqual(wheel.max_abs_steer_rad, 0)
        self.assertAlmostEqual(wheel.limit_rad, 0.2)
        self.assertLess(report.fixed_box_margin_m, 0)
        self.assertEqual(report.limiting_fixed_part, "panel")

    def test_drift_and_box_exit_are_measured_without_snapping_the_hub(self):
        scene = _vehicle()
        pose = local_transforms(scene, (1, 1, 1), [])
        pose["front_left"][1, 3] += 0.24
        wheel = audit_vehicle(scene, hub_transforms=[pose]).wheels[0]
        self.assertAlmostEqual(wheel.hub_drift_m, 0.24)
        self.assertLess(wheel.sampled_box_margin_m, 0)
        self.assertLessEqual(wheel.box_margin_m, wheel.sampled_box_margin_m)
        self.assertAlmostEqual(pose["front_left"][1, 3], 0.92)

    def test_missing_tyre_wrong_attachment_and_duplicate_identity(self):
        with self.assertRaisesRegex(ValueError, "Missing tyre"):
            audit_vehicle(_vehicle(missing="front_left_tyre"))
        for changes, reason in (
            (dict(semantic="vehicle"), "membership"),
            (dict(part_id="body"), "duplicate"),
        ):
            scene = _vehicle()
            edge = scene.graph.transforms.edge_data["front_left", "front_left_rim"]
            edge["metadata"]["tactics"].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                audit_vehicle(scene)

    def test_invalid_motion_and_missing_samples(self):
        scene = _vehicle()
        for samples in ([], [{}]):
            with self.subTest(samples=samples), self.assertRaisesRegex(ValueError, "every wheel"):
                audit_vehicle(scene, hub_transforms=samples)
        for matrix in (
            np.eye(3),
            np.diag([-1, 1, 1, 1]),
            rotation_matrix(0.1, [0, 0, 1]),
            np.diag([np.nan, 1, 1, 1]),
        ):
            pose = local_transforms(scene, (1, 1, 1), [])
            pose["rear_left"] = matrix
            with self.subTest(matrix=matrix), self.assertRaisesRegex(ValueError, "rear_left"):
                audit_vehicle(scene, hub_transforms=[pose])
        for scale in ((1, 1), (0, 1, 1), (1, np.inf, 1)):
            with self.subTest(scale=scale), self.assertRaisesRegex(ValueError, "scale"):
                audit_vehicle(scene, scale=scale)

    def test_requires_an_explicit_limit_and_direct_wheel_parts(self):
        scene = _vehicle()
        del scene.metadata["tactics"]["maximum_steering_rad"]
        with self.assertRaisesRegex(ValueError, "steering limit"):
            audit_vehicle(scene)
        scene.metadata["tactics"]["maximum_steering_rad"] = 0.0
        self.assertEqual(audit_vehicle(scene).wheels[0].limit_rad, 0)
        scene.graph.update(frame_from="front_left", frame_to="intermediate")
        with self.assertRaisesRegex(ValueError, "direct wheel"):
            audit_vehicle(scene)
