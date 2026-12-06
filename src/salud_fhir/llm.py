"""Local LLM client (Ollama /api/chat with a JSON schema).  Nothing leaves the machine."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from typing import Any, Callable

Transport = Callable[[dict], dict]

SYSTEM_PROMPT = (
    "Eres un asistente que extrae datos de documentos clínicos en español para el archivo médico de una familia. "
    "Reglas estrictas:\n"
    "1. Extrae SOLO lo que está escrito en el texto. No inventes, no deduzcas, no interpretes, no diagnostiques.\n"
    "2. Copia los nombres, valores y unidades EXACTAMENTE como aparecen escritos (texto literal).\n"
    "3. Si un dato no aparece, deja el campo vacío o la lista vacía.\n"
    "4. fecha_documento: la fecha de realización o emisión del documento, en formato AAAA-MM-DD.\n"
    "5. observaciones: resultados medidos (analíticas, constantes vitales). Un elemento por resultado, con su "
    "valor, su unidad y su rango de referencia si lo trae.\n"
    "6. No copies datos de identificación del paciente (nombre, DNI, dirección, teléfono)."
)

_STR = {"type": "string"}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


EXTRACTION_SCHEMA: dict[str, Any] = _obj(
    {
        "tipo_documento": {"type": "string", "enum": ["analitica", "informe_clinico", "receta", "vacunacion",
                                                      "imagen_diagnostica", "alta_hospitalaria", "otro"]},
        "fecha_documento": _STR,
        "observaciones": {"type": "array", "items": _obj(
            {"nombre": _STR, "valor": _STR, "unidad": _STR, "ref_min": _STR, "ref_max": _STR, "ref_texto": _STR},
            ["nombre", "valor"])},
        "diagnosticos": {"type": "array", "items": _obj({"texto": _STR, "fecha": _STR}, ["texto"])},
        "medicacion": {"type": "array", "items": _obj({"nombre": _STR, "dosis": _STR, "pauta": _STR}, ["nombre"])},
        "alergias": {"type": "array", "items": _obj({"sustancia": _STR, "reaccion": _STR}, ["sustancia"])},
        "vacunas": {"type": "array", "items": _obj({"nombre": _STR, "fecha": _STR}, ["nombre"])},
    },
    ["tipo_documento", "observaciones", "diagnosticos", "medicacion", "alergias", "vacunas"],
)


_ITEM = re.compile(r'\{[^{}]*\}')
LOOP_REPEATS = 4


def looping(partial: str, repeats: int = LOOP_REPEATS) -> bool:
    """True when the last `repeats` complete JSON objects in the output are identical (a generation loop)."""
    items = _ITEM.findall(partial[-6000:])
    return len(items) >= repeats and len(set(items[-repeats:])) == 1


def ollama_transport(base_url: str, timeout_s: int) -> Transport:
    """Streams the answer so a looping model is stopped as soon as it starts repeating itself."""
    def send(payload: dict) -> dict:
        body = dict(payload, stream=True)
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/chat", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        parts: list[str] = []
        deadline = time.monotonic() + timeout_s   # total time, not only the socket timeout
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - fixed local URL
            for line in resp:
                if not line.strip():
                    continue
                msg = json.loads(line)
                parts.append(msg.get("message", {}).get("content", ""))
                if msg.get("done"):
                    return {"message": {"content": "".join(parts)}, "done_reason": msg.get("done_reason")}
                if len(parts) % 20 == 0 and looping("".join(parts)):
                    return {"message": {"content": "".join(parts)}, "done_reason": "loop"}
                if time.monotonic() > deadline:
                    return {"message": {"content": "".join(parts)}, "done_reason": "timeout"}
        return {"message": {"content": "".join(parts)}, "done_reason": "incomplete"}
    return send


class LlmError(RuntimeError):
    pass


class CredentialsError(LlmError):
    """The cloud credentials expired or are missing: the whole run must stop (every call would fail)."""


class Extractor:
    def __init__(self, transport: Transport, model: str, attempts: int = 2, num_ctx: int = 8192, max_output_tokens: int = 4096):
        self._send, self.model, self._attempts, self._num_ctx = transport, model, attempts, num_ctx
        self._max_out = max_output_tokens

    def extract(self, text: str) -> dict:
        payload = {
            "model": self.model, "stream": False, "format": EXTRACTION_SCHEMA,
            "options": {"temperature": 0, "num_ctx": self._num_ctx, "num_predict": self._max_out},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": "Documento:\n\n" + text}],
        }
        last: Exception | None = None
        for _ in range(self._attempts):
            try:
                resp = self._send(payload)
                if resp.get("done_reason") in ("length", "loop", "timeout"):
                    # A runaway generation: retrying at temperature 0 would loop again.
                    raise LlmError(f"el modelo no terminó ({resp.get('done_reason')}: bucle, límite de tokens o de tiempo)")
                data = json.loads(resp["message"]["content"])
                if isinstance(data, dict):
                    return data
            except (KeyError, ValueError, OSError) as exc:  # bad JSON or connection problem
                last = exc
        raise LlmError(f"el modelo no devolvió un JSON válido ({type(last).__name__})")
