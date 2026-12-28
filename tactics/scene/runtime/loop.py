"""Drive one observation, policy decision and traffic commit per control period."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from numbers import Integral
from threading import current_thread
from time import perf_counter_ns, sleep
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any

from ..environment import Environment
from ..scene import Scene, StaticAssetPlacement, _timestamp
from .capture import Capture, _capture_frame, _references, _validate_sensors

if TYPE_CHECKING:
    import numpy as np

    from tactics.asset import AssetRegistry
    from tactics.inference import RgbEnhancer
    from tactics.sensor import Sensor


@dataclass(frozen=True, slots=True)
class ControlInput:
    """Measurements at one committed time, without access to native traffic histories."""

    timestamp_ms: int
    observations: Mapping[str, Any]
    enhanced_rgb: Mapping[str, np.ndarray]


@dataclass(frozen=True, slots=True)
class StepTiming:
    """Monotonic wall-clock marks in nanoseconds, independent of traffic time."""

    scheduled_ns: int
    started_ns: int
    captured_ns: int
    ready_ns: int
    decided_ns: int
    committed_ns: int
    period_ms: int

    @property
    def elapsed_ms(self) -> float:
        """Scheduled start to confirmed traffic commit, including any late start."""
        return (self.committed_ns - self.scheduled_ns) / 1e6

    @property
    def overrun_ms(self) -> float:
        """Milliseconds past the next deadline, zero for an on-time commit."""
        return max(0.0, self.elapsed_ms - self.period_ms)


@dataclass(frozen=True, slots=True)
class StepResult:
    """Inputs at t and the result of the one action applied to those inputs.

    capture and enhanced_rgb refer to the pre-action time. timestamp_ms is the
    successor's committed traffic time. env_observation is the native step output.
    """

    capture: Capture
    enhanced_rgb: Mapping[str, np.ndarray]
    action: Any
    timestamp_ms: int
    env_observation: Any
    reward: float
    terminated: bool
    truncated: bool
    info: Mapping[str, Any]
    timing: StepTiming


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _participants(manager):
    """Use only the manager's committed actors, never the source recording."""
    actors = manager.participants
    if isinstance(actors, Mapping):
        return actors
    if not isinstance(actors, Sequence) or isinstance(actors, (str, bytes)):
        raise TypeError("Expected scenario_manager.participants to be a mapping or sequence")
    by_id = {}
    for actor in actors:
        pid = actor.id_
        if pid in by_id:
            raise ValueError(f"Duplicate participant ID {pid!r} in scenario manager")
        by_id[pid] = actor
    return by_id


class ClosedLoop:
    """Schedule an executable Tactics2D environment and a caller-supplied policy.

    The caller owns the environment, sensors, assets and their backends. Construct,
    operate and close the loop on the rendering thread. reset() creates a fresh
    scene from the current scenario manager and new causal enhancers per camera.
    Omit period_ms to follow the manager's next millisecond interval, including
    nonuniform ScenarioEnv grids. An explicit period must match every step.
    Omit episode_id to use the native scenario ID when available.
    """

    def __init__(
        self,
        env: Any,
        *,
        sensors: Mapping[str, Sensor[Any]],
        period_ms: int | None = None,
        assets: AssetRegistry | None = None,
        placements: Sequence[StaticAssetPlacement] = (),
        episode_id: str | None = None,
        seed: int = 0,
        environment: Environment = Environment(),
        enhancers: Mapping[str, Callable[[], RgbEnhancer[np.ndarray]]] | None = None,
    ) -> None:
        if not callable(getattr(env, "reset", None)) or not callable(getattr(env, "step", None)):
            raise TypeError("Expected an executable environment with reset() and step(action)")
        _validate_sensors(sensors)
        if not isinstance(environment, Environment):
            raise TypeError("Expected an Environment")
        self._env = env
        self._environment = environment
        self._scene_args = dict(
            assets=assets, placements=tuple(placements), episode_id=episode_id, seed=seed
        )
        self._sensors = MappingProxyType(dict(sensors))
        self._factories = dict(enhancers or {})
        for name, factory in self._factories.items():
            if name not in sensors or not callable(factory):
                raise ValueError(f"Expected an enhancer factory for a configured camera: {name!r}")
        self._requested_period = (
            None if period_ms is None else _positive_int(period_ms, "period_ms")
        )
        self._last_period = None
        self._scene = None
        self._timestamp = None
        self._manager = None
        self._done = False
        self._closed = False
        self._busy = False
        self._owner = current_thread()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tactics-lidar")
        self._resources = ExitStack()
        self._references = {}
        self._models = {}

    @property
    def scene(self) -> Scene | None:
        """Current episode's scene. Its last capture can precede the traffic clock."""
        return self._scene

    @property
    def timestamp_ms(self) -> int | None:
        """Latest confirmed environment time in milliseconds, or None before reset."""
        return self._timestamp

    @property
    def period_ms(self) -> int | None:
        """Upcoming interval in milliseconds, or the last interval after termination."""
        if self._manager is None:
            return self._requested_period
        return self._last_period if self._done else self._step_interval()

    def _step_interval(self) -> int:
        interval = getattr(self._manager, "step_size", None)
        if interval is None:
            if self._requested_period is None:
                raise ValueError("Supply period_ms when the scenario manager has no step_size")
            return self._requested_period
        interval = _positive_int(interval, "scenario_manager.step_size")
        if self._requested_period is not None and interval != self._requested_period:
            raise ValueError("period_ms must match scenario_manager.step_size")
        return interval

    def _check_idle(self):
        if self._closed:
            raise RuntimeError("ClosedLoop is closed")
        if current_thread() is not self._owner:
            raise RuntimeError("Operate ClosedLoop on its owning thread")
        if self._busy:
            raise RuntimeError("ClosedLoop is already processing a step or reset")

    @contextmanager
    def _operation(self, *, reset=False):
        self._check_idle()
        if not reset and self._scene is None:
            raise RuntimeError("Call reset() before using the loop or after a failure")
        self._busy = True
        try:
            yield
        except BaseException:
            # step() may have mutated traffic before failing. Never retry a
            # possibly committed action or reuse partial model history.
            self._scene = self._manager = self._timestamp = None
            self._references.clear()
            self._models = {}
            self._resources.close()
            raise
        finally:
            self._busy = False

    def _scenario(self):
        return getattr(self._env, "unwrapped", self._env).scenario_manager

    def _check_clock(self, expected):
        manager = self._scenario()
        if manager is not self._manager or manager.map_ is not self._scene.map_:
            raise RuntimeError("Traffic scenario changed outside reset()")
        actual = _timestamp(manager.agent.current_state.frame)
        if actual != expected:
            raise RuntimeError(f"Expected traffic time {expected} ms, got {actual} ms")

    def reset(self, **kwargs: Any) -> tuple[Any, Mapping[str, Any]]:
        """Forward reset arguments and return the native (observation, info) pair."""
        from tactics.inference.online import _create_models

        with self._operation(reset=True):
            self._references.clear()
            self._resources.close()
            self._models = {}
            self._scene = self._manager = self._timestamp = None
            observation, info = self._env.reset(**kwargs)
            manager = self._scenario()
            self._manager = manager
            self._done = False
            self._last_period = self._step_interval()
            self._timestamp = _timestamp(manager.agent.current_state.frame)
            settings = self._scene_args.copy()
            if settings["episode_id"] is None:
                scenario_id = getattr(getattr(manager, "scenario", None), "id_", None)
                settings["episode_id"] = scenario_id if isinstance(scenario_id, str) else "default"
            self._scene = Scene(map_=manager.map_, **settings)
            self._models = _create_models(self._factories, self._resources)
            return observation, info

    def _capture(self):
        from tactics.sensor import CameraObservation, LidarScan

        self._check_clock(self._timestamp)
        shot = _capture_frame(
            self._scene,
            _participants(self._manager),
            self._timestamp,
            self._sensors,
            self._environment,
            executor=self._executor,
            references=self._references,
        )
        self._check_clock(self._timestamp)
        for name, result in shot.observations.items():
            if isinstance(result, (CameraObservation, LidarScan)) and (
                result.timestamp_ms != self._timestamp or result.sensor_id != name
            ):
                raise ValueError(f"Expected an observation for {name!r} at {self._timestamp} ms")
        return shot

    def capture(self) -> Capture:
        """Read the current raw sensors, including at a terminal state, without acting."""
        with self._operation():
            return self._capture()

    def step(self, policy: Callable[[ControlInput], Any]) -> StepResult:
        """Measure, decide and commit one action immediately without pacing."""
        return self._step(policy, perf_counter_ns())

    def _step(self, policy, scheduled):
        from tactics.inference.online import _enhance

        self._check_idle()
        if self._done:
            raise RuntimeError("Episode ended. Call reset() before another step")
        with self._operation():
            started = perf_counter_ns()
            # ScenarioReplay publishes the following interval (zero at the
            # terminal frame) as soon as the current action commits.
            period = self._step_interval()
            shot = self._capture()
            captured = perf_counter_ns()
            enhanced = _enhance(self._models, shot)
            ready = perf_counter_ns()
            action = policy(ControlInput(self._timestamp, shot.observations, enhanced))
            decided = perf_counter_ns()
            self._check_clock(self._timestamp)
            if self._step_interval() != period:
                raise RuntimeError("Traffic step_size changed during the decision")
            observation, reward, terminated, truncated, info = self._env.step(action)
            successor = self._timestamp + period
            self._check_clock(successor)
            self._last_period = period
            self._references = _references(shot)
            self._timestamp = successor
            self._done = bool(terminated or truncated)
            timing = StepTiming(
                scheduled, started, captured, ready, decided, perf_counter_ns(), period
            )
            return StepResult(
                shot,
                enhanced,
                action,
                successor,
                observation,
                reward,
                bool(terminated),
                bool(truncated),
                MappingProxyType(dict(info)),
                timing,
            )

    def run(self, policy: Callable[[ControlInput], Any], *, steps: int) -> Iterator[StepResult]:
        """Pace at most steps commits from one monotonic origin. Never skip a late step."""
        count = _positive_int(steps, "steps")
        self._check_idle()
        if self._scene is None:
            raise RuntimeError("Call reset() before running the loop")
        scene, stamp = self._scene, self._timestamp
        scheduled = perf_counter_ns()
        for _ in range(count):
            if self._scene is not scene or self._timestamp != stamp:
                raise RuntimeError("Loop advanced or reset outside this run")
            remaining = scheduled - perf_counter_ns()
            if remaining > 0:
                sleep(remaining / 1e9)
            result = self._step(policy, scheduled)
            yield result
            if result.terminated or result.truncated:
                return
            scheduled += result.timing.period_ms * 1_000_000
            stamp = result.timestamp_ms

    def close(self) -> None:
        """Release the worker and owned models, leaving the environment and sensors open."""
        if self._closed:
            return
        self._check_idle()
        self._closed = True
        self._executor.shutdown(wait=True)
        self._references.clear()
        self._scene = self._manager = self._timestamp = None
        self._models = {}
        self._resources.close()

    def __enter__(self) -> ClosedLoop:
        self._check_idle()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
