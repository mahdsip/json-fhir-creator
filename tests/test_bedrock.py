from pathlib import Path

import pytest

from conftest import LAB_TEXT, LLM_ANSWER
from salud_fhir import pipeline
from salud_fhir.bedrock import BedrockExtractor
from salud_fhir.llm import LlmError
from salud_fhir.state import State
from salud_fhir.text import TextResult


class FakeBedrock:
    def __init__(self, answer=LLM_ANSWER, stop="tool_use"):
        self.answer, self.stop, self.requests = answer, stop, []

    def converse(self, **req):
        self.requests.append(req)
        return {"stopReason": self.stop, "usage": {"inputTokens": 1000, "outputTokens": 200},
                "output": {"message": {"content": [{"toolUse": {"name": "registrar_datos", "input": self.answer}}]}}}


def test_text_document_is_sent_as_text_with_forced_tool():
    fake = FakeBedrock()
    ex = BedrockExtractor(fake, "eu.anthropic.claude-haiku-4-5-20251001-v1:0")
    out = ex.extract_document(Path("a.pdf"), TextResult(LAB_TEXT, "pdftotext"))
    req = fake.requests[0]
    assert out == [LLM_ANSWER]
    assert req["toolConfig"]["toolChoice"] == {"tool": {"name": "registrar_datos"}}
    assert [list(b) for b in req["messages"][0]["content"]] == [["text"]]
    assert req["inferenceConfig"]["temperature"] == 0


def test_image_is_sent_with_its_ocr_text(tmp_path):
    img = tmp_path / "foto.jpg"
    from PIL import Image
    Image.new("RGB", (10, 10)).save(img, "JPEG")
    fake = FakeBedrock()
    BedrockExtractor(fake, "m").extract_document(img, TextResult("texto ocr", "ocr"))
    content = fake.requests[0]["messages"][0]["content"]
    assert content[0]["image"]["format"] == "jpeg" and content[0]["image"]["source"]["bytes"] == img.read_bytes()
    assert "texto ocr" in content[1]["text"]


def test_scanned_pdf_pages_are_grouped_by_20(tmp_path):
    pdf = tmp_path / "escaneo.pdf"
    pdf.write_bytes(b"%PDF")

    def fake_pdftoppm(cmd, **kw):
        out = Path(cmd[-1])
        from PIL import Image
        for i in range(45):
            Image.new("RGB", (10, 10)).save(out.parent / f"p-{i:02d}.jpg", "JPEG")
        return type("R", (), {"returncode": 0})()

    fake = FakeBedrock()
    answers = BedrockExtractor(fake, "m", runner=fake_pdftoppm).extract_document(pdf, TextResult("ocr", "ocr"))
    assert len(answers) == 3 and [sum("image" in b for b in r["messages"][0]["content"]) for r in fake.requests] == [20, 20, 5]


def test_truncated_answer_and_errors_raise_without_leaking_the_document():
    with pytest.raises(LlmError, match="límite"):
        BedrockExtractor(FakeBedrock(stop="max_tokens"), "m").extract("x")

    class Boom:
        def converse(self, **req):
            raise RuntimeError("SECRETO " + req["messages"][0]["content"][0]["text"])

    with pytest.raises(LlmError) as err:
        BedrockExtractor(Boom(), "m").extract("Hemoglobina 13,5")
    assert "Hemoglobina" not in str(err.value) and err.value.__cause__ is None


def test_usage_and_cost():
    ex = BedrockExtractor(FakeBedrock(), "eu.anthropic.claude-haiku-4-5-20251001-v1:0")
    ex.extract("x")
    ex.extract("y")
    assert (ex.usage.calls, ex.usage.input_tokens, ex.usage.output_tokens) == (2, 2000, 400)
    assert ex.usage.cost(ex.model) == pytest.approx((2000 * 1.10 + 400 * 5.50) / 1e6)
    assert ex.usage.cost("desconocido") is None


def test_pipeline_uses_whole_document_with_bedrock(cfg):
    fake = FakeBedrock()
    with State(cfg.state_dir) as st:
        rep = pipeline.run(cfg, BedrockExtractor(fake, "m"), st, ocr_ok=False)
        assert st.files["PersonaA/2025/analitica.txt"]["modelo"] == "m"
    assert rep.procesados == 1 and len(fake.requests) == 1 and len(rep.escritos) == 1


def test_run_stops_at_cost_cap(cfg):
    for i in range(3):
        (cfg.source_dir / "PersonaA" / "2025" / f"otro{i}.txt").write_text(LAB_TEXT + f"\nnota {i}\n", encoding="utf-8")
    fake = FakeBedrock()
    ex = BedrockExtractor(fake, "eu.anthropic.claude-haiku-4-5-20251001-v1:0")   # 1000 in + 200 out = 0.0022 $ per call
    with State(cfg.state_dir) as st:
        rep = pipeline.run(cfg, ex, st, ocr_ok=False, max_cost_usd=0.004)
    assert rep.parado_por_coste and len(fake.requests) == 2


def test_expired_credentials_stop_the_run_without_marking_documents(cfg):
    from salud_fhir.llm import CredentialsError

    class Expired:
        def converse(self, **req):
            exc = RuntimeError("expired")
            exc.response = {"Error": {"Code": "ExpiredTokenException"}}
            raise exc

    with pytest.raises(CredentialsError):
        BedrockExtractor(Expired(), "m").extract("x")
    (cfg.source_dir / "PersonaA" / "2025" / "otra.txt").write_text(LAB_TEXT + "\notra\n", encoding="utf-8")
    with State(cfg.state_dir) as st:
        rep = pipeline.run(cfg, BedrockExtractor(Expired(), "m"), st, ocr_ok=False)
        assert rep.parado_por_credenciales and not rep.errores and "PersonaA/2025/analitica.txt" not in st.files


def test_a_hanging_call_is_cut_by_the_document_deadline(cfg):
    import time

    class Hang:
        def converse(self, **req):
            time.sleep(30)

    with State(cfg.state_dir) as st:
        t = time.monotonic()
        rep = pipeline.run(cfg, BedrockExtractor(Hang(), "m"), st, ocr_ok=False, doc_deadline_s=1)
    assert time.monotonic() - t < 5 and rep.errores == [("PersonaA/2025/analitica.txt", "DocumentTimeout")]


def test_large_images_are_downscaled(tmp_path):
    import io

    from PIL import Image
    big = tmp_path / "foto.png"
    Image.new("RGB", (4000, 3000), "white").save(big)
    fake = FakeBedrock()
    BedrockExtractor(fake, "m").extract_document(big, TextResult("texto ocr", "ocr"))
    img = fake.requests[0]["messages"][0]["content"][0]["image"]
    with Image.open(io.BytesIO(img["source"]["bytes"])) as im:
        assert img["format"] == "jpeg" and max(im.size) == 1568


def test_small_images_are_sent_unchanged(tmp_path):
    from PIL import Image
    small = tmp_path / "foto.png"
    Image.new("RGB", (800, 600), "white").save(small)
    fake = FakeBedrock()
    BedrockExtractor(fake, "m").extract_document(small, TextResult("texto ocr", "ocr"))
    assert fake.requests[0]["messages"][0]["content"][0]["image"]["source"]["bytes"] == small.read_bytes()
