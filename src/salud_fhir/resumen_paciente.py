"""Patient summary of each person, built only from the per-document FHIR bundles (no model):

- `00_Resumen_Clinico/resumen.md`: readable summary (problems, history, allergies, vaccines,
  recent medication and recent out-of-range results);
- `00_Resumen_Clinico/resumen_ips.fhir.json`: the same as a FHIR document Bundle with a Composition
  in the shape of the International Patient Summary (IPS) sections.  It is not declared as
  conforming to the IPS profile (codes are missing for part of the items).

Repeated items are grouped (by SNOMED CT / ATC / LOINC code when there is one, otherwise by the
normalised name) and the newest mention wins.  Rebuilt with the other summaries.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from . import fhir_build
from .config import Config, Persona
from .textutil import fold
from .writer import safe_path, write_json

SNOMED = "http://snomed.info/sct"
ATC = "http://www.whocc.no/atc"
LOINC = "http://loinc.org"
RECENT_PROBLEM_YEARS = 3
RECENT_MED_YEARS = 2
RECENT_RESULT_YEARS = 2
# Normal or negative findings are left out of the problem list.
_NORMAL = re.compile(r"\b(normal|normales|normalidad|sin alteraci|sin evidencia|no se aprecia|no hay evidencia|"
                     r"sin hallazgos|sin anomal|negativ|apto|conservad|conservaci|valorable|adecuad|"
                     r"realiza actividades|riesgo [a-z ]*bajo|bajo riesgo)", re.I)
# SNOMED concepts too general to group by (different problems would be merged): grouped by text instead.
_GENERIC = {"signo", "sintoma", "dolor", "dolorimiento", "sospecha", "hallazgo", "evento accidental", "lesion",
            "secuela de trastorno", "lesion traumatica o no traumatica", "trastorno", "enfermedad"}
SECTIONS = {  # IPS section -> LOINC
    "problemas": ("11450-4", "Problemas activos"),
    "antecedentes": ("11348-0", "Antecedentes personales (resueltos)"),
    "alergias": ("48765-2", "Alergias e intolerancias"),
    "medicacion": ("10160-0", "Medicación reciente"),
    "vacunas": ("11369-6", "Vacunas"),
    "resultados": ("30954-2", "Resultados fuera de rango recientes"),
}


@dataclass
class Group:
    key: str
    label: str
    code: str = ""
    first: str = ""
    last: str = ""
    docs: set = field(default_factory=set)
    resource: dict | None = None      # newest one
    full_url: str = ""
    extra: list = field(default_factory=list)

    def add(self, when: str, doc: str, res: dict, full_url: str, label: str, code: str) -> None:
        self.docs.add(doc)
        if when and (not self.first or when < self.first):
            self.first = when
        if self.resource is None or (when or "") >= (self.last or ""):
            self.last, self.resource, self.full_url = when or self.last, res, full_url
            self.label, self.code = label, code or self.code


def _coding(cc: dict | None, system: str) -> dict:
    return next((c for c in (cc or {}).get("coding", []) if c.get("system") == system), {})


def _status(r: dict, key: str) -> str:
    return ((r.get(key) or {}).get("coding") or [{}])[0].get("code", "")


def _bundles(cfg: Config, p: Persona):
    from .resumen import SUMMARY_DIR
    for f in sorted((cfg.output_dir / p.carpeta).glob("*/*.fhir.json")):
        if f.parent.name == SUMMARY_DIR:
            continue
        try:
            yield f, json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue


def collect(cfg: Config, p: Persona) -> dict[str, Any]:
    groups: dict[str, dict[str, Group]] = {k: {} for k in ("cond", "allergy", "imm", "med", "obs")}
    docs, reviewed, dates = 0, 0, []
    for f, bundle in _bundles(cfg, p):
        entries = bundle.get("entry", [])
        res = [e["resource"] for e in entries]
        doc = next((r for r in res if r["resourceType"] == "DocumentReference"), None)
        if doc is None:
            continue
        doc_id = doc["identifier"][0]["value"]
        report = next((r.get("effectiveDateTime") for r in res if r["resourceType"] == "DiagnosticReport"), None)
        doc_date = report or (f.name[:10] if f.name[:4].isdigit() else "")
        docs += 1
        dates += [doc_date] if doc_date else []
        reviewed += any(t.get("code") == "revisado" for r in res for t in r.get("meta", {}).get("tag", []))
        for e in entries:
            r, url = e["resource"], e.get("fullUrl", "")
            rt = r["resourceType"]
            if rt == "Condition":
                sn = _coding(r.get("code"), SNOMED)
                name = r.get("code", {}).get("text", "")
                specific = sn.get("display") and fold(sn["display"]) not in _GENERIC
                label = name
                key = sn["code"] if specific else fold(name)
                when = r.get("recordedDate") or doc_date
            elif rt == "AllergyIntolerance":
                sn = _coding(r.get("code"), SNOMED)
                name = r.get("code", {}).get("text", "")
                label, key, when = sn.get("display") or name, sn.get("code") or fold(name), r.get("recordedDate") or doc_date
            elif rt == "Immunization":
                sn = _coding(r.get("vaccineCode"), SNOMED)
                name = r.get("vaccineCode", {}).get("text", "")
                label, key, when = sn.get("display") or name, sn.get("code") or fold(name), r.get("occurrenceDateTime") or doc_date
            elif rt == "MedicationStatement":
                cc = r.get("medicationCodeableConcept", {})
                a = _coding(cc, ATC)
                name = cc.get("text", "")
                label, key, when = name, fold(name), r.get("dateAsserted") or doc_date
                sn = {"code": a.get("code", "")}
            elif rt == "Observation" and r.get("interpretation"):
                lo = _coding(r.get("code"), LOINC)
                name = r.get("code", {}).get("text", "")
                label, key, when = name or lo.get("display", ""), lo.get("code") or fold(name), r.get("effectiveDateTime") or doc_date
                sn = {"code": lo.get("code", "")}
            else:
                continue
            if not key:
                continue
            kind = {"Condition": "cond", "AllergyIntolerance": "allergy", "Immunization": "imm",
                    "MedicationStatement": "med", "Observation": "obs"}[rt]
            g = groups[kind].setdefault(key, Group(key, label))
            g.add(when or "", doc_id, r, url, label, sn.get("code", ""))
            if rt == "Immunization" and r.get("occurrenceDateTime") and r["occurrenceDateTime"] not in g.extra:
                g.extra.append(r["occurrenceDateTime"])
    return {"groups": groups, "docs": docs, "reviewed": reviewed,
            "first": min(dates) if dates else "", "last": max(dates) if dates else ""}


def _years_ago(today: date, years: int) -> str:
    try:
        return today.replace(year=today.year - years).isoformat()
    except ValueError:      # 29 February
        return today.replace(year=today.year - years, day=28).isoformat()


def sections(data: dict, today: date) -> dict[str, list[Group]]:
    g = data["groups"]
    conds = [x for x in g["cond"].values() if not _NORMAL.search(x.label)
             and not _NORMAL.search(_coding(x.resource.get("code"), SNOMED).get("display", ""))]
    active = [x for x in conds if _status(x.resource, "clinicalStatus") == "active"
              and _status(x.resource, "verificationStatus") != "refuted"]
    resolved = [x for x in conds if _status(x.resource, "clinicalStatus") == "resolved"]
    by_last = lambda xs: sorted(xs, key=lambda x: (x.last or "", x.label), reverse=True)  # noqa: E731
    med_from = _years_ago(today, RECENT_MED_YEARS)
    res_from = _years_ago(today, RECENT_RESULT_YEARS)
    results = [x for x in g["obs"].values() if (x.last or "") >= res_from
               and ((x.resource.get("interpretation") or [{}])[0].get("coding") or [{}])[0].get("code") in ("H", "L")]
    return {
        "problemas": by_last(active),
        "antecedentes": by_last(resolved),
        "alergias": by_last(g["allergy"].values()),
        "medicacion": by_last(x for x in g["med"].values() if (x.last or "") >= med_from),
        "vacunas": by_last(g["imm"].values()),
        "resultados": sorted(results, key=lambda x: x.label),
    }


def _age(birth: str, today: date) -> str:
    try:
        b = date.fromisoformat(birth)
    except ValueError:
        return ""
    return str(today.year - b.year - ((today.month, today.day) < (b.month, b.day)))


def _value(r: dict) -> str:
    q = r.get("valueQuantity")
    if q:
        return f"{q.get('comparator', '')}{q.get('value')} {q.get('unit') or q.get('code') or ''}".strip()
    return r.get("valueString", "")


def _range(r: dict) -> str:
    rng = (r.get("referenceRange") or [{}])[0]
    lo, hi = rng.get("low", {}).get("value"), rng.get("high", {}).get("value")
    if lo is not None and hi is not None:
        return f"{lo}–{hi}"
    if hi is not None:
        return f"< {hi}"
    if lo is not None:
        return f"> {lo}"
    return rng.get("text", "")


def _esc(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ").strip()


def markdown(p: Persona, data: dict, secs: dict[str, list[Group]], today: date) -> str:
    sexo = {"male": "varón", "female": "mujer"}.get(p.sexo, p.sexo or "no consta")
    recent_from = _years_ago(today, RECENT_PROBLEM_YEARS)
    out = [f"# Resumen clínico · {p.carpeta}", "",
           f"Generado el {today.isoformat()} por salud-fhir a partir de {data['docs']} documentos "
           f"({data['first'] or '?'} a {data['last'] or '?'}); {data['reviewed']} revisados por una persona. "
           "Sin modelo: solo agrupa lo que dicen los documentos. Los códigos y el estado de cada problema los eligió "
           "un modelo entre candidatos de SNOMED CT y pueden tener errores.", "",
           "| Dato | Valor |", "|---|---|",
           f"| Nacimiento | {p.nacimiento or 'no consta'}" + (f" ({_age(p.nacimiento, today)} años)" if p.nacimiento else "") + " |",
           f"| Sexo | {sexo} |"]
    if p.grupo_sanguineo:
        out.append(f"| Grupo sanguíneo | {p.grupo_sanguineo} |")

    def table(title: str, head: list[str], rows: list[list[str]], empty: str = "Nada registrado.") -> None:
        out.extend(["", f"## {title}", ""])
        if not rows:
            out.append(empty)
            return
        out.extend(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)])
        out.extend("| " + " | ".join(_esc(c) for c in r) + " |" for r in rows)

    def prob_rows(xs: list[Group]) -> list[list[str]]:
        def snomed_txt(x: Group) -> str:
            c = _coding(x.resource.get("code"), SNOMED)
            return f"{c['display']} ({c['code']})" if c.get("code") else ""
        return [[x.label, snomed_txt(x), x.first, x.last, str(len(x.docs))] for x in xs]

    probs = secs["problemas"]
    table(f"Problemas activos (mencionados desde {recent_from[:4]})", ["Problema", "SNOMED CT", "Primera vez", "Última vez", "Docs"],
          prob_rows([x for x in probs if (x.last or "") >= recent_from]))
    older = [x for x in probs if (x.last or "") < recent_from]
    if older:
        table("Otros problemas registrados como activos (sin mención reciente)",
              ["Problema", "SNOMED CT", "Primera vez", "Última vez", "Docs"], prob_rows(older))
    table("Antecedentes personales resueltos", ["Antecedente", "SNOMED CT", "Primera vez", "Última vez", "Docs"],
          prob_rows(secs["antecedentes"]))
    table("Alergias e intolerancias", ["Sustancia", "SNOMED CT", "Reacción", "Última mención"],
          [[x.label, x.code, "; ".join(m.get("text", "") for rr in x.resource.get("reaction", [])
                                       for m in rr.get("manifestation", [])), x.last] for x in secs["alergias"]],
          "No consta ninguna.")
    table(f"Medicación (mencionada desde {_years_ago(today, RECENT_MED_YEARS)[:4]})", ["Medicamento", "ATC", "Pauta", "Última mención"],
          [[x.label, x.code, " ".join(d.get("text", "") for d in x.resource.get("dosage", [])), x.last]
           for x in secs["medicacion"]], "No consta medicación reciente.")
    table("Vacunas", ["Vacuna", "SNOMED CT", "Fechas de dosis", "Última mención"],
          [[x.label, x.code, ", ".join(sorted(x.extra)), x.last] for x in secs["vacunas"]], "No consta ninguna.")
    table(f"Resultados fuera de rango (último valor, desde {_years_ago(today, RECENT_RESULT_YEARS)[:4]})",
          ["Prueba", "Valor", "Referencia", "Estado", "Fecha"],
          [[x.label, _value(x.resource), _range(x.resource),
            {"H": "alto", "L": "bajo"}.get(((x.resource.get("interpretation") or [{}])[0].get("coding") or [{}])[0].get("code"), ""),
            x.last] for x in secs["resultados"]], "Ninguno.")
    return "\n".join(out) + "\n"


def ips_bundle(p: Persona, secs: dict[str, list[Group]], today: date, md_sections: dict[str, str] | None = None) -> dict:
    patient = fhir_build.patient_resource(p)
    patient_url = f"urn:uuid:patient-{p.id}"
    entries: list[dict] = []
    seen: set[str] = set()
    comp_sections = []
    for key, (loinc_code, title) in SECTIONS.items():
        refs = []
        for g in secs[key]:
            if not g.full_url or g.resource is None:
                continue
            if g.full_url not in seen:
                r = dict(g.resource)
                for k in ("subject", "patient"):
                    if k in r:
                        r[k] = {"reference": patient_url}
                if r["resourceType"] == "Observation":
                    r.pop("derivedFrom", None)
                entries.append({"fullUrl": g.full_url, "resource": r})
                seen.add(g.full_url)
            refs.append({"reference": g.full_url})
        sec: dict[str, Any] = {"title": title, "code": {"coding": [{"system": LOINC, "code": loinc_code}]}}
        if refs:
            sec["entry"] = refs
        else:
            sec["emptyReason"] = {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/list-empty-reason",
                                              "code": "unavailable"}]}
        comp_sections.append(sec)
    composition = {
        "resourceType": "Composition", "status": "final",
        "type": {"coding": [{"system": LOINC, "code": "60591-5", "display": "Patient summary Document"}]},
        "subject": {"reference": patient_url}, "date": today.isoformat(),
        "author": [{"display": "salud-fhir (resumen automático a partir de los documentos)"}],
        "title": f"Resumen clínico · {p.carpeta}", "section": comp_sections,
    }
    bundle = {"resourceType": "Bundle", "type": "document",
              "identifier": {"system": "urn:salud-fhir:resumen", "value": f"{p.id}-{today.isoformat()}"},
              "timestamp": f"{today.isoformat()}T00:00:00Z",
              "entry": [{"fullUrl": f"urn:uuid:composition-{p.id}", "resource": composition},
                        {"fullUrl": patient_url, "resource": patient}] + entries}
    return fhir_build.validate(bundle)


def write_text(base: Path, parts: tuple[str, ...], text: str) -> bool:
    target = safe_path(base, *parts)
    payload = text.encode("utf-8")
    if target.exists() and target.read_bytes() == payload:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    os.replace(tmp, target)
    return True


def rebuild(cfg: Config, p: Persona, summary_dir: str, today: date | None = None) -> list[str]:
    today = today or date.today()
    data = collect(cfg, p)
    if not data["docs"]:
        return []
    secs = sections(data, today)
    changed = []
    if write_text(cfg.output_dir, (p.carpeta, summary_dir, "resumen.md"), markdown(p, data, secs, today)):
        changed.append(f"{p.carpeta}/{summary_dir}/resumen.md")
    bundle = ips_bundle(p, secs, today)
    # the date changes every day: only rewrite the IPS file when its content (besides the date) changes
    target = cfg.output_dir / p.carpeta / summary_dir / "resumen_ips.fhir.json"
    if target.exists():
        try:
            old = json.loads(target.read_text(encoding="utf-8"))
            strip = lambda b: json.dumps([e for e in b["entry"] if e["resource"]["resourceType"] != "Composition"]  # noqa: E731
                                         + [{k: v for k, v in b["entry"][0]["resource"].items() if k != "date"}], sort_keys=True)
            if strip(old) == strip(bundle):
                return changed
        except (OSError, ValueError, KeyError, IndexError):
            pass
    if write_json(cfg.output_dir, (p.carpeta, summary_dir, "resumen_ips.fhir.json"), bundle):
        changed.append(f"{p.carpeta}/{summary_dir}/resumen_ips.fhir.json")
    return changed
