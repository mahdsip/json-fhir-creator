"""Amazon Bedrock extractor (Converse API with a forced tool, so the answer is always structured JSON).

Text documents are sent as text.  Scans and photos are sent as images, together with the local OCR
text: the model reads the image, and `extraction.verify` still keeps only values that are literally
in that OCR text (conservative: an OCR misreading drops a value instead of inventing one).
"""
from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .llm import EXTRACTION_SCHEMA, SYSTEM_PROMPT, CredentialsError, LlmError
from .text import TextResult

# USD per million tokens with the EU regional profile (global price + 10 %).  Source: Anthropic pricing page.
PRICES = {
    "eu.anthropic.claude-haiku-4-5-20251001-v1:0": (1.10, 5.50),
    "eu.anthropic.claude-haiku-5-5": (0.11, 0.55),
}
MAX_IMAGES_PER_CALL = 20          # Converse limit
MAX_LONG_EDGE = 1568              # Claude downsizes larger images to this anyway
MAX_IMAGE_BYTES = 3_750_000       # Converse limit per image
CREDENTIAL_ERRORS = {"LoginRefreshRequired", "ExpiredTokenException", "ExpiredToken", "UnrecognizedClientException",
                     "NoCredentialsError", "TokenRetrievalError", "SSOTokenLoadError", "UnauthorizedSSOTokenError",
                     "InvalidSignatureException"}
IMAGE_FORMATS = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png"}
TOOL = "registrar_datos"
OCR_NOTE = ("Transcripción OCR automática de las imágenes (puede tener errores). Usa la imagen como fuente, "
            "pero copia cada nombre, valor y unidad exactamente como aparecen escritos:\n\n")


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    def cost(self, model: str) -> float | None:
        price = PRICES.get(model)
        return None if price is None else (self.input_tokens * price[0] + self.output_tokens * price[1]) / 1e6


def bedrock_client(profile: str | None, region: str, read_timeout_s: int = 120):
    import boto3
    from botocore.config import Config as BotoConfig
    session = boto3.Session(profile_name=profile or None, region_name=region)
    return session.client("bedrock-runtime", config=BotoConfig(
        read_timeout=read_timeout_s, connect_timeout=10, retries={"max_attempts": 4, "mode": "adaptive"}))


def _shrink(fmt: str, data: bytes) -> tuple[str, bytes]:
    """Downscale images over the size or edge limit (same detail as the model would see)."""
    import io

    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        if len(data) <= MAX_IMAGE_BYTES and max(im.size) <= MAX_LONG_EDGE:
            return fmt, data
        im = im.convert("RGB")
        im.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return "jpeg", out.getvalue()


def _render_pdf(path: Path, dpi: int, runner: Callable) -> list[tuple[str, bytes]]:
    with tempfile.TemporaryDirectory(prefix="salud-fhir-") as tmp:
        res = runner(["pdftoppm", "-r", str(dpi), "-jpeg", "-jpegopt", "quality=85", str(path), str(Path(tmp) / "p")],
                     capture_output=True, timeout=600, check=False)
        if res.returncode != 0:
            raise LlmError("no se pudieron renderizar las páginas del PDF")
        return [("jpeg", p.read_bytes()) for p in sorted(Path(tmp).glob("p*.jpg"))]


class BedrockExtractor:
    def __init__(self, client: Any, model: str, max_output_tokens: int = 16000, dpi: int = 150,
                 runner: Callable = subprocess.run):
        self._client, self.model, self._max_out, self._dpi, self._run = client, model, max_output_tokens, dpi, runner
        self.usage = Usage()

    def _images(self, path: Path) -> list[tuple[str, bytes]]:
        ext = path.suffix.lower().lstrip(".")
        if ext in IMAGE_FORMATS:
            images = [(IMAGE_FORMATS[ext], path.read_bytes())]
        elif ext == "pdf":
            images = _render_pdf(path, self._dpi, self._run)
        else:
            return []  # e.g. TIFF: only the OCR text is sent
        try:
            images = [_shrink(fmt, data) for fmt, data in images]
        except Exception:  # unreadable image
            raise LlmError("imagen ilegible") from None
        if any(len(data) > MAX_IMAGE_BYTES for _, data in images):
            raise LlmError("imagen demasiado grande para Bedrock")
        return images

    def extract_document(self, path: Path, text: TextResult) -> list[dict]:
        """One answer per call; scans with more than 20 pages are sent in groups of pages."""
        if text.method != "ocr":
            return [self._call([{"text": "Documento:\n\n" + text.text}])]
        images = self._images(path)
        if not images:
            return [self._call([{"text": OCR_NOTE + text.text}])]
        answers = []
        for i in range(0, len(images), MAX_IMAGES_PER_CALL):
            content = [{"image": {"format": fmt, "source": {"bytes": data}}} for fmt, data in images[i:i + MAX_IMAGES_PER_CALL]]
            content.append({"text": OCR_NOTE + text.text})
            answers.append(self._call(content))
        return answers

    def extract(self, text: str) -> dict:
        return self._call([{"text": "Documento:\n\n" + text}])

    def _call(self, content: list[dict]) -> dict:
        try:
            resp = self._client.converse(
                modelId=self.model,
                system=[{"text": SYSTEM_PROMPT}],
                messages=[{"role": "user", "content": content}],
                inferenceConfig={"maxTokens": self._max_out, "temperature": 0},
                toolConfig={"tools": [{"toolSpec": {"name": TOOL, "description": "Registra los datos extraídos del documento clínico.",
                                                    "inputSchema": {"json": EXTRACTION_SCHEMA}}}],
                            "toolChoice": {"tool": {"name": TOOL}}})
        except TimeoutError:
            raise                 # the per-document deadline: let the pipeline record it as such
        except Exception as exc:  # botocore errors: never include the request (it holds the document)
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
            if type(exc).__name__ in CREDENTIAL_ERRORS or code in CREDENTIAL_ERRORS:
                raise CredentialsError(f"Bedrock: credenciales caducadas o no válidas ({code or type(exc).__name__})") from None
            raise LlmError(f"Bedrock: {code or type(exc).__name__}") from None
        usage = resp.get("usage", {})
        self.usage.input_tokens += usage.get("inputTokens", 0)
        self.usage.output_tokens += usage.get("outputTokens", 0)
        self.usage.calls += 1
        if resp.get("stopReason") == "max_tokens":
            raise LlmError("Bedrock: respuesta cortada por el límite de tokens")
        for block in resp.get("output", {}).get("message", {}).get("content", []):
            if "toolUse" in block and isinstance(block["toolUse"].get("input"), dict):
                return block["toolUse"]["input"]
        raise LlmError("Bedrock: respuesta sin datos estructurados")
