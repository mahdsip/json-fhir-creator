import json
from importlib import resources

from salud_fhir import loinc


def test_known_test_with_matching_unit():
    c = loinc.lookup("Hemoglobina", "g/dL")
    assert c and c.code == "718-7"


def test_name_with_parenthesis_and_accents():
    assert loinc.lookup("Hemoglobina (Hb)", "g/dL").code == "718-7"
    assert loinc.lookup("Triglicéridos", "mg/dL").code == "2571-8"


def test_incompatible_unit_gets_no_code():
    # glucose in mmol/L is a different LOINC code: never reuse the mg/dL one
    assert loinc.lookup("Glucosa", "mmol/L") is None
    assert loinc.lookup("Glucosa", None) is None


def test_percent_and_absolute_differential_use_different_codes():
    assert loinc.lookup("Neutrófilos", "%").code == "770-8"
    assert loinc.lookup("Neutrófilos", "10*3/uL").code == "751-8"


def test_unknown_test_gets_no_code():
    assert loinc.lookup("Anticuerpos raros", "mg/dL") is None


def test_table_is_consistent():
    data = json.loads(resources.files("salud_fhir").joinpath("data/loinc.json").read_text(encoding="utf-8"))
    groups = data["unit_groups"]
    codes = [e["code"] for e in data["entries"]]
    assert len(codes) == len(set(codes))
    for e in data["entries"]:
        assert e["units"] in groups and e["display"] and e["aliases"]
