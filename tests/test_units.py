import pytest

from salud_fhir.units import normalize_unit, parse_value


@pytest.mark.parametrize("raw,expected", [
    ("mg/dl", "mg/dL"), ("G/DL", "g/dL"), ("10^3/µL", "10*3/uL"), ("x10^3/uL", "10*3/uL"), ("µUI/mL", "u[IU]/mL"),
    ("mUI/L", "m[IU]/L"), ("°C", "Cel"), ("", ""), ("furlongs", None)])
def test_normalize_unit(raw, expected):
    assert normalize_unit(raw) == expected


@pytest.mark.parametrize("text,unit,expected", [
    ("13,5", "g/dL", (13.5, None)), ("92", "mg/dL", (92.0, None)), ("<0,5", "mg/L", (0.5, "<")),
    ("1.234,5", None, (1234.5, None)), ("4.500", "/uL", (4500.0, None)), ("4.500", "mg/dL", (4.5, None)),
    ("11.200", "/uL", (11200.0, None)), ("≥ 3", None, (3.0, ">="))])
def test_parse_value(text, unit, expected):
    assert parse_value(text, unit) == expected


@pytest.mark.parametrize("text", ["Negativo", "", "12 mg", "1,2,3a"])
def test_parse_value_non_numeric(text):
    assert parse_value(text) is None
