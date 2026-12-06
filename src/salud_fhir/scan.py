"""Finds candidate documents under the source folder (read-only)."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

# A folder that directly holds viewer-software files (a DICOM CD viewer, for instance) is not a document folder.
SOFTWARE_MARKERS = {"dll", "exe", "jar", "dylib", "so", "nib", "plist", "msi", "class", "h"}


@dataclass(frozen=True)
class Candidate:
    path: Path
    rel: str          # posix path relative to the source folder
    persona: str      # first-level folder
    ext: str
    size: int
    mtime_ns: int


@dataclass
class ScanResult:
    candidates: list[Candidate] = field(default_factory=list)
    pruned_dirs: list[str] = field(default_factory=list)


def scan(cfg: Config, only_persona: str | None = None) -> ScanResult:
    result = ScanResult()
    out_resolved = cfg.output_dir.resolve()
    skip = {d.casefold() for d in cfg.skip_dirs}
    for persona in sorted(cfg.personas):
        if only_persona and persona != only_persona:
            continue
        root = cfg.source_dir / persona
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            here = Path(dirpath)
            exts = {Path(f).suffix.lower().lstrip(".") for f in filenames}
            if exts & SOFTWARE_MARKERS:
                result.pruned_dirs.append(here.relative_to(cfg.source_dir).as_posix())
                dirnames[:] = []
                continue
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith(".") and d.casefold() not in skip
                                 and (here / d).resolve() != out_resolved)
            for name in sorted(filenames):
                ext = Path(name).suffix.lower().lstrip(".")
                if name.startswith(".") or ext not in cfg.extensions:
                    continue
                p = here / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                result.candidates.append(Candidate(p, p.relative_to(cfg.source_dir).as_posix(), persona, ext,
                                                   st.st_size, st.st_mtime_ns))
    return result


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()
