from conftest import LAB_TEXT, LLM_ANSWER
from salud_fhir.extraction import chunks, merge, verify


def test_verify_keeps_only_what_is_in_the_text():
    ex = verify(LLM_ANSWER, LAB_TEXT)
    names = [o.nombre for o in ex.observaciones]
    assert names == ["Hemoglobina", "Leucocitos", "Glucosa", "Colesterol total"]   # no Ferritina, no partial '9'
    assert [a["sustancia"] for a in ex.alergias] == ["Penicilina"]
    assert ex.descartados >= 3
    assert ex.fecha == "2025-04-12"
    assert ex.vacunas[0]["fecha"] == "2019-05-03"


def test_numbers_are_parsed_by_code():
    ex = verify(LLM_ANSWER, LAB_TEXT)
    by = {o.nombre: o for o in ex.observaciones}
    assert by["Hemoglobina"].numero == 13.5 and by["Hemoglobina"].unidad_ucum == "g/dL"
    assert by["Leucocitos"].numero == 11200 and by["Leucocitos"].ref_max == 10000


def test_date_not_in_text_is_dropped():
    raw = dict(LLM_ANSWER, fecha_documento="2024-01-01")
    assert verify(raw, LAB_TEXT).fecha is None


def test_unit_not_in_text_is_dropped_but_value_kept():
    raw = dict(LLM_ANSWER, observaciones=[{"nombre": "Glucosa", "valor": "92", "unidad": "mmol/L"}])
    o = verify(raw, LAB_TEXT).observaciones[0]
    assert o.unidad_texto == "" and o.numero == 92


def test_merge_removes_duplicates():
    a = verify(LLM_ANSWER, LAB_TEXT)
    m = merge([a, verify(LLM_ANSWER, LAB_TEXT)])
    assert len(m.observaciones) == len(a.observaciones) and len(m.alergias) == 1


def test_chunks_respect_the_limit_and_keep_all_text():
    text = "\f".join(("línea " * 50 + "\n\n") * 6 for _ in range(4))
    parts = chunks(text, 1000)
    assert all(len(p) <= 1100 for p in parts)
    assert sum(p.count("línea") for p in parts) == text.count("línea")


def test_document_type_is_set_by_code_when_three_known_tests():
    from salud_fhir.extraction import verify as v
    raw = dict(LLM_ANSWER, tipo_documento="receta")
    assert merge([v(raw, LAB_TEXT)]).tipo == "analitica"


def test_runaway_model_output_is_not_retried():
    import pytest
    from salud_fhir.llm import Extractor, LlmError
    calls = []

    def looping(payload):
        calls.append(payload)
        assert payload["options"]["num_predict"] > 0   # output is always capped
        return {"message": {"content": '{"observaciones": ['}, "done_reason": "length"}

    with pytest.raises(LlmError, match="bucle"):
        Extractor(looping, "m", attempts=3).extract("texto")
    assert len(calls) == 1


def test_loop_detector():
    from salud_fhir.llm import looping
    item = '{"nombre": "Glucosa", "valor": "92"}, '
    assert looping('{"observaciones": [' + item * 5)
    assert not looping('{"observaciones": [' + item + '{"nombre": "Urea", "valor": "30"}, ' + item)


def test_stream_transport_stops_on_loop(monkeypatch):
    import io
    import json as j
    from salud_fhir import llm
    item = '{"nombre": "X", "valor": "1"}, '
    lines = [j.dumps({"message": {"content": item}, "done": False}).encode() + b"\n" for _ in range(200)]
    read = []

    class Resp(io.BytesIO):
        def __iter__(self):
            for ln in lines:
                read.append(ln)
                yield ln

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda req, timeout: Resp())
    out = llm.ollama_transport("http://x", 5)({"model": "m"})
    assert out["done_reason"] == "loop" and len(read) < 50


def test_name_split_by_layout_or_with_added_parenthesis_is_accepted():
    from salud_fhir.extraction import verify as v
    text = "BIOQUIMICA\nColesterol          245 mg/dL\n                    HDL     52 mg/dL\nHemoglobina 13,5 g/dL\n" + "relleno " * 20
    raw = {"tipo_documento": "analitica", "observaciones": [
        {"nombre": "Colesterol HDL", "valor": "52", "unidad": "mg/dL"},          # words split by a column
        {"nombre": "Hemoglobina (Hb)", "valor": "13,5", "unidad": "g/dL"},       # parenthesis added by the model
        {"nombre": "Colesterol LDL", "valor": "52", "unidad": "mg/dL"},          # 'LDL' is not in the text
        {"nombre": "Ferritina", "valor": "245", "unidad": "mg/dL"}]}             # invented name, real value
    ex = v(raw, text)
    assert [o.nombre for o in ex.observaciones] == ["Colesterol HDL", "Hemoglobina (Hb)"]


def test_name_words_too_far_apart_are_rejected():
    from salud_fhir.extraction import _name_in_text
    from salud_fhir.textutil import fold
    far = fold("Colesterol " + "x" * 200 + " HDL")
    assert not _name_in_text("Colesterol HDL", far)
    assert not _name_in_text("HDL Colesterol", fold("Colesterol HDL"))   # order matters


def test_malformed_model_output_is_discarded_not_crashing():
    from salud_fhir.extraction import verify as v
    raw = dict(LLM_ANSWER, observaciones=["Hemoglobina 13,5", {"nombre": "Glucosa", "valor": 92, "unidad": "mg/dL"}],
               medicacion="Ibuprofeno", alergias=None, vacunas=[{"nombre": "Tétanos", "fecha": None}])
    ex = v(raw, LAB_TEXT)
    assert [o.nombre for o in ex.observaciones] == ["Glucosa"] and ex.observaciones[0].numero == 92
    assert ex.medicacion == [] and ex.alergias == [] and ex.vacunas[0]["nombre"] == "Tétanos"
    assert ex.descartados >= 2
    assert v(["no", "es", "un", "objeto"], LAB_TEXT).empty()
