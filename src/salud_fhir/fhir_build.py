"""FHIR R4 builders.  Dicts are validated with fhir.resources (R4B model, same data model as R4)."""
from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fhir.resources.R4B import get_fhir_model_class

from . import loinc
from .config import Persona
from .extraction import Extraction, Obs

UCUM = "http://unitsofmeasure.org"
TAG_SYSTEM = "urn:salud-fhir:revision"
TAG_DRAFT = {"system": TAG_SYSTEM, "code": "borrador", "display": "Generado automáticamente, pendiente de revisión"}
TAG_REVIEWED = {"system": TAG_SYSTEM, "code": "revisado", "display": "Revisado por una persona"}
TAG_AUTO = {"system": TAG_SYSTEM, "code": "aprobado_auto", "display": "Aprobado automáticamente, sin revisión humana"}
# Qué etiquetas sustituye cada aprobación: la automática nunca rebaja algo ya revisado por una persona.
_REPLACES = {"aprobado_auto": {"borrador"}, "revisado": {"borrador", "aprobado_auto"}}


def mark(bundle: dict, tag: dict) -> dict:
    """Approve every resource of *bundle* in place with *tag* (TAG_AUTO or TAG_REVIEWED).

    Replaces the draft tag (and, for a human review, the automatic one) and moves
    Observation/DiagnosticReport from 'preliminary' to 'final'.
    """
    replaces = _REPLACES[tag["code"]]
    for e in bundle.get("entry", []):
        r = e["resource"]
        tags = r.get("meta", {}).get("tag")
        if tags is not None:
            r["meta"]["tag"] = [tag if t.get("code") in replaces else t for t in tags]
        if r["resourceType"] in ("Observation", "DiagnosticReport") and r.get("status") == "preliminary":
            r["status"] = "final"
    return bundle
INTERP = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"
_NS = uuid.UUID("b2c1e5f4-5a49-4f0c-8e0f-6e7f9b1c2d33")


def validate(resource: dict) -> dict:
    """Raise if the resource is not valid FHIR R4; return the canonical JSON dict."""
    model = get_fhir_model_class(resource["resourceType"]).model_validate(resource)
    return json.loads(model.model_dump_json(exclude_none=True))


def _urn(sha256: str, kind: str, i: int = 0) -> str:
    return "urn:uuid:" + str(uuid.uuid5(_NS, f"{sha256}:{kind}:{i}"))


def _patient_ref(p: Persona) -> dict:
    return {"reference": f"Patient/{p.id}"}


def _meta(sha256: str) -> dict:
    return {"source": f"urn:sha256:{sha256}", "tag": [TAG_DRAFT]}


def patient_resource(p: Persona) -> dict:
    res: dict[str, Any] = {"resourceType": "Patient", "id": p.id, "meta": {"tag": [TAG_DRAFT]}, "active": True}
    if p.nombre or p.apellidos:
        res["name"] = [{"use": "official", **({"family": p.apellidos} if p.apellidos else {}),
                        **({"given": p.nombre.split()} if p.nombre else {})}]
    else:
        res["name"] = [{"text": p.carpeta}]
    if p.nacimiento:
        res["birthDate"] = p.nacimiento
    if p.sexo in ("male", "female", "other", "unknown"):
        res["gender"] = p.sexo
    return res


def blood_group_observation(p: Persona) -> dict | None:
    if not p.grupo_sanguineo:
        return None
    return {"resourceType": "Observation", "id": f"{p.id}-abo-rh", "status": "final",
            "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category", "code": "laboratory"}]}],
            "code": {"coding": [{"system": loinc.LOINC, "code": "882-1", "display": "ABO and Rh group [Type] in Blood"}]},
            "subject": _patient_ref(p), "valueCodeableConcept": {"text": p.grupo_sanguineo}}


def interpretation(o: Obs) -> dict | None:
    if o.numero is None or o.comparador:
        return None
    code = "H" if o.ref_max is not None and o.numero > o.ref_max else "L" if o.ref_min is not None and o.numero < o.ref_min else None
    if code is None and o.ref_min is not None and o.ref_max is not None:
        code = "N"
    names = {"H": "High", "L": "Low", "N": "Normal"}
    return {"coding": [{"system": INTERP, "code": code, "display": names[code]}]} if code else None


def _quantity(value: float, o: Obs, comparator: str | None = None) -> dict:
    q: dict[str, Any] = {"value": value}
    if comparator:
        q["comparator"] = comparator
    if o.unidad_ucum:
        q.update({"unit": o.unidad_texto or o.unidad_ucum, "system": UCUM, "code": o.unidad_ucum})
    elif o.unidad_texto:
        q["unit"] = o.unidad_texto
    return q


def observation(o: Obs, p: Persona, sha: str, i: int, date: str | None, doc_urn: str, tipo: str) -> dict:
    code = loinc.lookup(o.nombre, o.unidad_ucum, textual=o.numero is None)
    res: dict[str, Any] = {
        "resourceType": "Observation", "meta": _meta(sha), "status": "preliminary",
        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category",
                                  "code": code.category if code else ("laboratory" if tipo == "analitica" else "exam")}]}],
        "code": {"text": o.nombre},
        "subject": _patient_ref(p), "derivedFrom": [{"reference": doc_urn}],
    }
    if code:
        res["code"]["coding"] = [{"system": loinc.LOINC, "code": code.code, "display": code.display}]
    if date:
        res["effectiveDateTime"] = date
    if o.numero is not None:
        res["valueQuantity"] = _quantity(o.numero, o, o.comparador)
    else:
        res["valueString"] = o.valor_texto
    rng: dict[str, Any] = {}
    if o.ref_min is not None:
        rng["low"] = _quantity(o.ref_min, o)
    if o.ref_max is not None:
        rng["high"] = _quantity(o.ref_max, o)
    if o.ref_texto:
        rng["text"] = o.ref_texto
    if rng:
        res["referenceRange"] = [rng]
    interp = interpretation(o)
    if interp:
        res["interpretation"] = [interp]
    return res


def _date_ok(d: str | None) -> bool:
    return bool(d) and len(d) == 10


def document_bundle(ext: Extraction, p: Persona, sha256: str, relpath: str, size: int, sha1_b64: str,
                    content_type: str, model: str, now: datetime | None = None) -> dict:
    """One Bundle (collection) with the source DocumentReference, the extracted resources and a Provenance."""
    now = now or datetime.now(timezone.utc)
    doc_urn = _urn(sha256, "doc")
    entries: list[dict] = []
    generated: list[str] = []

    def add(kind: str, i: int, resource: dict) -> str:
        urn = _urn(sha256, kind, i)
        entries.append({"fullUrl": urn, "resource": validate(resource)})
        generated.append(urn)
        return urn

    doc: dict[str, Any] = {
        "resourceType": "DocumentReference", "meta": _meta(sha256), "status": "current",
        "identifier": [{"system": "urn:salud-fhir:sha256", "value": sha256}],
        "type": {"text": ext.tipo}, "subject": _patient_ref(p), "date": now.isoformat(timespec="seconds"),
        "content": [{"attachment": {"contentType": content_type, "title": relpath, "size": size, "hash": sha1_b64}}],
    }
    entries.append({"fullUrl": doc_urn, "resource": validate(doc)})

    obs_urns = [add("obs", i, observation(o, p, sha256, i, ext.fecha, doc_urn, ext.tipo)) for i, o in enumerate(ext.observaciones)]
    if obs_urns:
        report: dict[str, Any] = {
            "resourceType": "DiagnosticReport", "meta": _meta(sha256), "status": "preliminary",
            "code": {"text": "Analítica" if ext.tipo == "analitica" else ext.tipo}, "subject": _patient_ref(p),
            "result": [{"reference": u} for u in obs_urns], "presentedForm": [{"contentType": content_type, "title": relpath}]}
        if ext.fecha:
            report["effectiveDateTime"] = ext.fecha
        add("report", 0, report)
    for i, d in enumerate(ext.diagnosticos):
        c: dict[str, Any] = {"resourceType": "Condition", "meta": _meta(sha256), "subject": _patient_ref(p),
                             "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-category", "code": "problem-list-item"}]}],
                             "verificationStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-ver-status", "code": "unconfirmed"}]},
                             "code": {"text": d["texto"]}}
        if _date_ok(d.get("fecha") or ext.fecha):
            c["recordedDate"] = d.get("fecha") or ext.fecha
        add("dx", i, c)
    for i, m in enumerate(ext.medicacion):
        ms: dict[str, Any] = {"resourceType": "MedicationStatement", "meta": _meta(sha256), "status": "unknown",
                              "medicationCodeableConcept": {"text": m["nombre"]}, "subject": _patient_ref(p)}
        text = " ".join(x for x in (m.get("dosis"), m.get("pauta")) if x)
        if text:
            ms["dosage"] = [{"text": text}]
        if ext.fecha:
            ms["dateAsserted"] = ext.fecha
        add("med", i, ms)
    for i, a in enumerate(ext.alergias):
        al: dict[str, Any] = {"resourceType": "AllergyIntolerance", "meta": _meta(sha256), "patient": _patient_ref(p),
                              "verificationStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/allergyintolerance-verification", "code": "unconfirmed"}]},
                              "code": {"text": a["sustancia"]}}
        if a.get("reaccion"):
            al["reaction"] = [{"manifestation": [{"text": a["reaccion"]}]}]
        if ext.fecha:
            al["recordedDate"] = ext.fecha
        add("allergy", i, al)
    for i, v in enumerate(ext.vacunas):
        im: dict[str, Any] = {"resourceType": "Immunization", "meta": _meta(sha256), "status": "completed",
                              "vaccineCode": {"text": v["nombre"]}, "patient": _patient_ref(p)}
        when = v.get("fecha") or None
        if _date_ok(when):
            im["occurrenceDateTime"] = when
        else:
            im["occurrenceString"] = "fecha no indicada"
        add("imm", i, im)

    prov = {"resourceType": "Provenance", "target": [{"reference": u} for u in generated],
            "recorded": now.isoformat(timespec="seconds"),
            "agent": [{"who": {"display": f"salud-fhir con {model}"}}],
            "entity": [{"role": "source", "what": {"reference": doc_urn}}]}
    entries.append({"fullUrl": _urn(sha256, "prov"), "resource": validate(prov)})
    return validate({"resourceType": "Bundle", "type": "collection", "entry": entries})


def summary_bundle(resources: list[dict]) -> dict:
    entries = [{"fullUrl": f"urn:uuid:{uuid.uuid5(_NS, json.dumps(r, sort_keys=True))}", "resource": validate(r)} for r in resources]
    return validate({"resourceType": "Bundle", "type": "collection", "entry": entries})


def sha1_b64(path: Path) -> str:
    h = hashlib.sha1()  # noqa: S324 - FHIR Attachment.hash is defined as SHA-1
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return base64.b64encode(h.digest()).decode()
