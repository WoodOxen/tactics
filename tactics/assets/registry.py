"""Index and cache shared visual templates independently of the object type."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from numbers import Integral
from pathlib import Path
from typing import TYPE_CHECKING, Any

import trimesh
from PIL import Image

from .loader import CatalogEntry, load_glb, load_lod, load_pack, read_catalog, read_lods
from .material import _palette
from .objects.binding import CatalogBindings, prepare_template

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase


class AssetRegistry:
    """Share one read-only Trimesh scene per asset key and detail level.

    Start empty for static GLBs or supply a catalog of admitted packs. Indexing
    a catalog reads manifests and admission reports. GLBs and PNGs load on first
    use. Bindings map (episode ID, native participant ID) to dynamic catalog keys.
    Set auto_bind=False to use only explicit assignments and static placements.
    max_scale_error optionally bounds the relative error on each measured axis
    for vehicles and riders, and on height alone for pedestrians.
    tint_palette optionally supplies 8-bit sRGB colors for instance_tint materials.
    Construct a new registry when switching catalogs or updating a manifest.
    """

    def __init__(
        self,
        catalog_path: str | Path | None = None,
        *,
        bindings: Mapping[tuple[str, Any], str] | None = None,
        auto_bind: bool = True,
        max_scale_error: float | None = None,
        tint_palette: Sequence[Sequence[int]] = (),
    ) -> None:
        self._tint_palette = _palette(tint_palette)
        self._scenes: dict[tuple[str, int], trimesh.Scene] = {}
        self._lods: dict[str, dict[int, tuple[Path, dict]]] = {}
        self._images: dict[str, Image.Image] = {}
        self._entries = read_catalog(catalog_path) if catalog_path is not None else {}
        self._bindings = CatalogBindings(
            self._entries, bindings, auto_bind=auto_bind, max_scale_error=max_scale_error
        )

    def __contains__(self, key: str) -> bool:
        """Check a placement reference without loading catalog meshes or textures."""
        return key in self._entries or (key, 0) in self._scenes

    @property
    def tint_palette(self) -> tuple[tuple[int, int, int], ...]:
        """Return the immutable scene palette in 8-bit sRGB order."""
        return self._tint_palette

    @property
    def catalog(self) -> dict[str, CatalogEntry]:
        """Return a detached copy of the indexed packs, excluding standalone GLBs.

        Each entry holds the resolved directory, manifest, checked admission report
        and revision from registry construction. No asset files are opened here.
        """
        return deepcopy(self._entries)

    def _publish(
        self, template: trimesh.Scene, path: Path, entry: CatalogEntry | None = None
    ) -> None:
        info = template.metadata["tactics"]
        key = info["key"]
        levels = read_lods(path, info["source_sha256"], entry)
        info["available_lods"] = (0, *sorted(levels))
        self._lods[key] = levels
        self._scenes[key, 0] = template

    def register_glb(
        self,
        key: str,
        path: str | Path,
        *,
        up_axis: str = "Y",
        metres_per_unit: float = 1.0,
    ) -> trimesh.Scene:
        """Register a static GLB by name and return its shared, ground-centred template.

        GLB defaults to +Y up and metres. Use up_axis="Z" for Z-up files.
        Static imports cannot replace a catalog entry or opt into automatic assignment.
        """
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Expected a non-empty asset key")
        if key in self:
            raise ValueError(f"Asset already registered: {key}")
        scene = load_glb(path, up_axis=up_axis, metres_per_unit=metres_per_unit)
        scene.metadata["tactics"]["key"] = key
        self._publish(scene, Path(path))
        return scene

    def resolve(self, episode_id: str, participant: ParticipantBase, seed: int) -> str | None:
        """Resolve explicit bindings first, then eligible templates for this participant."""
        return self._bindings.resolve(episode_id, participant, seed)

    def load(self, key: str, *, lod: int = 0) -> trimesh.Scene:
        """Return a shared template in local metres. Keep instance poses outside this graph.

        Read template metadata from scene.metadata["tactics"]. Each part's incoming
        edge holds its ID, semantic and material role under metadata["tactics"].
        Object-specific part frames are prepared once, before publication. The
        default level 0 is the original model. Request an exact level listed
        under available_lods. Unknown levels raise KeyError and invalid files
        raise on first use.
        """
        if isinstance(lod, bool) or not isinstance(lod, Integral) or lod < 0:
            raise ValueError("Expected a non-negative integer detail level")
        if (key, 0) not in self._scenes:
            entry = self._entries[key]
            template = load_pack(key, entry, self._images)
            prepare_template(template, entry)
            self._publish(template, entry.directory / entry.manifest["geometry"]["path"], entry)
        base = self._scenes[key, 0]
        if (key, lod) not in self._scenes:
            if lod not in self._lods[key]:
                raise KeyError(f"No LOD {lod} for {key}")
            directory, record = self._lods[key][lod]
            self._scenes[key, lod] = load_lod(base, int(lod), directory, record)
        return self._scenes[key, lod]
