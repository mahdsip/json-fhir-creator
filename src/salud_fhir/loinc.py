"""LOINC lookup from a curated, verified table.  The LLM never picks a code."""
from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

from .textutil import fold

LOINC = "http://loinc.org"


@dataclass(frozen=True)
class Code:
    code: str
    display: str
    category: str  # "laboratory" | "vital-signs"


@lru_cache(maxsize=1)
def _table() -> tuple[list[dict], dict[str, list[str]]]:
    data = json.loads(resources.files("salud_fhir").joinpath("data/loinc.json").read_text(encoding="utf-8"))
    return data["entries"], data["unit_groups"]


def _clean(name: str) -> str:
    name = re.sub(r"\([^)]*\)", " ", name)       # "Hemoglobina (Hb)" -> "Hemoglobina"
    name = fold(name)
    name = re.sub(r"\b(en|de) orina\b", "orina", name)        # "glucosa en orina" -> "glucosa orina"
    name = re.sub(r"\b(en suero|en sangre|suero|plasma|sangre)\b", " ", name)
    name = re.sub(r"^%\s*|\s*%$", " ", name)                  # "% linfocitos": the unit picks the % code
    return re.sub(r"\s+", " ", re.sub(r"[.,:;]+", " ", name)).strip()


def lookup(name: str, unit_ucum: str | None, textual: bool = False) -> Code | None:
    """Code for a test name, only when the document's unit fits the code's property.

    Same test, different unit (e.g. glucose in mmol/L) has a different LOINC
    code, so an unknown or incompatible unit yields None (text-only result).
    Text results ("Negativo", "+") only match qualitative codes (unit group "presence").
    """
    entries, groups = _table()
    key = _clean(name)
    for e in entries:
        if key not in {_clean(a) for a in e["aliases"]}:
            continue
        if textual:
            ok = e["units"] == "presence"
        else:
            ok = unit_ucum is not None and e["units"] != "presence" and unit_ucum in groups[e["units"]]
        if ok:
            return Code(e["code"], e["display"], e.get("category", "laboratory"))
    return None


def verify_online(timeout: int = 20) -> list[tuple[str, str, str]]:
    """Compare the table with a terminology server.  Returns (code, ours, theirs) mismatches."""
    bad = []
    for e in _table()[0]:
        url = f"https://tx.fhir.org/r4/CodeSystem/$lookup?system={LOINC}&code={e['code']}"
        req = urllib.request.Request(url, headers={"Accept": "application/fhir+json"})
        try:
            data = json.load(urllib.request.urlopen(req, timeout=timeout))
            theirs = next(p["valueString"] for p in data["parameter"] if p["name"] == "display")
        except Exception as exc:  # network or unknown code
            theirs = f"ERROR {type(exc).__name__}"
        if theirs != e["display"]:
            bad.append((e["code"], e["display"], theirs))
    return bad
