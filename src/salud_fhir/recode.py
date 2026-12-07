"""Re-apply the coding rules to files already generated (after the LOINC table or the unit rules grow).

Only adds what is missing: an Observation that already has a code is left alone, the original
text is never changed and no value is recomputed.
"""
from __future__ import annotations

from . import loinc
from .fhir_build import UCUM
from .units import normalize_unit

CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"


def _complete_unit(q: dict) -> str | None:
    """Add the UCUM system/code to a Quantity whose unit was only text; return the UCUM code (or None)."""
    if q.get("code") is not None:
        return q["code"]
    ucum = normalize_unit(q.get("unit", ""))
    if ucum:
        q["system"], q["code"] = UCUM, ucum
    return ucum


def code_observations(bundle: dict) -> tuple[int, int]:
    """Returns (observations that got a LOINC code, quantities that got a UCUM unit)."""
    coded = units = 0
    for e in bundle.get("entry", []):
        r = e.get("resource", {})
        if r.get("resourceType") != "Observation":
            continue
        q = r.get("valueQuantity")
        ucum = None
        if q is not None:
            had = q.get("code") is not None
            ucum = _complete_unit(q)
            units += int(not had and bool(ucum))
            for rng in r.get("referenceRange", []):
                for side in ("low", "high"):
                    if side in rng and rng[side].get("code") is None and rng[side].get("unit") == q.get("unit"):
                        _complete_unit(rng[side])
        if r.get("code", {}).get("coding") or not r.get("code", {}).get("text"):
            continue
        textual = q is None and "valueString" in r
        code = loinc.lookup(r["code"]["text"], ucum, textual=textual)
        if code is None:
            continue
        r["code"]["coding"] = [{"system": loinc.LOINC, "code": code.code, "display": code.display}]
        r["category"] = [{"coding": [{"system": CATEGORY_SYSTEM, "code": code.category}]}]
        coded += 1
    return coded, units
