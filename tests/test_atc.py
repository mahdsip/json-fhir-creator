import json

import pytest

from conftest import LAB_TEXT, LLM_ANSWER
from salud_fhir import atc, fhir_build, pipeline
from salud_fhir.config import Persona, persona_id
from salud_fhir.extraction import verify
from salud_fhir.state import State

# A tiny CIMA: names as the real API returns them (search by substring, combinations included)
PRODUCTS = {
    1: ("IBUPROFENO CINFA 600 mg COMPRIMIDOS", [("M01A", ""), ("M01AE", "Derivados del ácido propiónico"), ("M01AE01", "ibuprofeno")]),
    2: ("IBUPROFENO NORMON 400 mg COMPRIMIDOS", [("M01AE", "Derivados del ácido propiónico"), ("M01AE01", "ibuprofeno")]),
    3: ("GRIPPOSTAD CON IBUPROFENO 200 MG", [("R05X", ""), ("R05X_", "OTROS PREPARADOS COMBINADOS PARA EL RESFRIADO")]),
    4: ("ESOMEPRAZOL STADA 20 mg", [("A02BC", "Inhibidores de la bomba de protones"), ("A02BC05", "esomeprazol")]),
    5: ("OMEPRAZOL CINFA 20 mg", [("A02BC", "Inhibidores de la bomba de protones"), ("A02BC01", "omeprazol")]),
    6: ("ADIRO 100 MG COMPRIMIDOS", [("B01AC", "Inhibidores de la agregación plaquetaria"), ("B01AC06", "ácido acetilsalicílico")]),
    7: ("MEZCLA A 10 mg", [("N02B", "Otros analgésicos"), ("N02BE", "Anilidas"), ("N02BE01", "paracetamol")]),
    8: ("MEZCLA B 10 mg", [("N02B", "Otros analgésicos"), ("N02BB", "Pirazolonas"), ("N02BB02", "metamizol")]),
    9: ("PARECIDO A 5 mg", [("C09AA", "IECA"), ("C09AA02", "enalapril")]),
    10: ("PARECIDO B 5 mg", [("C09AA", "IECA"), ("C09AA05", "ramipril")]),
    11: ("ANALGEX 500 mg COMPRIMIDOS", [("C05CA", "Bioflavonoides"), ("C05CA53", "diosmina, combinaciones")]),
    12: ("APROVEL 150 mg", [("C09CA", "ARA II"), ("C09CA04", "irbesartán")]),
    14: ("COMPLEJO B 10 mg", [("A11EA", "Complejo vitamínico B"), ("A11EA00", "complejo B")]),
    13: ("DOLORAX 25 mg", [("M01AE", "Derivados del ácido propiónico"), ("M01AE17", "dexketoprofeno")]),
}
VTM = {12: "irbesartan", 1: "ibuprofeno", 2: "ibuprofeno", 3: "ibuprofeno + pseudoefedrina"}


class FakeCima:
    def __init__(self):
        self.calls = []

    def __call__(self, path, params):
        self.calls.append((path, params))
        if path == "medicamentos" and "practiv1" in params:
            q = params["practiv1"].lower()
            rows = [{"nregistro": str(k), "nombre": PRODUCTS[k][0], "comerc": True, "vtm": {"nombre": v}}
                    for k, v in VTM.items() if q in v]
            return {"totalFilas": len(rows), "resultados": rows}
        if path == "medicamentos":
            q = params["nombre"].lower()
            rows = [{"nregistro": str(k), "nombre": n, "comerc": True} for k, (n, _) in PRODUCTS.items() if q in n.lower()]
            return {"totalFilas": len(rows), "resultados": rows}
        if path == "medicamento":
            name, levels = PRODUCTS[int(params["nregistro"])]
            return {"nombre": name, "atcs": [{"codigo": c, "nombre": d, "nivel": len(c)} for c, d in levels]}
        raise AssertionError(path)


@pytest.fixture
def lookup(tmp_path):
    return atc.AtcLookup(FakeCima(), tmp_path / "atc_cache.json")


@pytest.mark.parametrize("text,query", [
    ("Ibuprofeno 600 mg cada 8 horas", "ibuprofeno"), ("Ácido acetilsalicílico 100 mg", "acido acetilsalicilico"),
    ("Omeprazol 20", "omeprazol"), ("Paracetamol (si dolor)", "paracetamol"), ("Adiro 100", "adiro"),
    ("Dolorax comprimidos", "dolorax"), ("Sulfato de hierro 80 mg", "sulfato de hierro")])
def test_query_drops_dose_form_and_notes(text, query):
    assert atc.query_for(text) == query


def test_substance_code_when_products_agree_and_combinations_are_ignored(lookup):
    assert lookup.lookup("Ibuprofeno 600 mg") == atc.Atc("M01AE01", "ibuprofeno")   # GRIPPOSTAD CON IBUPROFENO ignored


def test_similar_substance_name_is_not_confused(lookup):
    assert lookup.lookup("Omeprazol 20 mg").code == "A02BC01"                        # not esomeprazol (A02BC05)


def test_brand_name(lookup):
    assert lookup.lookup("Adiro 100").code == "B01AC06"


def test_disagreeing_products_fall_back_to_shared_subgroup_or_nothing(lookup):
    assert lookup.lookup("Parecido").code == "C09AA"          # same chemical subgroup (5 characters)
    assert lookup.lookup("Mezcla") is None                    # only share N02B (4 characters): too vague, no code


def test_trailing_words_are_dropped_until_a_product_matches(lookup):
    assert lookup.lookup("ANALGEX LABORATORIOS SUR - 500 mg 60 COMPRIMIDOS").code == "C05CA53"
    assert lookup.lookup("Dolorax colirio").code == "M01AE17"


def test_active_ingredient_fallback_uses_single_ingredient_products_only(lookup):
    assert lookup.lookup("Irbesartán 150 mg").code == "C09CA04"       # no product named IRBESARTAN: by ingredient


def test_shortening_never_ends_in_a_generic_word(lookup):
    assert lookup.lookup("Complejo vitamínico con zinc") is None   # not "complejo" -> COMPLEJO B


def test_typos_are_not_guessed(lookup):
    assert lookup.lookup("Dolorx") is None


def test_user_confirmed_corrections(tmp_path):
    lk = atc.AtcLookup(FakeCima(), tmp_path / "c.json", {"Dolorx": "Dolorax"})
    assert lk.lookup("Dolorx 25 mg").code == "M01AE17"


def test_old_cache_keeps_codes_and_retries_misses(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"ibuprofeno": {"code": "M01AE01", "display": "ibuprofeno"}, "analgex elam pharma -": None}))
    fake = FakeCima()
    lk = atc.AtcLookup(fake, path)
    assert lk.lookup("Ibuprofeno") is not None and fake.calls == []
    assert lk.lookup("ANALGEX LABORATORIOS SUR - 500 mg").code == "C05CA53" and fake.calls
    lk.save()
    assert json.loads(path.read_text())["version"] == atc.CACHE_VERSION


def test_unknown_and_too_short_names(lookup):
    assert lookup.lookup("Desconocidina 5 mg") is None
    assert lookup.lookup("Vit") is None


def test_answers_are_cached_on_disk(tmp_path):
    fake = FakeCima()
    first = atc.AtcLookup(fake, tmp_path / "c.json")
    first.lookup("Ibuprofeno 400")
    first.save()
    n = len(fake.calls)
    second = atc.AtcLookup(fake, tmp_path / "c.json")
    assert second.lookup("ibuprofeno 600 mg").code == "M01AE01" and len(fake.calls) == n
    assert oct((tmp_path / "c.json").stat().st_mode & 0o777) == "0o600"


def test_network_errors_give_no_code_and_are_not_cached(tmp_path):
    def broken(path, params):
        raise OSError("sin red")
    lk = atc.AtcLookup(broken, tmp_path / "c.json")
    assert lk.lookup("Ibuprofeno 600") is None
    lk.save()
    assert json.loads((tmp_path / "c.json").read_text())["entries"] == {}


def test_bundle_gets_valid_atc_coding_and_keeps_text(lookup):
    p = Persona("PersonaA", persona_id("PersonaA"))
    b = fhir_build.document_bundle(verify(LLM_ANSWER, LAB_TEXT), p, "ab" * 32, "x.txt", 1, "aGFzaA==", "text/plain", "m")
    assert atc.code_medications(b, lookup) == 1
    med = next(e["resource"] for e in fhir_build.validate(b)["entry"] if e["resource"]["resourceType"] == "MedicationStatement")
    cc = med["medicationCodeableConcept"]
    assert cc["text"] == "Ibuprofeno"
    assert cc["coding"] == [{"system": "http://www.whocc.no/atc", "code": "M01AE01", "display": "ibuprofeno", "userSelected": False}]
    assert atc.code_medications(b, lookup) == 0                # already coded: left alone


def test_pipeline_codes_medications_of_new_documents(cfg, extractor, tmp_path):
    lk = atc.AtcLookup(FakeCima(), tmp_path / "c.json")
    with State(cfg.state_dir) as st:
        rep = pipeline.run(cfg, extractor, st, ocr_ok=False, atc_lookup=lk)
    bundle = json.loads((cfg.output_dir / rep.escritos[0]).read_text())
    med = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "MedicationStatement")
    assert med["medicationCodeableConcept"]["coding"][0]["code"] == "M01AE01"
