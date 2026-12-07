"""One run: find new or changed documents, extract, verify, build FHIR, write."""
from __future__ import annotations

import json
import mimetypes
import signal
from contextlib import contextmanager
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from . import atc, fhir_build, text as textmod
from .config import Config
from .extraction import Extraction, chunks, merge, verify
from .llm import CredentialsError, Extractor, LlmError
from .scan import Candidate, scan, sha256_file
from .state import State
from .writer import write_json

MIN_TEXT_CHARS = 80
DOC_DEADLINE_S = 600   # wall-clock limit per document: no network or credential hang can block a run


class DocumentTimeout(TimeoutError):
    pass


@contextmanager
def _deadline(seconds: int):
    """SIGALRM-based wall-clock limit (main thread, POSIX).  Elsewhere it is a no-op."""
    try:
        previous = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(DocumentTimeout()))
    except ValueError:  # not in the main thread
        yield
        return
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
_YEAR = re.compile(r"^(19|20)\d\d$")


@dataclass
class Report:
    procesados: int = 0
    sin_cambios: int = 0
    duplicados: int = 0
    sin_datos: int = 0
    sin_texto: int = 0
    pendientes_ocr: list[str] = field(default_factory=list)
    errores: list[tuple[str, str]] = field(default_factory=list)
    descartados: int = 0
    escritos: list[str] = field(default_factory=list)
    parado_por_credenciales: str = ""
    huerfanos: list[str] = field(default_factory=list)
    carpetas_podadas: int = 0
    parado_por_coste: bool = False
    personas_tocadas: set[str] = field(default_factory=set)


def _still_draft(cfg: Config, rel_out: str) -> bool:
    """True if the generated file has not been approved by a person (approved files are never regenerated)."""
    try:
        bundle = json.loads((cfg.output_dir / rel_out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return not any(t.get("code") == "revisado" for e in bundle.get("entry", [])
                   for t in e.get("resource", {}).get("meta", {}).get("tag", []))


def _needs_work(entry: dict | None, cand: Candidate, cfg: Config, ocr_ok: bool, redo_discards: bool = False) -> bool:
    if (redo_discards and entry and entry.get("estado") == "ok" and entry.get("descartados", 0) > 0
            and "duplicado_de" not in entry and entry.get("size") == cand.size and entry.get("mtime_ns") == cand.mtime_ns):
        return _still_draft(cfg, entry["salida"])
    if entry is None or entry.get("size") != cand.size or entry.get("mtime_ns") != cand.mtime_ns:
        return True
    estado = entry.get("estado")
    if estado == "pendiente_ocr":
        return ocr_ok
    if estado == "error":
        return entry.get("intentos", 0) < cfg.max_attempts
    return False


def _year_folder(ext: Extraction, cand: Candidate) -> str:
    if ext.fecha:
        return ext.fecha[:4]
    for part in cand.rel.split("/")[1:-1]:
        if _YEAR.match(part):
            return part
    return "sin-fecha"


def run(cfg: Config, extractor: Extractor | None, state: State, *, limit: int | None = None,
        persona: str | None = None, text_fn: Callable = textmod.extract_text,
        ocr_ok: bool | None = None, now: datetime | None = None, max_cost_usd: float | None = None,
        redo_discards: bool = False, doc_deadline_s: int = DOC_DEADLINE_S, atc_lookup=None,
        progress: Callable[[str], None] = lambda s: None) -> Report:
    rep = Report()
    found = scan(cfg, persona)
    rep.carpetas_podadas = len(found.pruned_dirs)
    if ocr_ok is None:
        ocr_ok = textmod.ocr_available(cfg.ocr_lang)

    for cand in found.candidates:
        entry = state.files.get(cand.rel)
        if not _needs_work(entry, cand, cfg, ocr_ok, redo_discards):
            if entry and entry.get("estado") == "pendiente_ocr":
                rep.pendientes_ocr.append(cand.rel)
            rep.sin_cambios += 1
            continue
        if limit is not None and rep.procesados >= limit:
            break
        usage = getattr(extractor, "usage", None)
        spent = usage.cost(extractor.model) if usage is not None else None
        if max_cost_usd is not None and spent is not None and spent >= max_cost_usd:
            rep.parado_por_coste = True
            break
        sha = sha256_file(cand.path)
        base = {"sha256": sha, "size": cand.size, "mtime_ns": cand.mtime_ns}
        previous = state.by_hash(sha)
        if previous and previous[0] != cand.rel and previous[1].get("salida") != (entry or {}).get("salida"):
            state.files[cand.rel] = base | {"estado": "ok", "salida": previous[1]["salida"], "duplicado_de": previous[0]}
            rep.duplicados += 1
            continue
        if entry and entry.get("sha256") not in (None, sha) and entry.get("salida"):
            rep.huerfanos.append(entry["salida"])  # content changed: the old FHIR file is left for the user to review
        attempts = (entry or {}).get("intentos", 0) if (entry or {}).get("mtime_ns") == cand.mtime_ns else 0
        try:
            res = text_fn(cand.path, cfg.ocr_lang)
        except textmod.OcrUnavailable:
            state.files[cand.rel] = base | {"estado": "pendiente_ocr"}
            rep.pendientes_ocr.append(cand.rel)
            continue
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
            state.files[cand.rel] = base | {"estado": "error", "detalle": type(exc).__name__, "intentos": attempts + 1}
            rep.errores.append((cand.rel, type(exc).__name__))
            continue
        if len(res.text.strip()) < MIN_TEXT_CHARS:
            state.files[cand.rel] = base | {"estado": "sin_texto"}
            rep.sin_texto += 1
            continue
        if extractor is None:
            raise RuntimeError("se necesita el modelo local para procesar documentos")
        try:
            with _deadline(doc_deadline_s):
                if hasattr(extractor, "extract_document"):   # Bedrock: whole document (or page groups) per call
                    parts = [verify(raw, res.text) for raw in extractor.extract_document(cand.path, res)]
                else:                                         # local model: text chunks
                    parts = [verify(extractor.extract(c), c) for c in chunks(res.text, cfg.chunk_chars)]
                ext = merge(parts)
                rep.descartados += ext.descartados
                rep.procesados += 1
                if ext.empty():
                    state.files[cand.rel] = base | {"estado": "sin_datos"}
                    rep.sin_datos += 1
                    continue
                p = cfg.personas[cand.persona]
                ctype = mimetypes.guess_type(cand.path.name)[0] or "application/octet-stream"
                bundle = fhir_build.document_bundle(ext, p, sha, cand.rel, cand.size, fhir_build.sha1_b64(cand.path),
                                                    ctype, extractor.model, now)
                if atc_lookup is not None and atc.code_medications(bundle, atc_lookup):
                    bundle = fhir_build.validate(bundle)
                if cfg.auto_approve:
                    bundle = fhir_build.validate(fhir_build.mark(bundle, fhir_build.TAG_AUTO))
                name = f"{ext.fecha or 'sin-fecha'}_{ext.tipo}_{sha[:8]}.fhir.json"
                parts_out = (cand.persona, _year_folder(ext, cand), name)
                write_json(cfg.output_dir, parts_out, bundle)
                rel_out = "/".join(parts_out)
                if entry and entry.get("salida") and entry["salida"] != rel_out and entry["salida"] not in rep.huerfanos:
                    rep.huerfanos.append(entry["salida"])  # regenerated under a new name: the old draft is listed, not deleted
                state.files[cand.rel] = base | {"estado": "ok", "salida": rel_out, "descartados": ext.descartados,
                                                "revision": ext.descartados > 0, "modelo": extractor.model}
                rep.escritos.append(rel_out)
                rep.personas_tocadas.add(cand.persona)
                progress(f"{cand.persona}: {rel_out}")
        except CredentialsError as exc:
            rep.parado_por_credenciales = str(exc)   # every remaining call would fail: stop, keep the document pending
            break
        except Exception as exc:  # noqa: BLE001
            # our own LlmError messages never contain document text; other exceptions are reduced to their type
            detail = str(exc) if isinstance(exc, LlmError) else type(exc).__name__
            state.files[cand.rel] = base | {"estado": "error", "detalle": detail, "intentos": attempts + 1}
            rep.errores.append((cand.rel, type(exc).__name__))
        state.save()
    return rep
