"""Verification of what the LLM extracted against the document text.

The model only proposes.  Every item is kept only if its literal text is in the
document; numbers are parsed by code, dates are re-checked in the text, and
whatever fails goes to `discarded` (counted, never written as data).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import loinc
from .textutil import date_renderings, fold
from .units import normalize_unit, parse_value

DOC_TYPES = {"analitica", "informe_clinico", "receta", "vacunacion", "imagen_diagnostica", "alta_hospitalaria", "otro"}


@dataclass
class Obs:
    nombre: str
    valor_texto: str
    numero: float | None
    comparador: str | None
    unidad_texto: str
    unidad_ucum: str | None
    ref_min: float | None
    ref_max: float | None
    ref_texto: str


@dataclass
class Extraction:
    tipo: str = "otro"
    fecha: str | None = None
    observaciones: list[Obs] = field(default_factory=list)
    diagnosticos: list[dict] = field(default_factory=list)
    medicacion: list[dict] = field(default_factory=list)
    alergias: list[dict] = field(default_factory=list)
    vacunas: list[dict] = field(default_factory=list)
    descartados: int = 0

    def empty(self) -> bool:
        return not (self.observaciones or self.diagnosticos or self.medicacion or self.alergias or self.vacunas)


def _in_text(literal: str, folded_text: str) -> bool:
    lit = fold(literal)
    return bool(lit) and lit in folded_text


NAME_WINDOW = 80  # max characters between consecutive words of a test name (columns / line breaks of a layout)


def _name_in_text(name: str, folded_text: str) -> bool:
    """A test name is accepted if it is literally in the text, or without a parenthetical the model
    added ("Hemoglobina (Hb)"), or with all its words in the same order and close together (a name
    split by a line break or a table column).  Values are never matched this loosely."""
    if _in_text(name, folded_text):
        return True
    bare = re.sub(r"\s*\([^)]*\)", " ", name).strip()
    if bare and bare != name and _in_text(bare, folded_text):
        return True
    words = fold(bare or name).split()
    if len(words) < 2:
        return False
    gap = r"(?!\w).{0,%d}?(?<!\w)" % NAME_WINDOW
    pattern = r"(?<!\w)" + gap.join(re.escape(w) for w in words) + r"(?!\w)"
    return re.search(pattern, folded_text) is not None


def _date_in_text(iso: str | None, raw_text: str) -> str | None:
    if not iso:
        return None
    flat = re.sub(r"\s+", " ", raw_text.casefold())
    return iso if any(r.casefold() in flat for r in date_renderings(iso)) else None


def _value_in_text(valor: str, text: str) -> bool:
    """Whole-token match: '13,5' must not be found inside '113,55'."""
    flat = text.replace("\u00a0", " ")
    if re.fullmatch(r"[<>=≤≥]*\s*[+-]?\d[\d.,]*", valor):
        return re.search(r"(?<![\d.,])" + re.escape(valor) + r"(?![\d]|[.,]\d)", flat) is not None
    return fold(valor) in fold(flat)


def _num(s: str | None, unit: str | None = None) -> float | None:
    parsed = parse_value(s or "", unit) if s else None
    return parsed[0] if parsed else None


def _items(raw: dict, key: str, out: "Extraction") -> list[dict]:
    """The list under `key`, keeping only objects (malformed items are counted as discarded)."""
    value = raw.get(key) or []
    if not isinstance(value, list):
        out.descartados += 1
        return []
    good = []
    for it in value:
        if isinstance(it, dict):
            good.append({k: ("" if v is None else v if isinstance(v, str) else str(v)) for k, v in it.items()})
        else:
            out.descartados += 1
    return good


def verify(raw: dict, text: str) -> Extraction:
    ft = fold(text)
    out = Extraction()
    tipo = raw.get("tipo_documento") if isinstance(raw, dict) else None
    out.tipo = tipo if tipo in DOC_TYPES else "otro"
    fecha = raw.get("fecha_documento") if isinstance(raw, dict) else None
    out.fecha = _date_in_text(fecha if isinstance(fecha, str) else None, text)

    if not isinstance(raw, dict):
        out.descartados += 1
        return out
    for o in _items(raw, "observaciones", out):
        nombre, valor = (o.get("nombre") or "").strip(), (o.get("valor") or "").strip()
        unidad = (o.get("unidad") or "").strip()
        if not (_name_in_text(nombre, ft) and valor and _value_in_text(valor, text)):
            out.descartados += 1
            continue
        if unidad and not _in_text(unidad, ft):
            unidad = ""  # unit not literally present: keep the value, drop the unit
            out.descartados += 1
        ucum = normalize_unit(unidad)
        parsed = parse_value(valor, ucum)
        out.observaciones.append(Obs(
            nombre=nombre, valor_texto=valor, numero=parsed[0] if parsed else None,
            comparador=parsed[1] if parsed else None, unidad_texto=unidad, unidad_ucum=ucum,
            ref_min=_num(o.get("ref_min"), ucum), ref_max=_num(o.get("ref_max"), ucum),
            ref_texto=(o.get("ref_texto") or "").strip()))

    def keep(items, key, shape):
        for it in items:
            name = (it.get(key) or "").strip()
            if not _in_text(name, ft):
                out.descartados += 1
                continue
            yield {k: (it.get(k) or "").strip() for k in shape} | {key: name}

    out.diagnosticos = [d | {"fecha": _date_in_text(d["fecha"], text)} for d in keep(_items(raw, "diagnosticos", out), "texto", ("texto", "fecha"))]
    out.medicacion = list(keep(_items(raw, "medicacion", out), "nombre", ("nombre", "dosis", "pauta")))
    out.alergias = list(keep(_items(raw, "alergias", out), "sustancia", ("sustancia", "reaccion")))
    out.vacunas = [v | {"fecha": _date_in_text(v["fecha"], text)} for v in keep(_items(raw, "vacunas", out), "nombre", ("nombre", "fecha"))]
    # reaction / dose / schedule are free text: keep them only when literally present
    for lst, fields in ((out.medicacion, ("dosis", "pauta")), (out.alergias, ("reaccion",))):
        for item in lst:
            for f in fields:
                if item.get(f) and not _in_text(item[f], ft):
                    item[f] = ""
                    out.descartados += 1
    return out


def merge(parts: list[Extraction]) -> Extraction:
    """Combine the extractions of several chunks of one document, without duplicates."""
    out = Extraction()
    seen: set = set()

    def add(lst, item, key):
        k = (key, fold(str(item if isinstance(item, str) else key)))
        if k not in seen:
            seen.add(k)
            lst.append(item)

    for p in parts:
        out.descartados += p.descartados
        if out.fecha is None:
            out.fecha = p.fecha
        if out.tipo == "otro":
            out.tipo = p.tipo
        for o in p.observaciones:
            k = ("obs", fold(o.nombre), o.valor_texto)
            if k not in seen:
                seen.add(k)
                out.observaciones.append(o)
        for d in p.diagnosticos:
            add(out.diagnosticos, d, "dx:" + d["texto"])
        for m in p.medicacion:
            add(out.medicacion, m, "med:" + m["nombre"])
        for a in p.alergias:
            add(out.alergias, a, "al:" + a["sustancia"])
        for v in p.vacunas:
            add(out.vacunas, v, "vac:" + v["nombre"] + (v.get("fecha") or ""))
    # The model is unreliable at naming the document type: three known lab tests make it a lab report.
    if sum(1 for o in out.observaciones if loinc.lookup(o.nombre, o.unidad_ucum)) >= 3:
        out.tipo = "analitica"
    return out


def chunks(text: str, max_chars: int) -> list[str]:
    """Split on page breaks (form feed) first, then on blank lines, to stay under max_chars."""
    pieces: list[str] = []
    for page in text.split("\f"):
        if len(page) <= max_chars:
            pieces.append(page)
            continue
        buf = ""
        for para in re.split(r"\n\s*\n", page):
            while len(para) > max_chars:
                pieces.append(para[:max_chars])
                para = para[max_chars:]
            if len(buf) + len(para) + 2 > max_chars and buf:
                pieces.append(buf)
                buf = ""
            buf += para + "\n\n"
        if buf.strip():
            pieces.append(buf)
    out, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) > max_chars:
            out.append(cur)
            cur = ""
        cur += p + "\n"
    if cur.strip():
        out.append(cur)
    return [c for c in out if c.strip()]
