"""ATC codes for medications, from the Spanish medicines agency (AEMPS) public CIMA REST API.

Deterministic, no language model: the medication name written in the document is reduced to
its leading words (no dose or pharmaceutical form), CIMA is searched by name, and only products
whose own name starts with those words are kept (so "omeprazol" does not pick esomeprazol and
"ibuprofeno" does not pick a cold remedy that contains it).  The ATC of those products must
agree: the same substance-level code (7 characters), or a shared chemical-subgroup level
(5 characters).  Otherwise no code is assigned.  The original text is always kept.

Only medication names leave the machine, towards cima.aemps.es.  Answers are cached in the
state folder (outside the synced folder), so each name is looked up once.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .textutil import fold

ATC_SYSTEM = "http://www.whocc.no/atc"
BASE_URL = "https://cima.aemps.es/cima/rest/"
MAX_PRODUCTS = 5          # product details fetched per name
MAX_PAGES = 4             # 25 results per page
_STOP = re.compile(r"^(\d.*|mg|g|mcg|ug|ml|ui|comprimidos?|capsulas?|sobres?|jarabe|solucion|suspension|crema|pomada|"
                   r"gotas|inhalador|parches?|ampollas?|inyectable|retard|efg|cada|al|por|si|colirio|intranasal|nasal|oral|topico|"
                   r"spray|pulverizador|gel|-|–)$")
# A shortened query must not end as one of these words alone: too generic to name one medicine.
GENERIC = {"complejo", "acido", "suero", "vitamina", "vitaminas", "sulfato", "cloruro", "carbonato", "solucion", "sales",
           "sal", "aceite", "crema", "jarabe", "lavado", "agua", "calcio", "magnesio", "hierro", "zinc", "multivitaminico"}
CACHE_VERSION = 3         # bump when the matching rules change: cached "no code" answers are then looked up again

Fetch = Callable[[str, dict], Any]


@dataclass(frozen=True)
class Atc:
    code: str
    display: str


def query_for(name: str) -> str:
    """'Ibuprofeno 600 mg cada 8 horas' -> 'ibuprofeno'; 'Ácido acetilsalicílico 100' -> 'acido acetilsalicilico'."""
    words = []
    for w in fold(re.split(r"[(\[]", name, maxsplit=1)[0]).replace("/", " ").split():
        if _STOP.match(w):
            break
        words.append(w.strip(".,;:"))
    return " ".join(w for w in words if w)[:60]


def http_fetch(timeout_s: int = 20, min_interval_s: float = 0.2) -> Fetch:
    last = [0.0]

    def fetch(path: str, params: dict) -> Any:
        wait = last[0] + min_interval_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        url = BASE_URL + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "salud-fhir (uso personal)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - fixed public HTTPS URL
                return json.load(resp)
        finally:
            last[0] = time.monotonic()
    return fetch


class AtcLookup:
    def __init__(self, fetch: Fetch, cache_path: Path | None = None, corrections: dict[str, str] | None = None):
        self._fetch, self._cache_path = fetch, cache_path
        # explicit, user-confirmed corrections of misspelt names (OCR, typos); keys and values as written
        self._fix = {query_for(k): query_for(v) for k, v in (corrections or {}).items()}
        self._cache: dict[str, dict | None] = {}
        self.calls = 0
        if cache_path and cache_path.exists():
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("version") == CACHE_VERSION:
                self._cache = raw.get("entries", {})
            elif isinstance(raw, dict):   # older rules: keep the codes found, retry the misses
                entries = raw.get("entries", raw)
                self._cache = {k: v for k, v in entries.items() if isinstance(v, dict)}

    def save(self) -> None:
        if not self._cache_path:
            return
        self._cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._cache_path.with_name(self._cache_path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "entries": self._cache}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self._cache_path)

    def _get(self, path: str, params: dict) -> Any:
        self.calls += 1
        return self._fetch(path, params)

    def _products(self, q: str) -> list[dict]:
        matches: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            res = self._get("medicamentos", {"nombre": q, "pagina": page, "pagesize": 25})
            rows = res.get("resultados") or []
            for m in rows:
                n = fold(m.get("nombre", ""))
                if n == q or n.startswith(q + " "):
                    matches.append(m)
            if len(rows) < 25 or page * 25 >= int(res.get("totalFilas") or 0):
                break
        # marketed products first, then by registration number (stable order)
        return sorted(matches, key=lambda m: (not m.get("comerc", False), str(m.get("nregistro"))))[:MAX_PRODUCTS]

    def lookup(self, name: str) -> Atc | None:
        q = query_for(name)
        q = self._fix.get(q, q)
        if len(q) < 3:
            return None
        if q in self._cache:
            hit = self._cache[q]
            return Atc(**hit) if hit else None
        try:
            atc = self._resolve(q)
        except (OSError, ValueError, KeyError):
            return None  # network or format problem: no code this time, not cached, retried next run
        self._cache[q] = {"code": atc.code, "display": atc.display} if atc else None
        return atc

    def _resolve(self, q: str) -> Atc | None:
        """By product name; then the same name with trailing words dropped (a laboratory name, a form);
        then by active ingredient, with single-ingredient products of exactly that substance."""
        words = q.split()
        for n in range(len(words), 0, -1):
            sub = " ".join(words[:n])
            if len(sub) < 4 or (n < len(words) and n == 1 and sub in GENERIC):
                break
            products = self._products(sub)
            if products:
                return self._agree(products)
        return self._agree(self._by_ingredient(q))

    def _by_ingredient(self, q: str) -> list[dict]:
        res = self._get("medicamentos", {"practiv1": q, "pagesize": 25})
        mono = [m for m in res.get("resultados") or [] if fold((m.get("vtm") or {}).get("nombre", "")) == q]
        return sorted(mono, key=lambda m: (not m.get("comerc", False), str(m.get("nregistro"))))[:MAX_PRODUCTS]

    def _agree(self, products: list[dict]) -> Atc | None:
        codes: list[dict[str, str]] = []
        for m in products:
            detail = self._get("medicamento", {"nregistro": m["nregistro"]})
            levels = {a["codigo"]: a.get("nombre", "") for a in detail.get("atcs") or [] if a.get("codigo")}
            if levels:
                codes.append(levels)
        if not codes:
            return None
        deepest = {max(c, key=len) for c in codes}
        if len(deepest) == 1:
            code = deepest.pop()
            return Atc(code, codes[0][code]) if len(code) >= 5 else None
        shared = set.intersection(*(set(c) for c in codes))
        best = max(shared, key=len, default="")
        return Atc(best, codes[0][best]) if len(best) >= 5 else None   # chemical subgroup or finer


def code_medications(bundle: dict, lookup: AtcLookup) -> int:
    """Add the ATC coding to every MedicationStatement that has no coding yet.  Returns how many were coded."""
    n = 0
    for e in bundle.get("entry", []):
        r = e.get("resource", {})
        if r.get("resourceType") != "MedicationStatement":
            continue
        cc = r.setdefault("medicationCodeableConcept", {})
        if cc.get("coding") or not cc.get("text"):
            continue
        atc = lookup.lookup(cc["text"])
        if atc:
            cc["coding"] = [{"system": ATC_SYSTEM, "code": atc.code, "display": atc.display, "userSelected": False}]
            n += 1
    return n
