"""Portable observation files, integrity checks and source identity."""

import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import support
import trimesh
from PIL import Image
from trimesh.transformations import translation_matrix
from trimesh.visual.material import PBRMaterial

from tactics.asset import AssetRegistry
from tactics.backend import RayHits, RayPart, RenderView
from tactics.scene import (
    Capture,
    Environment,
    Replay,
    Scene,
    StaticAssetPlacement,
    capture_frame,
    participant_node,
    read_captures,
    write_captures,
)
from tactics.scene.runtime.provenance import _digest
from tactics.sensor import CameraObservation, Lidar


def _capture(stamp=125):
    frame = Scene().update({}, stamp)
    view = RenderView(2, 1, 4.5, 5.5, 0.8, 0.4, np.eye(4), 0.05, 300.0)
    image = CameraObservation(
        np.array([[[0, 100, 255], [3, 5, 7]]], dtype=np.uint8),
        np.array([[np.inf, 123.00000000001]], dtype=np.float64),
        "../车顶",
        stamp,
        view,
    )
    return Capture(frame, {image.sensor_id: image})


class ObservationOutputUnitTests(unittest.TestCase):
    def setUp(self):
        self.path = support.temporary_directory(self) / "run"

    def test_portable_rgb_depth_round_trip_with_nonmonotonic_source_times(self):
        stamps = [125, -2, 125]
        shots = [_capture(t) for t in stamps]
        write_captures(self.path, shots)
        moved = self.path.rename(self.path.with_name("moved"))
        records = list(read_captures(moved))
        self.assertEqual([r.timestamp_ms for r in records], stamps)
        record = records[0]
        image = record.observations["../车顶"]
        support.assert_channels_equal(self, image, shots[0].observations["../车顶"])
        for name in ("normals", "semantic", "instance", "motion_px", "motion_from_ms"):
            self.assertIsNone(getattr(image, name), name)
        self.assertEqual(image.view.near_m, 0.05)
        self.assertEqual(image.view.cy_px, 0.4)
        self.assertIsNone(record.calibration[image.sensor_id]["pose"])
        with self.assertRaises(TypeError):
            record.observations["x"] = image
        with self.assertRaises(TypeError):
            record.calibration[image.sensor_id]["fx_px"] = 0

    def test_bad_inputs_never_publish_a_partial_run(self):
        shot = _capture()
        image = next(iter(shot.observations.values()))
        for case, invalid, error in (
            ("empty", [], ValueError),
            ("id", [shot, Capture(shot.frame, {"wrong": image})], ValueError),
            ("time", [replace(shot, frame=Scene().update({}, 200))], ValueError),
            ("type", [Capture(shot.frame, {"unsupported": object()})], TypeError),
            ("calibration", [replace(shot, calibration={image.sensor_id: {}})], ValueError),
        ):
            with self.subTest(case=case):
                with self.assertRaises(error):
                    write_captures(self.path, invalid)
                self.assertFalse(self.path.exists())

        def _stream():
            yield shot
            raise RuntimeError("source stopped")

        with self.assertRaisesRegex(RuntimeError, "source stopped"):
            write_captures(self.path, _stream())
        with patch("numpy.savez_compressed", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                write_captures(self.path, shot)
        self.assertEqual(list(self.path.parent.iterdir()), [])
        write_captures(self.path, shot)
        with self.assertRaises(FileExistsError):
            write_captures(self.path, _capture(500))
        self.assertEqual(next(read_captures(self.path)).timestamp_ms, 125)

    def test_manifest_format_truncation_and_reordering(self):
        write_captures(self.path, [_capture(), _capture(130)])
        path = self.path / "manifest.json"
        manifest = json.loads(path.read_bytes())
        self.assertEqual(manifest["format"], "tactics.observations.v2")
        frames = manifest["frames"]
        for invalid, reason in (
            (dict(manifest, format="tactics.observations.v1"), "Unsupported observation format"),
            (dict(manifest, frames=frames[:1]), "checksum"),
            (dict(manifest, frames=frames[::-1], frames_sha256=_digest(frames[::-1])), "order"),
        ):
            path.write_text(json.dumps(invalid))
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                list(read_captures(self.path))
        path.write_text('{"format": 1, "format": 2}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            list(read_captures(self.path))

    def test_missing_and_corrupt_files_fail_when_their_frame_is_read(self):
        write_captures(self.path, [_capture(), _capture(130)])
        for suffix in ("json", "npz"):
            path = self.path / f"frame_000001.{suffix}"
            saved = path.read_bytes()
            path.unlink()
            records = read_captures(self.path)
            self.assertEqual(next(records).timestamp_ms, 125)
            with self.assertRaises(FileNotFoundError):
                next(records)
            path.write_bytes(saved[:-1])
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                list(read_captures(self.path))
            path.write_bytes(saved)

    def _assert_invalid_content(self, changed, key, reason):
        # Refresh both file and manifest checksums to reach the schema checks.
        path = self.path / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["frames"][0][key] = hashlib.sha256(changed.read_bytes()).hexdigest()
        manifest["frames_sha256"] = _digest(manifest["frames"])
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, reason):
            list(read_captures(self.path))

    def test_reject_pickle_and_mismatched_channels(self):
        write_captures(self.path, _capture())
        archive = self.path / "frame_000000.npz"
        for rgb, reason in (
            (np.empty((1, 2, 3), object), "allow_pickle"),
            (np.zeros((1, 3, 3), np.uint8), "Channel metadata"),
        ):
            np.savez(archive, s0_rgb=rgb, s0_depth_m=np.ones((1, 2)))
            with self.subTest(reason=reason):
                self._assert_invalid_content(archive, "data_sha256", reason)

    def test_reject_inconsistent_metadata(self):
        write_captures(self.path, _capture())
        metadata = self.path / "frame_000000.json"
        record = json.loads(metadata.read_bytes())
        sensor = record["sensors"][0]
        pose = np.eye(4).tolist()
        pose[0][3] = 3.0
        moved = dict(sensor, calibration=dict(sensor["calibration"], pose=pose))
        for invalid, reason in (
            (dict(record, sensors={}), "sensors"),
            (dict(record, sensors=[sensor, sensor]), "Duplicate"),
            (dict(record, sensors=[moved]), "mount"),
            (dict(record, provenance={}), "provenance"),
        ):
            metadata.write_text(json.dumps(invalid))
            with self.subTest(reason=reason):
                self._assert_invalid_content(metadata, "metadata_sha256", reason)


@support.requires_scene
class ObservationWorkflowIntegrationTests(unittest.TestCase):
    def test_replay_preserves_cadence_moving_mounts_and_scan_labels(self):
        def _render(frame, view):
            return support.render_result(
                view.width, view.height, rgb=int(view.pose[0, 3]), depth_m=2
            )

        def _trace(world, origins, directions, limit):
            return RayHits(
                np.array([[2.0, 0.1, np.inf]]),
                -directions,
                np.array([[0, 0, 1]]),
                (RayPart("车/8", "前轮", "vehicle"), RayPart()),
            )

        ego = support.vehicle(8, lambda t: (t / 50, 0))
        mount = dict(parent_node=participant_node(8), pose=translation_matrix([1, 0, 2]))
        front = support.camera(SimpleNamespace(render=_render), 2, 1, 4, **mount)
        roof = Lidar(
            sensor_id="roof",
            backend=SimpleNamespace(trace=_trace),
            azimuth_rad=[0, 0.2, 0.4],
            elevation_rad=[0],
            seed=27,
            intensity_noise_std=0.01,
            **mount,
        )
        rig = {
            "roof": roof,
            "front": front,
            "close": replace(front, sensor_id="close", fx_px=8, fy_px=5, cx_px=0.8),
        }
        stamps = (100, 150, 200, 250)
        weather = Environment(fog_extinction_per_m=0.02)
        with Replay(
            Scene(),
            {8: ego},
            stamps,
            environment=weather,
            sensors=rig,
            every_n_frames={"roof": 3, "front": 2, "close": 2},
        ) as replay:
            shots = list(replay)
        records = support.round_trip(shots)
        self.assertEqual([r.timestamp_ms for r in records], list(stamps))
        self.assertEqual(
            [list(record.observations) for record in records],
            [list(rig), [], ["front", "close"], ["roof"]],
        )
        for shot, record in zip(shots, records, strict=True):
            self.assertEqual(record.environment, weather)
            expected = translation_matrix([1 + record.timestamp_ms / 50, 0, 2])
            for name, saved in record.observations.items():
                with self.subTest(timestamp_ms=record.timestamp_ms, sensor=name):
                    self.assertEqual(saved.timestamp_ms, record.timestamp_ms)
                    self.assertEqual(saved.sensor_id, name)
                    spec = record.calibration[name]
                    self.assertEqual(spec["parent_node"], mount["parent_node"])
                    np.testing.assert_array_equal(spec["pose"], mount["pose"])
                    np.testing.assert_array_equal(spec["world_pose"], expected)
                    support.assert_channels_equal(self, saved, shot.observations[name])
                    if name == "roof":
                        self.assertEqual(spec["seed"], roof.seed)
                        np.testing.assert_array_equal(spec["azimuth_rad"], roof.azimuth_rad)
                        np.testing.assert_array_equal(spec["elevation_rad"], roof.elevation_rad)
                        self.assertEqual(saved.part_id.tolist(), [["前轮", "", ""]])
                    else:
                        np.testing.assert_array_equal(saved.view.pose, expected)
                        self.assertEqual(saved.view.fx_px, rig[name].fx_px)
                        self.assertEqual(saved.view.cx_px, rig[name].cx_px)


def _provenance(shot):
    (saved,) = support.round_trip(shot)
    return saved.provenance


class ProvenanceUnitTests(unittest.TestCase):
    def test_retained_values_and_typed_ids_are_independent_of_live_objects(self):
        state = SimpleNamespace(frame=20, location=np.array([1.0, 2.0]), heading=0, vx=5, vy=0)
        actors = {
            pid: support.recorded_participant(pid, {20: state})
            for pid in (np.int64(8), np.str_("8"))
        }
        source = SimpleNamespace(resolve=lambda _, actor, seed: "box" if actor.id_ == 8 else None)
        scene = Scene(source, map_=SimpleNamespace(name="road"), episode_id="sample", seed=9)
        shot = capture_frame(scene, actors, 20, {})
        original = _provenance(shot)
        self.assertEqual((original["episode_id"], original["seed"]), ("sample", 9))
        self.assertEqual(
            original["participants"],
            ({"id": 8, "asset_key": "box"}, {"id": "8", "asset_key": None}),
        )
        state.vx = 0
        stopped = _provenance(capture_frame(scene, actors, 20, {}))
        self.assertNotEqual(original["world_sha256"], stopped["world_sha256"])
        self.assertEqual(original["assets_sha256"], stopped["assets_sha256"])
        state.location[0] = 3
        self.assertNotEqual(
            stopped["world_sha256"],
            _provenance(capture_frame(scene, actors, 20, {}))["world_sha256"],
        )
        scene.map_.name = "replaced"
        actors["8"].id_ = 100
        self.assertEqual(_provenance(shot), original)

    def test_unknown_episode_and_environment_are_distinct(self):
        frame = Scene().update({}, 20)
        clear = _provenance(Capture(frame, {}))
        self.assertIsNone(clear["episode_id"])
        self.assertIsNone(clear["seed"])
        air = Environment(fog_extinction_per_m=np.float32(0.1))
        fog = _provenance(Capture(replace(frame, environment=air), {}))
        self.assertNotEqual(clear["environment_sha256"], fog["environment_sha256"])
        self.assertEqual(clear["world_sha256"], fog["world_sha256"])
        self.assertEqual(clear["assets_sha256"], fog["assets_sha256"])


class ProvenanceIntegrationTests(unittest.TestCase):
    @support.requires_placements
    def test_texture_identity_survives_moves_seeks_and_unrelated_assets(self):
        path = support.temporary_directory(self) / "model.glb"
        mesh = trimesh.creation.box()
        material = PBRMaterial(baseColorTexture=Image.new("RGB", (2, 2), "red"))
        mesh.visual = trimesh.visual.TextureVisuals(
            uv=np.zeros((len(mesh.vertices), 2)), material=material
        )
        mesh.export(path)

        def _capture(path, preload=False):
            registry = AssetRegistry()
            if preload:
                registry.register_glb("unused", path)
            registry.register_glb("box", path)
            scene = Scene(registry, placements=[StaticAssetPlacement("one", "box", (4, 0))])
            shot = capture_frame(scene, {}, 20, {}, build_3d=True)
            capture_frame(scene, {}, 40, {}, build_3d=True)
            original = _provenance(shot)
            self.assertEqual(original, _provenance(capture_frame(scene, {}, 20, {}, build_3d=True)))
            return original

        red = _capture(path)
        moved = path.rename(path.with_name("relocated.glb"))
        self.assertEqual(red, _capture(moved, preload=True))
        material.baseColorTexture = Image.new("RGB", (2, 2), "blue")
        mesh.export(moved)
        blue = _capture(moved)
        self.assertEqual(red["world_sha256"], blue["world_sha256"])
        self.assertNotEqual(red["assets_sha256"], blue["assets_sha256"])
        self.assertEqual(red["assets"][0]["asset_key"], "box")
        self.assertEqual(red["assets"][0]["lod"], 0)

    @support.requires_scene
    def test_world_uses_actual_surfaces_even_when_map_names_match(self):
        from shapely import Polygon

        def _road(length):
            lane = SimpleNamespace(
                geometry=Polygon([(0, 0), (length, 0), (length, 1), (0, 1)]), subtype="road"
            )
            road = SimpleNamespace(name="road", lanes={1: lane}, areas={}, roadlines={})
            return _provenance(capture_frame(Scene(map_=road), {}, 20, {}, build_3d=True))

        self.assertNotEqual(_road(5)["world_sha256"], _road(6)["world_sha256"])
