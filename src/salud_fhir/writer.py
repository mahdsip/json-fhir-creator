"""Atomic, confined writes into the synced output folder.

Files are written as `<name>.part` and renamed: the Nextcloud client ignores
`*.part`, so it never uploads a half-written file.  Nothing is ever deleted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class UnsafePath(ValueError):
    pass


def safe_path(base: Path, *parts: str) -> Path:
    target = base.joinpath(*parts)
    try:
        target.resolve().relative_to(base.resolve())
    except ValueError as exc:
        raise UnsafePath(f"ruta fuera de la carpeta de salida: {target}") from exc
    return target


def dumps(data: dict) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_json(base: Path, parts: tuple[str, ...], data: dict) -> bool:
    """Write `data` under `base`.  Returns False (and touches nothing) if the content is unchanged."""
    target = safe_path(base, *parts)
    payload = dumps(data)
    if target.exists() and target.read_bytes() == payload:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    return True
