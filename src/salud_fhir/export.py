"""Flat SQLite copy of the FHIR files, for dashboards (Grafana) and ad-hoc queries.

One row per clinical item, taken from the per-document bundles (the 00_Resumen_Clinico
summaries are left out so nothing is counted twice). The database is rebuilt from scratch
each time and written atomically; it lives in the state folder, outside the synced folder.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date
from pathlib import Path

from . import fhir_build
from .config import Config
from .resumen import SUMMARY_DIR
SNOMED = "http://snomed.info/sct"

SCHEMA = """
CREATE TABLE patients (patient_id TEXT PRIMARY KEY, persona TEXT, birth_date TEXT, gender TEXT, age INTEGER);
CREATE TABLE documents (doc_id TEXT PRIMARY KEY, persona TEXT, patient_id TEXT, doc_date TEXT, doc_type TEXT,
                        source_title TEXT, fhir_file TEXT, review TEXT);
CREATE TABLE observations (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, category TEXT, name TEXT,
                           loinc TEXT, loinc_display TEXT, value REAL, comparator TEXT, unit TEXT, value_text TEXT,
                           ref_low REAL, ref_high REAL, ref_text TEXT, interpretation TEXT, status TEXT);
CREATE TABLE conditions (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, name TEXT, code TEXT, code_system TEXT,
                         verification TEXT, clinical_status TEXT, snomed_display TEXT);
CREATE TABLE family_history (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, relationship TEXT, name TEXT,
                             code TEXT, snomed_display TEXT);
CREATE TABLE medications (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, name TEXT, atc TEXT, atc_display TEXT,
                          dosage TEXT);
CREATE TABLE allergies (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, substance TEXT, reaction TEXT,
                        verification TEXT, snomed TEXT, snomed_display TEXT);
CREATE TABLE immunizations (persona TEXT, patient_id TEXT, doc_id TEXT, date TEXT, vaccine TEXT, status TEXT,
                            snomed TEXT, snomed_display TEXT);
CREATE TABLE summaries (persona TEXT PRIMARY KEY, markdown TEXT);
CREATE INDEX obs_patient_date ON observations (persona, date);
CREATE INDEX obs_loinc ON observations (loinc);
"""


def _age(birth: str | None, today: date) -> int | None:
    try:
        b = date.fromisoformat(birth or "")
    except ValueError:
        return None
    return today.year - b.year - ((today.month, today.day) < (b.month, b.day))


def _coding(cc: dict | None, system: str | None = None) -> dict:
    for c in (cc or {}).get("coding", []):
        if system is None or c.get("system") == system:
            return c
    return {}


def _review(bundle: dict) -> str:
    codes = {t.get("code") for e in bundle.get("entry", []) for t in e["resource"].get("meta", {}).get("tag", [])}
    return "revisado" if "revisado" in codes else "aprobado_auto" if "aprobado_auto" in codes else "borrador"


def build(cfg: Config, target: Path, today: date | None = None) -> dict[str, int]:
    """Write the SQLite database to *target* (mode 600, atomic). Returns row counts per table."""
    today = today or date.today()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA)
    by_id = {p.id: p for p in cfg.personas.values()}
    for p in cfg.personas.values():
        db.execute("INSERT INTO patients VALUES (?,?,?,?,?)",
                   (p.id, p.carpeta, p.nacimiento or None, p.sexo or None, _age(p.nacimiento, today)))
    root = cfg.output_dir
    for f in sorted(root.rglob("*.fhir.json")):
        rel = f.relative_to(root)
        if rel.parts[0] not in cfg.personas or SUMMARY_DIR in rel.parts:
            continue
        bundle = json.loads(f.read_text(encoding="utf-8"))
        res = [e["resource"] for e in bundle.get("entry", [])]
        doc = next((r for r in res if r["resourceType"] == "DocumentReference"), None)
        if doc is None:
            continue
        doc_id = doc["identifier"][0]["value"]
        pid = doc["subject"]["reference"].split("/")[-1]
        persona = by_id[pid].carpeta if pid in by_id else rel.parts[0]
        report_date = next((r.get("effectiveDateTime") for r in res if r["resourceType"] == "DiagnosticReport"), None)
        doc_date = report_date or (rel.name[:10] if rel.name[:4].isdigit() else None)
        att = doc["content"][0]["attachment"]
        db.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?,?,?)",
                   (doc_id, persona, pid, doc_date, doc.get("type", {}).get("text"), att.get("title"), str(rel), _review(bundle)))
        for r in res:
            rt = r["resourceType"]
            if rt == "Observation":
                lo = _coding(r["code"], "http://loinc.org")
                q = r.get("valueQuantity") or {}
                rng = (r.get("referenceRange") or [{}])[0]
                interp = _coding((r.get("interpretation") or [{}])[0]).get("code")
                db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("effectiveDateTime") or doc_date,
                    _coding((r.get("category") or [{}])[0]).get("code"), r["code"].get("text"),
                    lo.get("code"), lo.get("display"), q.get("value"), q.get("comparator"), q.get("unit") or q.get("code"),
                    r.get("valueString"), rng.get("low", {}).get("value"), rng.get("high", {}).get("value"), rng.get("text"),
                    interp, r.get("status")))
            elif rt == "Condition":
                c = _coding(r.get("code"))
                db.execute("INSERT INTO conditions VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("recordedDate") or doc_date, r["code"].get("text"), c.get("code"), c.get("system"),
                    _coding(r.get("verificationStatus")).get("code"), _coding(r.get("clinicalStatus")).get("code"),
                    _coding(r.get("code"), SNOMED).get("display")))
            elif rt == "FamilyMemberHistory":
                cc = ((r.get("condition") or [{}])[0].get("code")) or {}
                sn = _coding(cc, SNOMED)
                db.execute("INSERT INTO family_history VALUES (?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("date") or doc_date, r.get("relationship", {}).get("text"), cc.get("text"),
                    sn.get("code"), sn.get("display")))
            elif rt == "MedicationStatement":
                cc = r.get("medicationCodeableConcept", {})
                a = _coding(cc, "http://www.whocc.no/atc")
                db.execute("INSERT INTO medications VALUES (?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("dateAsserted") or doc_date, cc.get("text"), a.get("code"), a.get("display"),
                    " ".join(d.get("text", "") for d in r.get("dosage", [])) or None))
            elif rt == "AllergyIntolerance":
                reaction = "; ".join(m.get("text", "") for x in r.get("reaction", []) for m in x.get("manifestation", []))
                sn = _coding(r.get("code"), SNOMED)
                db.execute("INSERT INTO allergies VALUES (?,?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("recordedDate") or doc_date, r.get("code", {}).get("text"), reaction or None,
                    _coding(r.get("verificationStatus")).get("code"), sn.get("code"), sn.get("display")))
            elif rt == "Immunization":
                sn = _coding(r.get("vaccineCode"), SNOMED)
                db.execute("INSERT INTO immunizations VALUES (?,?,?,?,?,?,?,?)", (
                    persona, pid, doc_id, r.get("occurrenceDateTime"), r.get("vaccineCode", {}).get("text"), r.get("status"),
                    sn.get("code"), sn.get("display")))
    for p in cfg.personas.values():                     # readable summary (resumen_paciente), for the dashboards
        md = root / p.carpeta / SUMMARY_DIR / "resumen.md"
        if md.is_file():
            db.execute("INSERT INTO summaries VALUES (?,?)", (p.carpeta, md.read_text(encoding="utf-8")))
    db.commit()
    counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
              for t in ("patients", "documents", "observations", "conditions", "medications", "allergies", "immunizations",
                        "family_history", "summaries")}
    db.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return counts
