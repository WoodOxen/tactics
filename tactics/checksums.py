"""Content fingerprints for assets, scene inputs and recorded observations."""

import hashlib
import json
from pathlib import Path


def file_sha256(path: str | Path) -> str:
    """Hash file bytes in bounded memory, including large geometry and recordings."""
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def json_sha256(value: object) -> str:
    """Hash compact JSON with sorted object keys and preserved sequence order."""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()
