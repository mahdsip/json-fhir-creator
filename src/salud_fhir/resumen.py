"""Per-person clinical summary (00_Resumen_Clinico), rebuilt from the per-document bundles."""
from __future__ import annotations

import json
from pathlib import Path

from . import fhir_build
from .config import Config, Persona
from .textutil import fold
from .writer import write_json

SUMMARY_DIR = "00_Resumen_Clinico"
KINDS = {"AllergyIntolerance": "alergias", "Immunization": "vacunas", "MedicationStatement": "medicacion"}


def _label(r: dict) -> str:
    rt = r["resourceType"]
    if rt == "AllergyIntolerance":
        return fold(r.get("code", {}).get("text", ""))
    if rt == "Immunization":
        return fold(r.get("vaccineCode", {}).get("text", "")) + "|" + r.get("occurrenceDateTime", "")
    return fold(r.get("medicationCodeableConcept", {}).get("text", ""))


def collect(cfg: Config, p: Persona) -> dict[str, list[dict]]:
    """Newest document first, so the newest statement of each item wins."""
    found: dict[str, dict[str, dict]] = {k: {} for k in KINDS}
    root = cfg.output_dir / p.carpeta
    files = sorted((f for f in root.glob("*/*.fhir.json") if f.parent.name != SUMMARY_DIR), key=lambda f: f.name, reverse=True)
    for f in files:
        try:
            bundle = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for e in bundle.get("entry", []):
            r = e.get("resource", {})
            if r.get("resourceType") in KINDS:
                found[r["resourceType"]].setdefault(_label(r), r)
    return {k: sorted(v.values(), key=lambda r: _label(r)) for k, v in found.items()}


def rebuild(cfg: Config, p: Persona) -> list[str]:
    """Rewrite the three summary files for one person.  Returns the files that changed."""
    changed: list[str] = []
    items = collect(cfg, p)
    patient = [fhir_build.patient_resource(p)]
    if cfg.auto_approve:
        fhir_build.mark({"entry": [{"resource": patient[0]}]}, fhir_build.TAG_AUTO)
    bg = fhir_build.blood_group_observation(p)
    if bg:
        patient.append(bg)
    outputs = {
        "patient.fhir.json": patient,
        "alergias_vacunas.fhir.json": items["AllergyIntolerance"] + items["Immunization"],
        "medicacion.fhir.json": items["MedicationStatement"],
    }
    for name, resources in outputs.items():
        if resources and write_json(cfg.output_dir, (p.carpeta, SUMMARY_DIR, name), fhir_build.summary_bundle(resources)):
            changed.append(f"{p.carpeta}/{SUMMARY_DIR}/{name}")
    from . import resumen_paciente          # readable summary and IPS-shaped document
    changed += resumen_paciente.rebuild(cfg, p, SUMMARY_DIR)
    return changed


def approve(cfg: Config, target: Path, automatic: bool = False) -> tuple[int, set[str]]:
    """Mark bundles as approved: results to 'final' and the tag to 'revisado' (by a person)
    or, with *automatic*, to 'aprobado_auto' (files already reviewed are left as they are)."""
    tag = fhir_build.TAG_AUTO if automatic else fhir_build.TAG_REVIEWED
    root = cfg.output_dir.resolve()
    target = target.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("solo se pueden aprobar ficheros de la carpeta FHIR") from exc
    files = [target] if target.is_file() else sorted(target.rglob("*.fhir.json"))
    n, personas = 0, set()
    for f in files:
        if f.parent.name == SUMMARY_DIR:
            continue
        bundle = fhir_build.validate(fhir_build.mark(json.loads(f.read_text(encoding="utf-8")), tag))
        rel = f.relative_to(root)
        if write_json(cfg.output_dir, tuple(rel.parts), bundle):
            n += 1
        personas.add(rel.parts[0])
    return n, personas
