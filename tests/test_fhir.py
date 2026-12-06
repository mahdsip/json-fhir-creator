from datetime import datetime, timezone

from conftest import LAB_TEXT, LLM_ANSWER
from salud_fhir import fhir_build
from salud_fhir.config import Persona, persona_id
from salud_fhir.extraction import verify

P = Persona("PersonaA", persona_id("PersonaA"), "Ana", "Prueba", "1980-01-02", "female", "A+")
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def build():
    return fhir_build.document_bundle(verify(LLM_ANSWER, LAB_TEXT), P, "ab" * 32, "PersonaA/2025/analitica.txt",
                                      100, "hash", "text/plain", "modelo", NOW)


def test_bundle_is_valid_and_has_expected_resources():
    b = build()
    types = [e["resource"]["resourceType"] for e in b["entry"]]
    assert types.count("Observation") == 4 and types.count("DocumentReference") == 1
    for t in ("DiagnosticReport", "MedicationStatement", "AllergyIntolerance", "Immunization", "Provenance"):
        assert t in types


def test_observation_codes_units_and_interpretation():
    obs = {e["resource"]["code"]["text"]: e["resource"] for e in build()["entry"] if e["resource"]["resourceType"] == "Observation"}
    hb = obs["Hemoglobina"]
    assert hb["code"]["coding"][0]["code"] == "718-7"
    assert hb["valueQuantity"] == {"value": 13.5, "unit": "g/dL", "system": "http://unitsofmeasure.org", "code": "g/dL"}
    assert hb["interpretation"][0]["coding"][0]["code"] == "N"
    assert obs["Leucocitos"]["interpretation"][0]["coding"][0]["code"] == "H"
    assert obs["Colesterol total"]["interpretation"][0]["coding"][0]["code"] == "H"
    assert hb["status"] == "preliminary" and hb["meta"]["tag"][0]["code"] == "borrador"


def test_ids_are_deterministic():
    assert [e["fullUrl"] for e in build()["entry"]] == [e["fullUrl"] for e in build()["entry"]]


def test_patient_and_blood_group():
    pat = fhir_build.patient_resource(P)
    assert pat["birthDate"] == "1980-01-02" and pat["gender"] == "female"
    assert fhir_build.validate(pat)["id"] == P.id
    assert fhir_build.blood_group_observation(P)["code"]["coding"][0]["code"] == "882-1"


def test_unknown_unit_writes_text_only():
    raw = dict(LLM_ANSWER, observaciones=[{"nombre": "Glucosa", "valor": "92", "unidad": "mg/dL"}])
    ex = verify(raw, LAB_TEXT)
    ex.observaciones[0].unidad_ucum = None
    b = fhir_build.document_bundle(ex, P, "cd" * 32, "x.txt", 1, "aGFzaA==", "text/plain", "m", NOW)
    o = next(e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "Observation")
    assert "coding" not in o["code"] and "system" not in o["valueQuantity"]
