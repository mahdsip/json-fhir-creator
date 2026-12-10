"""Configuration: a TOML file outside the repository (real values never go to git)."""
from __future__ import annotations

import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".config" / "salud-fhir" / "config.toml"
DEFAULT_STATE = Path.home() / ".local" / "state" / "salud-fhir"
DEFAULT_EXTENSIONS = ("pdf", "jpg", "jpeg", "png", "tif", "tiff", "txt", "md")
_NAMESPACE = uuid.UUID("6f1c2a52-6f0e-4b6e-9f55-3f2c0f4e7a10")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Persona:
    carpeta: str
    id: str
    nombre: str = ""
    apellidos: str = ""
    nacimiento: str = ""
    sexo: str = ""            # male | female | other | unknown
    grupo_sanguineo: str = ""  # free text, e.g. "A+"


@dataclass(frozen=True)
class Config:
    source_dir: Path
    output_dir: Path
    state_dir: Path
    personas: dict[str, Persona]
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "glm4:9b"
    extensions: tuple[str, ...] = DEFAULT_EXTENSIONS
    ocr_lang: str = "spa"
    chunk_chars: int = 8000
    llm_timeout_s: int = 300
    max_attempts: int = 3
    skip_dirs: tuple[str, ...] = field(default_factory=tuple)
    motor: str = "ollama"                     # "ollama" (local) | "bedrock" (AWS)
    bedrock_model: str = "eu.anthropic.claude-haiku-4-5-20251001-v1:0"
    bedrock_region: str = "eu-central-1"
    bedrock_profile: str = ""
    auto_approve: bool = False                # true: los FHIR salen "final" con la etiqueta aprobado_auto
    atc: bool = True                          # códigos ATC de la medicación (consulta pública a la AEMPS)
    atc_corrections: dict[str, str] = field(default_factory=dict)   # nombre mal escrito -> nombre correcto
    sqlite_publish: str = ""                  # destino rsync de la copia SQLite (Grafana), p. ej. "alias:salud.sqlite"
    snomed_dir: Path = Path.home() / ".local/share/salud-fhir/snomed"   # paquetes RF2 e índice (fuera del repo: licencia)
    verify_queue: str = ""                    # origen rsync de la cola de verificaciones de Grafana, p. ej. "alias:verificaciones.jsonl"


def persona_id(carpeta: str) -> str:
    """Stable, opaque id: references in the FHIR files do not reveal names."""
    return "p-" + uuid.uuid5(_NAMESPACE, carpeta).hex[:16]


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def load(path: Path = DEFAULT_CONFIG) -> Config:
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"No existe la configuración {path}. Ejecuta `salud-fhir init`.") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Configuración inválida en {path}: {exc}") from exc

    if "source_dir" not in raw:
        raise ConfigError("Falta `source_dir` (la carpeta salud).")
    source = Path(raw["source_dir"]).expanduser()
    if not source.is_dir():
        raise ConfigError(f"`source_dir` no existe: {source}")
    output = Path(raw.get("output_dir") or source / "FHIR").expanduser()
    state = Path(raw.get("state_dir") or DEFAULT_STATE).expanduser()
    if not _inside(output, source) or output.resolve() == source.resolve():
        raise ConfigError("`output_dir` debe ser una subcarpeta de `source_dir` (p. ej. salud/FHIR).")
    if _inside(state, source):
        raise ConfigError("`state_dir` no puede estar dentro de la carpeta sincronizada: guarda hashes y rutas.")

    personas: dict[str, Persona] = {}
    for carpeta, p in (raw.get("personas") or {}).items():
        if "/" in carpeta or carpeta in ("", ".", "..") or carpeta.lower() == output.name.lower():
            raise ConfigError(f"Nombre de carpeta de persona no válido: {carpeta!r}")
        personas[carpeta] = Persona(
            carpeta=carpeta, id=persona_id(carpeta), nombre=p.get("nombre", ""), apellidos=p.get("apellidos", ""),
            nacimiento=p.get("nacimiento", ""), sexo=p.get("sexo", ""), grupo_sanguineo=p.get("grupo_sanguineo", ""),
        )
    if not personas:
        raise ConfigError("Define al menos una persona en [personas.<carpeta>].")

    ollama = raw.get("ollama", {})
    bedrock = raw.get("bedrock", {})
    motor = raw.get("motor", "ollama")
    if motor not in ("ollama", "bedrock"):
        raise ConfigError("`motor` debe ser \"ollama\" o \"bedrock\".")
    opts = raw.get("opciones", {})
    return Config(
        source_dir=source, output_dir=output, state_dir=state, personas=personas,
        ollama_url=ollama.get("url", "http://127.0.0.1:11434"),
        model=ollama.get("modelo", "glm4:9b"),
        extensions=tuple(e.lower().lstrip(".") for e in opts.get("extensiones", DEFAULT_EXTENSIONS)),
        ocr_lang=opts.get("ocr_idioma", "spa"),
        chunk_chars=int(opts.get("trozo_caracteres", 8000)),
        llm_timeout_s=int(opts.get("timeout_llm_s", 300)),
        max_attempts=int(opts.get("max_intentos", 3)),
        skip_dirs=tuple(opts.get("excluir_carpetas", ())),
        motor=motor,
        bedrock_model=bedrock.get("modelo", "eu.anthropic.claude-haiku-4-5-20251001-v1:0"),
        bedrock_region=bedrock.get("region", "eu-central-1"),
        bedrock_profile=bedrock.get("perfil", ""),
        auto_approve=bool(opts.get("aprobacion_automatica", False)),
        atc=bool(opts.get("codigos_atc", True)),
        atc_corrections={str(k): str(v) for k, v in ((raw.get("atc") or {}).get("correcciones") or {}).items()},
        sqlite_publish=str((raw.get("grafana") or {}).get("publicar", "")),
        verify_queue=str((raw.get("grafana") or {}).get("cola", "")),
        snomed_dir=Path((raw.get("snomed") or {}).get("carpeta", "~/.local/share/salud-fhir/snomed")).expanduser(),
    )
