import pytest

from salud_fhir import fhir_build, loinc
from salud_fhir.recode import code_observations
from salud_fhir.units import normalize_unit


@pytest.mark.parametrize("raw,ucum", [
    ("x 10³ µl", "10*3/uL"), ("·10³/µl", "10*3/uL"), ("10^9^/l", "10*9/L"), ("10^12^/l", "10*12/L"),
    ("x 10^6 µl", "10*6/uL"), ("kgs", "kg"), ("cms", "cm"), ("litros", "L"), ("litros/s", "L/s"), ("sg", "s")])
def test_unit_variants_seen_in_reports(raw, ucum):
    assert normalize_unit(raw) == ucum


@pytest.mark.parametrize("name,unit,textual,code", [
    ("% Linfocitos", "%", False, "736-9"), ("Linfocitos", "10*3/uL", False, "731-0"), ("Leucocitos", "10*9/L", False, "6690-2"),
    ("Gamma-GT", "[IU]/L", False, "2324-2"), ("GGTP", "U/L", False, "2324-2"), ("IMC", "", False, "39156-5"),
    ("Tiempo de protrombina", "s", False, "5902-2"), ("TTP ratio", "", False, "63561-5"), ("Fibrinógeno", "mg/dL", False, "3255-7"),
    ("Volumen plaquetar medio", "fL", False, "32623-1"), ("FEV1/FVC", "%", False, "19926-5"), ("FEF 25-75%", "L/s", False, "19927-3"),
    ("Glucosa en orina", None, True, "25428-4"), ("Nitritos", None, True, "5802-4"), ("pH orina", "", False, "5803-2"),
    ("Perímetro abdominal", "cm", False, "8280-0")])
def test_new_codes_and_aliases(name, unit, textual, code):
    assert loinc.lookup(name, unit, textual=textual).code == code


@pytest.mark.parametrize("name,unit,textual", [
    ("Índice de Quick", "%", False),       # no clean LOINC equivalent: stays text
    ("Glucosa", None, True),               # text result without "orina": could be anything
    ("Glucosa orina", "mg/dL", False),     # quantitative urine glucose is another code
    ("Peso", "", False),                   # weight without unit: no code
    ("Nitritos", "mg/dL", False)])
def test_ambiguous_cases_get_no_code(name, unit, textual):
    assert loinc.lookup(name, unit, textual=textual) is None


def _obs(**kw):
    base = {"resourceType": "Observation", "status": "final", "code": {"text": kw.pop("name")},
            "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category", "code": "laboratory"}]}]}
    return base | kw


def test_backfill_adds_loinc_and_ucum_without_touching_text_or_values():
    bundle = {"resourceType": "Bundle", "type": "collection", "entry": [
        {"fullUrl": "urn:uuid:1", "resource": _obs(name="Plaquetas", valueQuantity={"value": 250, "unit": "x 10³ µl"},
                                                   referenceRange=[{"low": {"value": 150, "unit": "x 10³ µl"}}])},
        {"fullUrl": "urn:uuid:2", "resource": _obs(name="Nitritos", valueString="Negativo")},
        {"fullUrl": "urn:uuid:3", "resource": _obs(name="Índice de Quick", valueQuantity={"value": 95, "unit": "%",
                                                   "system": "http://unitsofmeasure.org", "code": "%"})},
        {"fullUrl": "urn:uuid:4", "resource": _obs(name="FVC", valueQuantity={"value": 4.1, "unit": "litros"})}]}
    assert code_observations(bundle) == (3, 2)
    plq, nit, quick, fvc = (e["resource"] for e in fhir_build.validate(bundle)["entry"])
    assert plq["code"] == {"text": "Plaquetas", "coding": [{"system": "http://loinc.org", "code": "777-3", "display": plq["code"]["coding"][0]["display"]}]}
    assert plq["valueQuantity"] == {"value": 250, "unit": "x 10³ µl", "system": "http://unitsofmeasure.org", "code": "10*3/uL"}
    assert plq["referenceRange"][0]["low"]["code"] == "10*3/uL"
    assert nit["code"]["coding"][0]["code"] == "5802-4" and nit["valueString"] == "Negativo"
    assert "coding" not in quick["code"]
    assert fvc["code"]["coding"][0]["code"] == "19868-9" and fvc["category"][0]["coding"][0]["code"] == "exam"
    assert code_observations(bundle) == (0, 0)          # second pass: nothing left to add
