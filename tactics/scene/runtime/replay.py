"""Random access to recorded traffic on its original timestamp grid."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack
from numbers import Integral
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..environment import Environment
from ..scene import Scene, SceneFrame, StaticAssetPlacement, _timestamp
from . import build
from .capture import Capture, _capture_frame, _references, _validate_sensors
from .config import _check_stride, parse_config, read_config

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.scenario import Scenario

    from tactics.asset import AssetRegistry
    from tactics.sensor import Sensor


class Replay:
    """Bind a scene to a recording with strictly increasing source times in milliseconds.

    Native participants, maps and Python sensors are borrowed. Use a fresh Scene per
    recording. Iteration and random access never step the source or resample its grid.
    Use a context manager to release backends created from a run configuration.
    """

    def __init__(
        self,
        scene: Scene,
        participants: Mapping[int | str, ParticipantBase],
        timestamps_ms: Sequence[int],
        *,
        environment: Environment = Environment(),
        sensors: Mapping[str, Sensor[Any]] | None = None,
        every_n_frames: Mapping[str, int] | None = None,
    ) -> None:
        self.scene = scene
        self.scenario: Scenario | None = None
        self.participants = MappingProxyType(dict(participants))
        for pid, actor in self.participants.items():
            if (
                any(
                    isinstance(v, bool) or not isinstance(v, (Integral, str))
                    for v in (pid, actor.id_)
                )
                or pid != actor.id_
            ):
                raise ValueError(f"Invalid participant ID or mapping key {pid!r}")
        self.timestamps_ms = tuple(_timestamp(t) for t in timestamps_ms)
        if not self.timestamps_ms or any(
            a >= b for a, b in zip(self.timestamps_ms, self.timestamps_ms[1:])
        ):
            raise ValueError("timestamps_ms must be non-empty and strictly increasing")
        self._indices = {t: i for i, t in enumerate(self.timestamps_ms)}
        if not isinstance(environment, Environment):
            raise TypeError("Expected an Environment")
        self.environment = environment
        self.sensors = MappingProxyType(dict(sensors or {}))
        _validate_sensors(self.sensors)
        self.every_n_frames = MappingProxyType(dict(every_n_frames or {}))
        for name, stride in self.every_n_frames.items():
            if name not in self.sensors:
                raise ValueError(f"Invalid every_n_frames for sensor {name!r}")
            _check_stride(stride, f"every_n_frames[{name!r}]")
        self._resources = ExitStack()
        self._history = {}
        self._closed = False

    @classmethod
    def from_scenario(
        cls,
        scenario: Scenario | str | Path,
        *,
        assets: AssetRegistry | None = None,
        placements: Sequence[StaticAssetPlacement] = (),
        seed: int = 0,
        environment: Environment = Environment(),
        sensors: Mapping[str, Sensor[Any]] | None = None,
        every_n_frames: Mapping[str, int] | None = None,
    ) -> Replay:
        """Use a native Scenario or file, preserving its ID, map and absolute frame grid."""
        if isinstance(scenario, (str, Path)):
            scenario = build.load_scenario(Path(scenario))
        else:
            scenario.validate()
        scene = build.build_scene(scenario, assets=assets, placements=placements, seed=seed)
        return cls._from_recording(
            scenario,
            scene,
            environment=environment,
            sensors=sensors,
            every_n_frames=every_n_frames,
        )

    @classmethod
    def _from_recording(cls, scenario, scene, **capture):
        replay = cls(scene, scenario.participants, scenario.frames, **capture)
        replay.scenario = scenario
        return replay

    @classmethod
    def load(cls, path: str | Path) -> Replay:
        """Open a JSON run file or a standalone Tactics2D recording with default settings."""
        path = Path(path).resolve()
        if path.suffix in {".tactics", ".pt"}:
            return cls.from_scenario(path)

        try:
            return cls.from_config(read_config(path), base_dir=path.parent)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"{path}: {exc}") from exc
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc

    @classmethod
    def from_config(cls, config: Mapping[str, Any], *, base_dir: str | Path = ".") -> Replay:
        """Build from the same fields as a JSON run, relative to base_dir."""
        settings = parse_config(config, Path(base_dir).resolve())
        with ExitStack() as resources:
            scenario, scene, capture = build.build_run(settings, resources)
            replay = cls._from_recording(scenario, scene, **capture)
            replay._resources = resources.pop_all()
            return replay

    def _index(self, timestamp_ms: int) -> int:
        if self._closed:
            raise RuntimeError("Replay is closed")
        stamp = _timestamp(timestamp_ms)
        if stamp not in self._indices:
            raise ValueError(f"Timestamp {stamp} ms is outside the source frame grid")
        return self._indices[stamp]

    def sample(self, timestamp_ms: int, *, build_3d: bool = False) -> SceneFrame:
        """Sample one recorded instant without firing sensors."""
        self._index(timestamp_ms)
        return self.scene.update(
            self.participants, timestamp_ms, self.environment, build_3d=build_3d
        )

    def capture(self, timestamp_ms: int, *, build_3d: bool | None = None) -> Capture:
        """Capture all sensors due at this source index on a single shared frame.

        By default, build geometry only for sensors declaring requires_3d=True.
        Pass build_3d explicitly to override this for custom sensors.
        Motion uses only the preceding scheduled measurement of the same camera.
        A seek without that reference produces NaN motion, never an extra capture.
        """
        i = self._index(timestamp_ms)
        due = {
            name: sensor
            for name, sensor in self.sensors.items()
            if i % self.every_n_frames.get(name, 1) == 0
        }
        references = {}
        for name in due:
            stride = self.every_n_frames.get(name, 1)
            if i >= stride:
                expected = self.timestamps_ms[i - stride]
                for ref in self._history.get(name, ()):
                    if ref.timestamp_ms == expected:
                        references[name] = ref
                        break
        shot = _capture_frame(
            self.scene,
            self.participants,
            timestamp_ms,
            due,
            self.environment,
            build_3d=build_3d,
            references=references,
        )
        for name, ref in _references(shot).items():
            # Keep the reference used for this image so a repeated read is identical.
            self._history[name] = (ref, references[name]) if name in references else (ref,)
        return shot

    def __iter__(self) -> Iterator[Capture]:
        """Capture in source order. Each iteration starts at the first timestamp."""
        for stamp in self.timestamps_ms:
            yield self.capture(stamp)

    def __enter__(self) -> Replay:
        if self._closed:
            raise RuntimeError("Replay is closed")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Release only resources created for this run. Safe to repeat."""
        self._closed = True
        self._history.clear()
        self._resources.close()
