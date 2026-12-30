"""Shared visual asset templates."""

from .loader import CatalogEntry, load_glb
from .objects.binding import bind_dynamic
from .objects.vehicles import audit_vehicle
from .registry import AssetRegistry

__all__ = ["AssetRegistry", "CatalogEntry", "audit_vehicle", "bind_dynamic", "load_glb"]
