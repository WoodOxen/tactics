"""Episode-local causal RGB processing for interactive sensors."""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

import numpy as np


def _check_model(name, model):
    if getattr(model, "temporal_scope", None) != "causal":
        raise ValueError(f"Camera {name!r} requires a causal RGB enhancer")
    if not callable(getattr(model, "enhance", None)):
        raise TypeError(f"Enhancer for {name!r} must implement enhance(image, scene)")


def _create_models(factories, resources):
    models = {}
    for name, factory in factories.items():
        model = factory()
        if any(model is other for other in models.values()):
            raise ValueError("Each camera requires its own enhancer instance")
        if callable(getattr(model, "close", None)):
            resources.callback(model.close)
        _check_model(name, model)
        models[name] = model
    return models


def _enhance(models, shot):
    """Keep the original pixels and any previously published model outputs intact."""
    if not models:
        return MappingProxyType({})
    from tactics.sensors import CameraObservation

    # A recorded participant or map can expose samples beyond the current time.
    # Plugins receive the committed geometry, bindings and weather only.
    frame = replace(shot.frame, participant_states=(), map_=None)
    images = {}
    for name, model in models.items():
        _check_model(name, model)
        image = shot.observations[name]
        if not isinstance(image, CameraObservation):
            raise TypeError(f"Enhancement requires a camera observation for {name!r}")
        result = model.enhance(image.rgb.copy(), frame)
        if (
            not isinstance(result, np.ndarray)
            or result.dtype != np.uint8
            or result.shape != image.rgb.shape
        ):
            raise ValueError(
                f"Enhancer for {name!r} must return uint8 RGB at the original resolution"
            )
        pixels = result.copy()
        pixels.setflags(write=False)
        images[name] = pixels
    return MappingProxyType(images)
