"""Unit handling: raw unit text from a document -> UCUM, and number parsing."""
from __future__ import annotations

import re

_UCUM = {
    "g/dl": "g/dL", "g/l": "g/L", "mg/dl": "mg/dL", "mg/l": "mg/L", "ug/dl": "ug/dL", "ug/l": "ug/L",
    "ug/ml": "ug/mL", "ng/ml": "ng/mL", "ng/dl": "ng/dL", "ng/l": "ng/L", "pg/ml": "pg/mL",
    "mmol/l": "mmol/L", "meq/l": "meq/L", "umol/l": "umol/L", "mmol/mol": "mmol/mol",
    "u/l": "U/L", "ui/l": "[IU]/L", "iu/l": "[IU]/L", "ui/ml": "[IU]/mL", "uui/ml": "u[IU]/mL",
    "uiu/ml": "u[IU]/mL", "miu/l": "m[IU]/L", "mui/l": "m[IU]/L", "mu/l": "m[IU]/L",
    "fl": "fL", "pg": "pg", "%": "%", "/min": "/min", "lpm": "/min", "ppm": "/min", "mmhg": "mm[Hg]",
    "kg": "kg", "cm": "cm", "m": "m", "kg/m2": "kg/m2", "c": "Cel", "oc": "Cel", "cel": "Cel",
    "10^3/ul": "10*3/uL", "10e3/ul": "10*3/uL", "x10^3/ul": "10*3/uL", "x10e3/ul": "10*3/uL",
    "10^3/mm3": "10*3/uL", "x10^3/mm3": "10*3/uL", "10e3/mm3": "10*3/uL", "miles/ul": "10*3/uL",
    "10^3/l": "10*3/L", "10^9/l": "10*9/L", "x10^9/l": "10*9/L", "10e9/l": "10*9/L",
    "10^6/ul": "10*6/uL", "10e6/ul": "10*6/uL", "x10^6/ul": "10*6/uL", "10^6/mm3": "10*6/uL",
    "x10^6/mm3": "10*6/uL", "millones/ul": "10*6/uL", "10^12/l": "10*12/L", "x10^12/l": "10*12/L",
    "10e12/l": "10*12/L", "/ul": "/uL", "/mm3": "/mm3", "l/l": "L/L", "{inr}": "{INR}",
}


_SUPERSCRIPT = {"10¹²": "10^12", "10⁹": "10^9", "10⁶": "10^6", "10³": "10^3", "²": "2", "³": "3"}
_POWER = re.compile(r"^x?10\^?(3|6|9|12)/?(ul|l|mm3)$")
_POWER_UCUM = {("3", "ul"): "10*3/uL", ("3", "mm3"): "10*3/uL", ("6", "ul"): "10*6/uL", ("6", "mm3"): "10*6/uL",
               ("9", "l"): "10*9/L", ("12", "l"): "10*12/L", ("3", "l"): "10*3/L"}
_EXTRA = {"kgs": "kg", "kilos": "kg", "cms": "cm", "l": "L", "litro": "L", "litros": "L", "l/s": "L/s",
          "litros/s": "L/s", "litros/seg": "L/s", "l/seg": "L/s", "s": "s", "sg": "s", "seg": "s", "segs": "s",
          "segundos": "s", "1": "1", "[ph]": "[pH]", "ratio": "{ratio}", "{ratio}": "{ratio}"}


def normalize_unit(raw: str) -> str | None:
    """Return the UCUM code for a unit written in a document, or None if unknown."""
    if raw is None:
        return None
    s = raw.strip()
    for k, v in _SUPERSCRIPT.items():
        s = s.replace(k, v)
    s = s.lower().replace("µ", "u").replace("μ", "u").replace("·", "").replace("×", "x")
    s = s.replace("º", "").replace("°", "").replace(" ", "")
    s = re.sub(r"\^(?=/)|\^$", "", s)          # "10^9^/l" -> "10^9/l"
    if s == "":
        return ""
    if s in _UCUM:
        return _UCUM[s]
    m = _POWER.match(s)
    if m:
        return _POWER_UCUM.get((m.group(1), m.group(2)))
    return _EXTRA.get(s)


_NUM = re.compile(r"^(?P<cmp><=|>=|<|>|≤|≥)?\s*(?P<num>[+-]?\d[\d.,]*)$")


def parse_value(text: str, unit_ucum: str | None = None) -> tuple[float, str | None] | None:
    """Parse a literal like '13,5', '<0,5' or '4.500' into (number, comparator).

    Returns None when the text is not a plain number.  A lone '.' followed by
    exactly three digits is read as a thousands separator only for absolute
    counts per volume ('4.500 /uL'); elsewhere it is a decimal point.
    """
    m = _NUM.match(text.strip().replace("\u00a0", " "))
    if not m:
        return None
    cmp_ = {"≤": "<=", "≥": ">="}.get(m.group("cmp"), m.group("cmp"))
    num = m.group("num")
    try:
        if "," in num and "." in num:
            dec = "," if num.rfind(",") > num.rfind(".") else "."
            thou = "." if dec == "," else ","
            value = float(num.replace(thou, "").replace(dec, "."))
        elif "," in num:
            value = float(num.replace(".", "").replace(",", ".")) if num.count(",") == 1 else float(num.replace(",", ""))
        elif "." in num:
            thousands = re.fullmatch(r"\d{1,3}(\.\d{3})+", num) is not None
            counts = bool(unit_ucum) and (unit_ucum.startswith("/") or unit_ucum.startswith("10*"))
            value = float(num.replace(".", "")) if thousands and counts else float(num) if num.count(".") == 1 else float(num.replace(".", ""))
        else:
            value = float(num)
    except ValueError:
        return None
    return value, cmp_
