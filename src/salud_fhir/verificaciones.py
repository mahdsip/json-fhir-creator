"""Apply the queue of the Grafana "Verificar…" links (service salud-verificar on the dashboards host).

Each queue line is JSON with the document id (DocumentReference identifier) and the FHIR file
path relative to the FHIR folder, as exported to SQLite. The queue is append-only and applying it
is idempotent: documents already marked 'revisado' are left as they are.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import fhir_build, resumen
from .config import Config
from .resumen import SUMMARY_DIR


@dataclass
class Result:
    marked: int = 0
    already: int = 0
    missing: list[str] = field(default_factory=list)


def fetch(cfg: Config, target: Path) -> Path:
    """Copy the queue file from cfg.verify_queue (rsync over SSH) to *target*."""
    target.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(["rsync", "-t", "--chmod=F600", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=15",
                          cfg.verify_queue, str(target)], capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"no se pudo traer la cola ({res.returncode}): {res.stderr.strip()[:200]}")
    return target


def read_queue(path: Path) -> list[dict]:
    entries, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and isinstance(e.get("doc_id"), str) and e["doc_id"] not in seen:
            seen.add(e["doc_id"])
            entries.append(e)
    return entries


def _doc_id(f: Path) -> str | None:
    try:
        bundle = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for e in bundle.get("entry", []):
        r = e.get("resource", {})
        if r.get("resourceType") == "DocumentReference":
            return (r.get("identifier") or [{}])[0].get("value")
    return None


def _reviewed(f: Path) -> bool:
    bundle = json.loads(f.read_text(encoding="utf-8"))
    return any(t.get("code") == fhir_build.TAG_REVIEWED["code"]
               for e in bundle.get("entry", []) for t in e["resource"].get("meta", {}).get("tag", []))


def _find(cfg: Config, entry: dict, index: dict[str, Path] | None) -> tuple[Path | None, dict[str, Path] | None]:
    root = cfg.output_dir.resolve()
    rel = entry.get("fhir_file")
    if isinstance(rel, str) and rel:
        f = (root / rel).resolve()
        if f.is_relative_to(root) and f.is_file() and SUMMARY_DIR not in f.relative_to(root).parts \
                and _doc_id(f) == entry["doc_id"]:
            return f, index
    if index is None:                     # the file moved or was renamed: look it up by document id
        index = {}
        for f in sorted(root.rglob("*.fhir.json")):
            if SUMMARY_DIR in f.relative_to(root).parts:
                continue
            i = _doc_id(f)
            if i:
                index.setdefault(i, f)
    return index.get(entry["doc_id"]), index


def apply(cfg: Config, queue: Path) -> Result:
    """Mark every queued document as reviewed by a person and rebuild the affected summaries."""
    out, index, personas = Result(), None, set()
    for entry in read_queue(queue):
        f, index = _find(cfg, entry, index)
        if f is None:
            out.missing.append(entry["doc_id"])
            continue
        if _reviewed(f):
            out.already += 1
            continue
        n, ps = resumen.approve(cfg, f)
        out.marked += n
        personas |= ps
    for carpeta in sorted(personas):
        if carpeta in cfg.personas:
            resumen.rebuild(cfg, cfg.personas[carpeta])
    return out
