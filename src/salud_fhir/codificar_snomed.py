"""SNOMED CT coding of diagnoses, allergies and vaccines, together with the clinical status of each
diagnosis (one model call per document).

For every item the local index proposes candidates; the model (Bedrock) reads the document text and
picks one candidate or none, and classifies each diagnosis as active, resolved, family history or
ruled out.  A code that is not among the candidates is dropped.  Family history becomes a
FamilyMemberHistory resource (same fullUrl, so the Provenance still points to it).

Files reviewed by a person are also coded (decision of 09-12-2026); their review tag is kept.
Done documents are recorded in the state folder (snomed_hecho.json) with the index version, so a
weekly run only processes new documents.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import fhir_build, resumen
from .bedrock import CREDENTIAL_ERRORS, PRICES, Usage
from .config import Config
from .llm import CredentialsError, LlmError
from .snomed import SYSTEM, Index
from .text import extract_text
from .writer import write_json

DONE_FILE = "snomed_hecho.json"
MAX_TEXT_CHARS = 40_000
CANDIDATES = 8
TOOL = "codificar_snomed"
COND_CLINICAL = "http://terminology.hl7.org/CodeSystem/condition-clinical"
COND_VERIF = "http://terminology.hl7.org/CodeSystem/condition-ver-status"
ROLE = "http://terminology.hl7.org/CodeSystem/v3-RoleCode"
RELATIONSHIPS = {
    "MTH": "madre", "FTH": "padre", "GRMTH": "abuela", "GRFTH": "abuelo", "SIS": "hermana", "BRO": "hermano",
    "SIB": "hermano/a", "DAU": "hija", "SON": "hijo", "CHILD": "hijo/a", "AUNT": "tía", "UNCLE": "tío",
    "COUSN": "primo/a", "FAMMEMB": "familiar",
}
STATES = ["activo", "resuelto", "antecedente_familiar", "descartado", "desconocido"]

SYSTEM_PROMPT = """Eres codificador clínico. Recibes el texto de un documento clínico en español y una lista de
elementos ya extraídos de él (diagnósticos, alergias y vacunas), cada uno con conceptos SNOMED CT candidatos.

Para cada elemento:
- Elige el candidato que representa exactamente lo que dice el documento. Si ninguno es equivalente, puedes elegir
  uno más general que siga siendo correcto: los calificativos que no estén en el candidato (leve, ligera, derecho,
  izquierdo, antiguo, crónico...) no impiden elegirlo. Si ninguno sirve, deja el código vacío. Usa solo códigos
  de la lista. Los hallazgos normales o negativos (por ejemplo, "sin alteraciones") pueden quedar sin código.
- Los "códigos" del documento no cuentan: elige solo entre los candidatos.

Para cada diagnóstico, según el documento:
- "activo": problema presente en la fecha del documento (también los antecedentes personales que siguen presentes,
  como enfermedades crónicas).
- "resuelto": antecedente personal ya curado o pasado (por ejemplo, una operación o una enfermedad de la infancia).
- "antecedente_familiar": lo tiene un familiar, no el paciente; indica el parentesco.
- "descartado": el documento dice que no lo tiene o que se ha descartado.
- "desconocido": no se puede saber.
No inventes nada que no esté en el documento."""

SCHEMA = {
    "type": "object",
    "properties": {
        "diagnosticos": {"type": "array", "items": {"type": "object", "properties": {
            "indice": {"type": "integer"}, "codigo": {"type": "string"},
            "estado": {"type": "string", "enum": STATES},
            "parentesco": {"type": "string", "enum": [""] + list(RELATIONSHIPS)}},
            "required": ["indice", "codigo", "estado", "parentesco"]}},
        "alergias": {"type": "array", "items": {"type": "object", "properties": {
            "indice": {"type": "integer"}, "codigo": {"type": "string"}}, "required": ["indice", "codigo"]}},
        "vacunas": {"type": "array", "items": {"type": "object", "properties": {
            "indice": {"type": "integer"}, "codigo": {"type": "string"}}, "required": ["indice", "codigo"]}},
    },
    "required": ["diagnosticos", "alergias", "vacunas"],
}


@dataclass
class Item:
    kind: str            # diagnostico | alergia | vacuna
    entry: dict
    text: str
    candidates: list = field(default_factory=list)


def _items(bundle: dict) -> list[Item]:
    out = []
    for e in bundle.get("entry", []):
        r = e["resource"]
        rt = r["resourceType"]
        if rt == "Condition":
            out.append(Item("diagnostico", e, r.get("code", {}).get("text", "")))
        elif rt == "FamilyMemberHistory":
            out.append(Item("diagnostico", e, ((r.get("condition") or [{}])[0].get("code") or {}).get("text", "")))
        elif rt == "AllergyIntolerance":
            out.append(Item("alergia", e, r.get("code", {}).get("text", "")))
        elif rt == "Immunization":
            out.append(Item("vacuna", e, r.get("vaccineCode", {}).get("text", "")))
    return [i for i in out if i.text.strip()]


def _prompt(text: str, items: list[Item]) -> str:
    groups = {"diagnostico": "DIAGNÓSTICOS", "alergia": "ALERGIAS", "vacuna": "VACUNAS"}
    lines = ["Documento:", "", text[:MAX_TEXT_CHARS], "", "Elementos a codificar (el índice es por grupo):"]
    for kind, title in groups.items():
        sel = [i for i in items if i.kind == kind]
        if not sel:
            continue
        lines.append(f"\n{title}")
        for n, it in enumerate(sel):
            lines.append(f"[{n}] {it.text}")
            for c in it.candidates:
                lines.append(f"    {c.code} | {c.display} ({c.tag})")
            if not it.candidates:
                lines.append("    (sin candidatos: código vacío)")
    return "\n".join(lines)


def _snomed_coding(cc: dict, cand, version: str) -> dict:
    cc = dict(cc)
    cc["coding"] = [c for c in cc.get("coding", []) if c.get("system") != SYSTEM] + \
                   [{"system": SYSTEM, "version": version, "code": cand.code, "display": cand.display}]
    return cc


def _to_family(cond: dict, code: dict, rel: str) -> dict:
    rel = rel if rel in RELATIONSHIPS else "FAMMEMB"
    fmh: dict[str, Any] = {"resourceType": "FamilyMemberHistory", "meta": cond.get("meta", {}), "status": "completed",
                           "patient": cond["subject"],
                           "relationship": {"coding": [{"system": ROLE, "code": rel}], "text": RELATIONSHIPS[rel]},
                           "condition": [{"code": code}]}
    if cond.get("recordedDate"):
        fmh["date"] = cond["recordedDate"]
    return fmh


def apply(bundle: dict, items: list[Item], answer: dict, version: str) -> dict[str, int]:
    """Write the chosen codes and statuses into *bundle* (in place).  Returns counters."""
    n = {"codigos": 0, "familiares": 0, "descartados": 0, "estados": 0, "codigos_no_validos": 0}
    by_kind = {k: [i for i in items if i.kind == k] for k in ("diagnostico", "alergia", "vacuna")}
    for key, kind in (("diagnosticos", "diagnostico"), ("alergias", "alergia"), ("vacunas", "vacuna")):
        for a in answer.get(key) or []:
            idx = a.get("indice")
            if not isinstance(idx, int) or not 0 <= idx < len(by_kind[kind]):
                continue
            it = by_kind[kind][idx]
            r = it.entry["resource"]
            code = str(a.get("codigo") or "").strip()
            cand = next((c for c in it.candidates if c.code == code), None)
            if code and cand is None:
                n["codigos_no_validos"] += 1
            if kind == "alergia":
                if cand:
                    r["code"] = _snomed_coding(r.get("code", {}), cand, version)
                    n["codigos"] += 1
                continue
            if kind == "vacuna":
                if cand:
                    r["vaccineCode"] = _snomed_coding(r.get("vaccineCode", {}), cand, version)
                    n["codigos"] += 1
                continue
            # diagnoses
            estado = a.get("estado")
            if r["resourceType"] == "FamilyMemberHistory":
                c0 = r["condition"][0]
                if cand:
                    c0["code"] = _snomed_coding(c0.get("code", {}), cand, version)
                    n["codigos"] += 1
                rel = a.get("parentesco")
                if rel in RELATIONSHIPS:
                    r["relationship"] = {"coding": [{"system": ROLE, "code": rel}], "text": RELATIONSHIPS[rel]}
                continue
            cc = _snomed_coding(r.get("code", {}), cand, version) if cand else r.get("code", {})
            if cand:
                n["codigos"] += 1
            if estado == "antecedente_familiar":
                it.entry["resource"] = _to_family(r, cc, a.get("parentesco") or "")
                n["familiares"] += 1
                continue
            r["code"] = cc
            if estado in ("activo", "resuelto"):
                r["clinicalStatus"] = {"coding": [{"system": COND_CLINICAL, "code": "active" if estado == "activo" else "resolved"}]}
                if (r.get("verificationStatus") or {}).get("coding", [{}])[0].get("code") == "refuted":
                    r["verificationStatus"] = {"coding": [{"system": COND_VERIF, "code": "unconfirmed"}]}
                n["estados"] += 1
            elif estado == "descartado":
                r.pop("clinicalStatus", None)
                r["verificationStatus"] = {"coding": [{"system": COND_VERIF, "code": "refuted"}]}
                n["descartados"] += 1
    return n


class Coder:
    """One Bedrock Converse call per document, with a forced tool for structured output."""

    def __init__(self, client: Any, model: str, max_output_tokens: int = 8000):
        self._client, self.model, self._max_out = client, model, max_output_tokens
        self.usage = Usage()

    def __call__(self, prompt: str) -> dict:
        try:
            resp = self._client.converse(
                modelId=self.model, system=[{"text": SYSTEM_PROMPT}],
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": self._max_out, "temperature": 0},
                toolConfig={"tools": [{"toolSpec": {"name": TOOL, "description": "Registra los códigos y estados elegidos.",
                                                    "inputSchema": {"json": SCHEMA}}}],
                            "toolChoice": {"tool": {"name": TOOL}}})
        except Exception as exc:  # never include the request (it holds the document)
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
            if type(exc).__name__ in CREDENTIAL_ERRORS or code in CREDENTIAL_ERRORS:
                raise CredentialsError(f"Bedrock: credenciales caducadas o no válidas ({code or type(exc).__name__})") from None
            raise LlmError(f"Bedrock: {code or type(exc).__name__}") from None
        u = resp.get("usage", {})
        self.usage.input_tokens += u.get("inputTokens", 0)
        self.usage.output_tokens += u.get("outputTokens", 0)
        self.usage.calls += 1
        if resp.get("stopReason") == "max_tokens":
            raise LlmError("Bedrock: respuesta cortada por el límite de tokens")
        for block in resp.get("output", {}).get("message", {}).get("content", []):
            if "toolUse" in block and isinstance(block["toolUse"].get("input"), dict):
                return block["toolUse"]["input"]
        raise LlmError("Bedrock: respuesta sin datos estructurados")


def _source(cfg: Config, bundle: dict) -> Path | None:
    for e in bundle.get("entry", []):
        r = e["resource"]
        if r["resourceType"] == "DocumentReference":
            title = r["content"][0]["attachment"].get("title")
            return cfg.source_dir / title if title else None
    return None


def _doc_id(bundle: dict) -> str | None:
    for e in bundle.get("entry", []):
        r = e["resource"]
        if r["resourceType"] == "DocumentReference":
            return r["identifier"][0]["value"]
    return None


def run(cfg: Config, index: Index, coder: Callable[[str], dict] | None, *, persona: str | None = None,
        redo: bool = False, max_cost_usd: float | None = None, text_fn: Callable = extract_text,
        log: Callable = print) -> dict[str, Any]:
    """Code every pending document.  With coder=None it only estimates (no model calls)."""
    done_path = cfg.state_dir / DONE_FILE
    done: dict[str, str] = json.loads(done_path.read_text()) if done_path.is_file() else {}
    root = cfg.output_dir
    tot = {"documentos": 0, "sin_elementos": 0, "ya_hechos": 0, "errores": 0, "caracteres": 0,
           "codigos": 0, "familiares": 0, "descartados": 0, "estados": 0, "codigos_no_validos": 0, "elementos": 0}
    touched: set[str] = set()
    model = getattr(coder, "model", "")
    try:
        for f in sorted(root.rglob("*.fhir.json")):
            rel = f.relative_to(root)
            if rel.parts[0] not in cfg.personas or (persona and rel.parts[0] != persona) or resumen.SUMMARY_DIR in rel.parts:
                continue
            bundle = json.loads(f.read_text(encoding="utf-8"))
            doc_id = _doc_id(bundle)
            items = _items(bundle)
            if not items or not doc_id:
                tot["sin_elementos"] += 1
                continue
            if not redo and done.get(doc_id) == index.version_uri:
                tot["ya_hechos"] += 1
                continue
            for it in items:
                it.candidates = index.search(it.text, it.kind, CANDIDATES)
            src = _source(cfg, bundle)
            try:
                text = text_fn(src, cfg.ocr_lang).text if src and src.is_file() else ""
            except Exception as exc:  # noqa: BLE001 - a document without text is coded from the names only
                log(f"aviso: sin texto para {rel}: {type(exc).__name__}")
                text = ""
            prompt = _prompt(text, items)
            tot["documentos"] += 1
            tot["elementos"] += len(items)
            tot["caracteres"] += len(prompt)
            if coder is None:
                continue
            cost = coder.usage.cost(model) if hasattr(coder, "usage") else None
            if max_cost_usd is not None and cost is not None and cost >= max_cost_usd:
                log(f"parado: coste estimado {cost:.2f} USD >= {max_cost_usd}")
                break
            try:
                answer = coder(prompt)
            except CredentialsError:
                raise
            except LlmError as exc:
                tot["errores"] += 1
                log(f"error en {rel}: {exc}")
                continue
            n = apply(bundle, items, answer, index.version_uri)
            for k, v in n.items():
                tot[k] += v
            bundle = fhir_build.validate(bundle)
            write_json(root, tuple(rel.parts), bundle)
            touched.add(rel.parts[0])
            done[doc_id] = index.version_uri
            done_path.write_text(json.dumps(done, indent=1))
    finally:
        for carpeta in sorted(touched):
            resumen.rebuild(cfg, cfg.personas[carpeta])
    if hasattr(coder, "usage"):
        tot["llamadas"] = coder.usage.calls
        tot["coste_usd"] = round(coder.usage.cost(model) or 0, 3)
    return tot


def estimate_cost(chars: int, docs: int, model: str) -> float | None:
    """Rough estimate: ~3.5 characters per token in, ~60 tokens out per item."""
    price = PRICES.get(model)
    if price is None:
        return None
    return (chars / 3.5 * price[0] + docs * 600 * price[1]) / 1e6

