"""Stable numeric labels for rasterizing the same instances identified by LiDAR."""

import hashlib
from functools import lru_cache
from urllib.parse import quote

# Preserve the original observation codes. New classes must be appended.
SEMANTIC_CLASSES = (
    "void",
    "road",
    "marking",
    "walkway",
    "crosswalk",
    "bus_lane",
    "bicycle_lane",
    "parking",
    "freespace",
    "keepout",
    "traffic_island",
    "vehicle",
    "wheel",
    "glass",
    "lamp",
    "building",
    "trunk",
    "vegetation",
    "unknown",
    "pedestrian",
    "bicycle",
    "curbstone",
    "road_border",
)
_CODES = {name: i for i, name in enumerate(SEMANTIC_CLASSES)}
# A participant root pose alone cannot determine these parts' motion.
_ARTICULATED_CODES = (_CODES["wheel"],)
_ALIASES = {
    "driving": "road",
    "highway": "road",
    "road_marking": "marking",
    "sidewalk": "walkway",
}


@lru_cache(maxsize=256)
def _semantic_name(label: str) -> str:
    """Share names between scene metadata, image codes and scan labels."""
    from tactics.assets.objects.binding import _object_semantic

    name = label.removeprefix("lane:").removeprefix("area:")
    canonical = _ALIASES.get(name) or _object_semantic(name)
    # Keep namespaces distinct for custom scan labels without a camera code.
    return canonical if canonical in _CODES else label


def semantic_index(label: str) -> int:
    """Return a semantic channel value. Zero denotes the unobserved background."""
    return _CODES.get(_semantic_name(label), _CODES["unknown"])


def _instance_id(group, source):
    # Keep integer 8 distinct from string "8", even in a string-only scene graph.
    return f"{group}/{type(source).__name__}:{quote(str(source), safe='')}"


def instance_index(key: str) -> int:
    """Encode an instance as a nonzero uint32, preserving existing 24-bit IDs."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    if key.startswith("map/surface/"):
        # Partitioning creates many more IDs. Reserve the high bit for these
        # new instances without renumbering lanes, participants or imported assets.
        return int.from_bytes(digest[:4], "big") | (1 << 31)
    return int.from_bytes(digest[:3], "big") or 1
