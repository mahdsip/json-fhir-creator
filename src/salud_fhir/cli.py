"""Command line: salud-fhir init | escanear | ejecutar | resumen | aprobar | verificar-loinc."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from collections import Counter
from pathlib import Path

from . import atc, loinc, resumen, text as textmod
from .config import DEFAULT_CONFIG, Config, ConfigError, load
from .llm import Extractor, ollama_transport
from .pipeline import run
from .scan import scan
from .state import AlreadyRunning, State

TEMPLATE = """# salud-fhir: configuración PRIVADA (no va a git). Permisos 600.
source_dir = "{source}"
# output_dir = "{source}/FHIR"          # por defecto: salud/FHIR (dentro de la carpeta sincronizada)
# state_dir  = "~/.local/state/salud-fhir"  # fuera de la carpeta sincronizada

# motor = "bedrock"   # "ollama" (local, por defecto) o "bedrock" (AWS: el texto de los documentos sale del equipo)

[ollama]
url = "http://127.0.0.1:11434"
modelo = "glm4:9b"

[bedrock]
modelo = "eu.anthropic.claude-haiku-4-5-20251001-v1:0"
region = "eu-central-1"
# perfil = "nombre-del-perfil-de-aws"

[opciones]
extensiones = ["pdf", "jpg", "jpeg", "png", "tif", "tiff", "txt", "md"]
ocr_idioma = "spa"
# excluir_carpetas = ["Descargas"]

# Descomenta solo las carpetas que sean una persona. Los datos son opcionales.
{personas}
"""
PERSONA = '# [personas."{name}"]\n# nombre = ""\n# apellidos = ""\n# nacimiento = "AAAA-MM-DD"\n# sexo = "male"  # male | female | other | unknown\n# grupo_sanguineo = ""\n'


def _cfg(args) -> Config:
    return load(Path(args.config))


def cmd_init(args) -> int:
    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        print(f"No existe {source}", file=sys.stderr)
        return 2
    path = Path(args.config)
    if path.exists():
        print(f"Ya existe {path}; no lo sobrescribo.", file=sys.stderr)
        return 2
    folders = sorted(d.name for d in source.iterdir() if d.is_dir() and not d.name.startswith(".") and d.name != "FHIR")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(TEMPLATE.format(source=source, personas="\n".join(PERSONA.format(name=n) for n in folders)))
    print(f"Creado {path} con {len(folders)} carpetas detectadas. Edítalo: descomenta las que sean personas.")
    return 0


def cmd_escanear(args) -> int:
    cfg = _cfg(args)
    ocr = textmod.ocr_available(cfg.ocr_lang)
    with State(cfg.state_dir) as st:
        found = scan(cfg, args.persona)
        per: dict[str, Counter] = {}
        for c in found.candidates:
            e = st.files.get(c.rel)
            if e and e.get("size") == c.size and e.get("mtime_ns") == c.mtime_ns:
                key = e.get("estado", "?")
            else:
                key = "nuevo"
            per.setdefault(c.persona, Counter())[key] += 1
    print(f"OCR (tesseract + '{cfg.ocr_lang}'): {'disponible' if ocr else 'NO disponible'}")
    print(f"Carpetas descartadas por contener software de visor: {len(found.pruned_dirs)}")
    for i, p in enumerate(sorted(per), 1):
        print(f"  persona {i}: " + ", ".join(f"{k}={v}" for k, v in sorted(per[p].items())))
    print(f"Candidatos: {len(found.candidates)}")
    return 0


def _extractor(cfg: Config, model: str | None, motor: str | None = None):
    if (motor or cfg.motor) == "bedrock":
        from .bedrock import BedrockExtractor, bedrock_client
        return BedrockExtractor(bedrock_client(cfg.bedrock_profile, cfg.bedrock_region), model or cfg.bedrock_model)
    name = model or cfg.model
    try:
        tags = json.load(urllib.request.urlopen(cfg.ollama_url.rstrip("/") + "/api/tags", timeout=10))
    except OSError as exc:
        raise SystemExit(f"No puedo hablar con Ollama en {cfg.ollama_url}: {exc}") from exc
    if name not in {m["name"] for m in tags.get("models", [])}:
        raise SystemExit(f"El modelo {name} no está instalado en Ollama.")
    return Extractor(ollama_transport(cfg.ollama_url, cfg.llm_timeout_s), name)


def _atc_lookup(cfg: Config) -> "atc.AtcLookup | None":
    return atc.AtcLookup(atc.http_fetch(), cfg.state_dir / "atc_cache.json", cfg.atc_corrections) if cfg.atc else None


def cmd_ejecutar(args) -> int:
    cfg = _cfg(args)
    ext = None if args.dry_run else _extractor(cfg, args.modelo, args.motor)
    lookup = None if args.dry_run else _atc_lookup(cfg)
    try:
        with State(cfg.state_dir) as st:
            try:
                rep = run(cfg, ext, st, limit=args.limite, persona=args.persona, max_cost_usd=args.max_coste,
                          redo_discards=args.reprocesar_descartes, atc_lookup=lookup,
                          progress=print if args.verbose else lambda s: None)
            finally:
                if lookup:
                    lookup.save()
            for carpeta in sorted(rep.personas_tocadas):
                for f in resumen.rebuild(cfg, cfg.personas[carpeta]):
                    if args.verbose:
                        print("resumen:", f)
    except AlreadyRunning as exc:
        print(exc, file=sys.stderr)
        return 3
    print(f"procesados={rep.procesados} sin_cambios={rep.sin_cambios} duplicados={rep.duplicados} "
          f"sin_datos={rep.sin_datos} sin_texto={rep.sin_texto} pendientes_ocr={len(rep.pendientes_ocr)} "
          f"errores={len(rep.errores)} datos_descartados={rep.descartados} ficheros_nuevos={len(rep.escritos)} "
          f"posibles_huerfanos={len(rep.huerfanos)}")
    usage = getattr(ext, "usage", None)
    if rep.parado_por_credenciales:
        print(f"PARADO: {rep.parado_por_credenciales}. Renueva la sesión (p. ej. `aws login --profile PERFIL`) y vuelve a ejecutar.")
    if rep.parado_por_coste:
        print("PARADO: se alcanzó el coste máximo (--max-coste); vuelve a ejecutar para seguir donde se quedó")
    if usage is not None:
        cost = usage.cost(ext.model)
        print(f"bedrock: llamadas={usage.calls} tokens_entrada={usage.input_tokens} tokens_salida={usage.output_tokens} "
              f"coste_estimado={'%.4f $' % cost if cost is not None else 'desconocido'}")
    report = {"escritos": rep.escritos, "pendientes_ocr": rep.pendientes_ocr, "errores": rep.errores, "huerfanos": rep.huerfanos}
    fd = os.open(cfg.state_dir / "ultimo_informe.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return 4 if rep.parado_por_credenciales else 1 if rep.errores else 0


def cmd_resumen(args) -> int:
    cfg = _cfg(args)
    for carpeta, p in sorted(cfg.personas.items()):
        if args.persona and carpeta != args.persona:
            continue
        changed = resumen.rebuild(cfg, p)
        print(f"{len(changed)} ficheros de resumen actualizados")
    return 0


def cmd_aprobar(args) -> int:
    cfg = _cfg(args)
    n, personas = resumen.approve(cfg, Path(args.ruta), automatic=args.automatico)
    for carpeta in sorted(personas):
        resumen.rebuild(cfg, cfg.personas[carpeta])
    print(f"{n} ficheros marcados como {'aprobados automáticamente' if args.automatico else 'revisados'}")
    return 0


def _recode(args, do_atc: bool, do_loinc: bool) -> int:
    """Add missing codes to existing files (files reviewed by a person are left alone)."""
    cfg = _cfg(args)
    from .fhir_build import validate
    from .recode import code_observations
    from .writer import write_json
    lookup = atc.AtcLookup(atc.http_fetch(), cfg.state_dir / "atc_cache.json", cfg.atc_corrections) if do_atc else None
    root = cfg.output_dir
    files = changed = n_atc = n_loinc = n_units = skipped_reviewed = 0
    touched: set[str] = set()
    try:
        with State(cfg.state_dir):  # same lock as `ejecutar`: never two writers at once
            for f in sorted(root.rglob("*.fhir.json")):
                rel = f.relative_to(root)
                if rel.parts[0] not in cfg.personas or (args.persona and rel.parts[0] != args.persona):
                    continue
                if rel.parts[1] == resumen.SUMMARY_DIR:
                    continue
                bundle = json.loads(f.read_text(encoding="utf-8"))
                if any(t.get("code") == "revisado" for e in bundle.get("entry", [])
                       for t in e.get("resource", {}).get("meta", {}).get("tag", [])):
                    skipped_reviewed += 1
                    continue
                files += 1
                a = atc.code_medications(bundle, lookup) if lookup else 0
                lo, un = code_observations(bundle) if do_loinc else (0, 0)
                if (a or lo or un) and write_json(root, tuple(rel.parts), validate(bundle)):
                    changed += 1
                    n_atc, n_loinc, n_units = n_atc + a, n_loinc + lo, n_units + un
                    touched.add(rel.parts[0])
            for carpeta in sorted(touched):
                resumen.rebuild(cfg, cfg.personas[carpeta])
    except AlreadyRunning as exc:
        print(exc, file=sys.stderr)
        return 3
    finally:
        if lookup:
            lookup.save()
    print(f"ficheros revisados={files} modificados={changed} medicaciones_atc={n_atc} observaciones_loinc={n_loinc} "
          f"unidades_ucum={n_units} omitidos_por_revision_humana={skipped_reviewed}"
          + (f" consultas_cima={lookup.calls}" if lookup else ""))
    return 0


def cmd_codificar(args) -> int:
    return _recode(args, do_atc=True, do_loinc=True)


def cmd_atc(args) -> int:
    return _recode(args, do_atc=True, do_loinc=False)


def _apply_queue(cfg) -> bool:
    """Fetch and apply the Grafana verification queue; a failure is reported but does not stop the export."""
    from . import verificaciones
    try:
        queue = verificaciones.fetch(cfg, cfg.state_dir / "verificaciones.jsonl")
        res = verificaciones.apply(cfg, queue)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"cola de verificaciones: {exc}", file=sys.stderr)
        return False
    print(f"cola de verificaciones: {res.marked} documentos marcados como revisados, {res.already} ya lo estaban"
          + (f", {len(res.missing)} no encontrados" if res.missing else ""))
    return True
def cmd_verificaciones(args) -> int:
    cfg = _cfg(args)
    if not cfg.verify_queue:
        print("falta [grafana] cola en la configuración", file=sys.stderr)
        return 2
    return 0 if _apply_queue(cfg) else 1
def cmd_snomed_indice(args) -> int:
    from . import snomed
    cfg = _cfg(args)
    try:
        snomed.build_index(cfg.snomed_dir)
    except snomed.IndexMissing as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0
def cmd_codificar_snomed(args) -> int:
    """SNOMED CT codes for diagnoses, allergies and vaccines, and the clinical status of each diagnosis."""
    from . import codificar_snomed as cs, snomed
    from .llm import CredentialsError
    cfg = _cfg(args)
    try:
        index = snomed.Index(cfg.snomed_dir / snomed.INDEX_NAME)
    except snomed.IndexMissing as exc:
        print(exc, file=sys.stderr)
        return 2
    coder = None
    if not args.estimar:
        from .bedrock import bedrock_client
        coder = cs.Coder(bedrock_client(cfg.bedrock_profile, cfg.bedrock_region), cfg.bedrock_model)
    try:
        with State(cfg.state_dir):
            tot = cs.run(cfg, index, coder, persona=args.persona, redo=args.rehacer, max_cost_usd=args.max_coste)
    except AlreadyRunning as exc:
        print(exc, file=sys.stderr)
        return 3
    except CredentialsError as exc:
        print(exc, file=sys.stderr)
        return 4
    if args.estimar:
        est = cs.estimate_cost(tot["caracteres"], tot["documentos"], cfg.bedrock_model)
        tot["coste_estimado_usd"] = round(est, 2) if est is not None else None
    print(" ".join(f"{k}={v}" for k, v in tot.items()))
    return 1 if tot.get("errores") else 0
def cmd_exportar(args) -> int:
    """Rebuild the SQLite copy and, if configured, publish it (rsync over SSH) for the dashboards."""
    import subprocess
    from . import export
    cfg = _cfg(args)
    if cfg.verify_queue and not args.sin_cola:
        _apply_queue(cfg)          # first, so the new copy already has the documents verified in Grafana
    target = Path(args.salida) if args.salida else cfg.state_dir / "salud.sqlite"
    counts = export.build(cfg, target)
    print("sqlite:", target, " ".join(f"{k}={v}" for k, v in counts.items()))
    dest = args.publicar or cfg.sqlite_publish
    if dest:
        res = subprocess.run(["rsync", "-t", "--chmod=F600", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=15",
                              str(target), dest], capture_output=True, text=True, timeout=600)
        if res.returncode != 0:
            print(f"publicación fallida ({res.returncode}): {res.stderr.strip()[:200]}", file=sys.stderr)
            return 1
        print("publicado en", dest)
    return 0


def cmd_loinc(args) -> int:
    bad = loinc.verify_online()
    for code, ours, theirs in bad:
        print(f"{code}: tabla='{ours}' servidor='{theirs}'")
    print("Tabla LOINC correcta" if not bad else f"{len(bad)} diferencias")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="salud-fhir", description=__doc__)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="crea la configuración")
    s.add_argument("--source", required=True)
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("escanear", help="cuenta documentos nuevos y pendientes, sin procesar")
    s.add_argument("--persona")
    s.set_defaults(fn=cmd_escanear)
    s = sub.add_parser("ejecutar", help="procesa documentos nuevos o cambiados")
    s.add_argument("--limite", type=int, help="máximo de documentos a procesar")
    s.add_argument("--persona")
    s.add_argument("--modelo")
    s.add_argument("--reprocesar-descartes", action="store_true",
                   help="vuelve a procesar los documentos con datos descartados cuyo FHIR sigue sin aprobar")
    s.add_argument("--max-coste", type=float, help="con Bedrock: para al superar este coste estimado en USD")
    s.add_argument("--motor", choices=["ollama", "bedrock"], help="sustituye al motor de la configuración")
    s.add_argument("--dry-run", action="store_true", help="solo hash y texto; no llama al modelo")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(fn=cmd_ejecutar)
    s = sub.add_parser("resumen", help="reconstruye 00_Resumen_Clinico")
    s.add_argument("--persona")
    s.set_defaults(fn=cmd_resumen)
    s = sub.add_parser("aprobar", help="marca ficheros FHIR como revisados por una persona")
    s.add_argument("ruta")
    s.add_argument("--automatico", action="store_true",
                   help="marca como aprobado_auto (sin revisión humana) en vez de revisado; no toca lo ya revisado")
    s.set_defaults(fn=cmd_aprobar)
    s = sub.add_parser("codificar", help="añade los códigos que falten (LOINC, unidades UCUM y ATC) a los ficheros existentes")
    s.add_argument("--persona")
    s.set_defaults(fn=cmd_codificar)
    s = sub.add_parser("codificar-atc", help="añade códigos ATC (AEMPS/CIMA) a la medicación de los ficheros existentes")
    s.add_argument("--persona")
    s.set_defaults(fn=cmd_atc)
    s = sub.add_parser("exportar-sqlite", help="crea una copia SQLite de los FHIR (para Grafana) y la publica si está configurado")
    s.add_argument("--salida", help="fichero SQLite (por defecto, en la carpeta de estado)")
    s.add_argument("--publicar", help="destino rsync (p. ej. alias:fichero); por defecto [grafana] publicar")
    s.add_argument("--sin-cola", action="store_true", help="no aplica antes la cola de verificaciones ([grafana] cola)")
    s.set_defaults(fn=cmd_exportar)
    s = sub.add_parser("snomed-indice", help="crea el índice SNOMED CT local a partir de los paquetes RF2 ([snomed] carpeta)")
    s.set_defaults(fn=cmd_snomed_indice)
    s = sub.add_parser("codificar-snomed",
                       help="SNOMED CT de diagnósticos, alergias y vacunas, y estado de cada diagnóstico (Bedrock)")
    s.add_argument("--persona")
    s.add_argument("--estimar", action="store_true", help="solo cuenta documentos y estima el coste; no llama al modelo")
    s.add_argument("--rehacer", action="store_true", help="vuelve a codificar también los documentos ya hechos")
    s.add_argument("--max-coste", type=float, help="para al superar este coste estimado en USD")
    s.set_defaults(fn=cmd_codificar_snomed)
    s = sub.add_parser("aplicar-verificaciones",
                       help="marca como revisados los documentos verificados desde Grafana ([grafana] cola)")
    s.set_defaults(fn=cmd_verificaciones)
    s = sub.add_parser("verificar-loinc", help="compara la tabla LOINC con un servidor de terminología")
    s.set_defaults(fn=cmd_loinc)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
