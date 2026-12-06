"""Text normalisation shared by the verification and LOINC lookup."""
from __future__ import annotations

import re
import unicodedata

_MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"]


def fold(s: str) -> str:
    """Lower-case, no accents, single spaces, punctuation turned into spaces."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = s.replace("\u00a0", " ")
    s = re.sub(r"[^\w%/.,<>=+\-]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def date_renderings(iso: str) -> list[str]:
    """Ways a date usually appears in Spanish documents, for literal verification."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    if not m:
        return []
    y, mo, d = m.group(1), m.group(2), m.group(3)
    di, moi = str(int(d)), str(int(mo))
    out = []
    for sep in ("/", "-", ".", " "):
        out += [f"{d}{sep}{mo}{sep}{y}", f"{di}{sep}{moi}{sep}{y}", f"{d}{sep}{mo}{sep}{y[2:]}", f"{di}{sep}{moi}{sep}{y[2:]}"]
    out.append(f"{y}-{mo}-{d}")
    out.append(f"{di} de {_MONTHS[int(mo) - 1]} de {y}")
    out.append(f"{d} de {_MONTHS[int(mo) - 1]} de {y}")
    return out
