"""Local SNOMED CT index (Spanish), built from the RF2 Snapshot packages of the Spanish national
release centre (Ministerio de Sanidad): International Edition, Spanish Edition and the Spain (SNS)
extension, the "Dependencia EE SNS" versions so that the three match.

The licence does not allow redistributing SNOMED CT, so the packages and the index stay outside the
repository (default: ~/.local/share/salud-fhir/snomed/).  The index is a SQLite file with the active
concepts of the hierarchies used here, their Spanish preferred term and an FTS5 table with every
active Spanish description, for candidate search.  The model only ever chooses among those
candidates; it never writes a code.
"""
from __future__ import annotations

import io
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .textutil import fold

SYSTEM = "http://snomed.info/sct"
SPAIN_MODULE = "900000001000122104"       # Extensión para España del SNS
FSN, SYNONYM = "900000000000003001", "900000000000013009"
PREFERRED = "900000000000548007"
SPANISH_EDITION_REFSET = "450828004"
INDEX_NAME = "snomed_es.sqlite"
INDEX_VERSION = 1

# Semantic tags (Spanish FSN) kept in the index, and which ones each kind of item may use.
KIND_TAGS = {
    "diagnostico": ("trastorno", "hallazgo", "situación", "evento"),
    "alergia": ("sustancia", "organismo"),
    "vacuna": ("producto medicinal", "producto", "forma farmacéutica clínica de producto medicinal"),
}
TAGS = sorted({t for v in KIND_TAGS.values() for t in v})
_TAG_RE = re.compile(r"\(([^()]+)\)\s*$")
STOPWORDS = {"de", "del", "la", "el", "los", "las", "en", "y", "o", "a", "por", "con", "sin", "para", "un", "una", "al"}


class IndexMissing(RuntimeError):
    pass


def _rows(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        f = io.TextIOWrapper(raw, encoding="utf-8", newline="")
        header = f.readline().rstrip("\r\n").split("\t")
        for line in f:
            yield dict(zip(header, line.rstrip("\r\n").split("\t")))


def _members(packages: list[Path], kind: str, lang: str | None = None):
    """(zipfile, member) pairs of Snapshot files: kind = 'Concept', 'Description' or 'Language'."""
    for p in packages:
        zf = zipfile.ZipFile(p)
        for name in zf.namelist():
            base = name.rsplit("/", 1)[-1]
            if "/Snapshot/" not in name or not base.endswith(".txt"):
                continue
            if kind == "Concept" and base.startswith("sct2_Concept_"):
                yield zf, name
            elif kind == "Description" and base.startswith("sct2_Description_") and (lang is None or f"-{lang}" in base):
                yield zf, name
            elif kind == "Language" and base.startswith("der2_cRefset_Language") and (lang is None or f"-{lang}" in base):
                yield zf, name


def find_packages(folder: Path) -> list[Path]:
    """International, Spanish Edition and Spain extension packages (medicines extension not needed)."""
    want = {"int": None, "es": None, "sns": None}
    for z in sorted(folder.glob("*.zip")):
        names = zipfile.ZipFile(z).namelist()
        top = names[0].split("/")[0] if names else ""
        if top.startswith("SnomedCT_InternationalRF2"):
            want["int"] = want["int"] or z
        elif top.startswith("SnomedCT_SpanishRelease"):
            want["es"] = want["es"] or z
        elif top.startswith("SnomedCT_SpainExtension"):
            want["sns"] = want["sns"] or z
    missing = [k for k, v in want.items() if v is None]
    if missing:
        raise IndexMissing(f"faltan paquetes RF2 de SNOMED CT en {folder}: {', '.join(missing)}")
    return [want["int"], want["es"], want["sns"]]


def _release(path: Path) -> str:
    top = zipfile.ZipFile(path).namelist()[0].split("/")[0]
    m = re.search(r"_(\d{8})T", top)
    return m.group(1) if m else ""


def build_index(folder: Path, target: Path | None = None, log=print) -> Path:
    packages = find_packages(folder)
    target = target or folder / INDEX_NAME
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)

    active: dict[str, bool] = {}
    for zf, name in _members(packages, "Concept"):
        for r in _rows(zf, name):
            active[r["id"]] = r["active"] == "1"
    log(f"conceptos: {sum(active.values())} activos")

    # Spanish preferred terms: the Spanish Edition refset wins (the Spain refset sometimes prefers rarer
    # terms, e.g. "hemicránea" for migraine); the Spain refset fills concepts of the Spain extension.
    preferred: dict[str, int] = {}      # descriptionId -> priority (2 = Spanish Edition, 1 = Spain)
    acceptable: set[str] = set()
    for zf, name in _members(packages, "Language", "es"):
        for r in _rows(zf, name):
            if r["active"] != "1":
                continue
            acceptable.add(r["referencedComponentId"])
            if r["acceptabilityId"] == PREFERRED:
                prio = 2 if r["refsetId"] == SPANISH_EDITION_REFSET else 1
                preferred[r["referencedComponentId"]] = max(prio, preferred.get(r["referencedComponentId"], 0))

    fsn: dict[str, str] = {}
    pt: dict[str, tuple[int, str]] = {}
    terms: list[tuple[str, str]] = []
    for zf, name in _members(packages, "Description", "es"):
        for r in _rows(zf, name):
            cid = r["conceptId"]
            if r["active"] != "1" or not active.get(cid):
                continue
            if r["typeId"] == FSN:
                fsn[cid] = r["term"]
                continue
            if r["id"] not in acceptable:
                continue
            terms.append((cid, r["term"]))
            prio = preferred.get(r["id"], 0)
            if prio and prio >= pt.get(cid, (0, ""))[0]:
                pt[cid] = (prio, r["term"])
    # English FSN for the semantic tag of concepts without a Spanish one.
    for zf, name in _members(packages[:1], "Description", "en"):
        for r in _rows(zf, name):
            if r["typeId"] == FSN and r["active"] == "1" and active.get(r["conceptId"]) and r["conceptId"] not in fsn:
                fsn[r["conceptId"]] = r["term"]

    def tag(cid: str) -> str:
        m = _TAG_RE.search(fsn.get(cid, ""))
        return m.group(1).strip() if m else ""

    keep = {cid for cid in pt if tag(cid) in TAGS}
    db = sqlite3.connect(tmp)
    db.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE concept (id TEXT PRIMARY KEY, tag TEXT, fsn TEXT, pt TEXT);
        CREATE VIRTUAL TABLE terms USING fts5(term, concept_id UNINDEXED, tokenize = 'unicode61 remove_diacritics 2');
    """)
    db.executemany("INSERT INTO concept VALUES (?,?,?,?)", ((c, tag(c), fsn.get(c, ""), pt[c][1]) for c in keep))
    db.executemany("INSERT INTO terms (term, concept_id) VALUES (?,?)", ((t, c) for c, t in terms if c in keep))
    versions = {"int": _release(packages[0]), "es": _release(packages[1]), "sns": _release(packages[2])}
    db.executemany("INSERT INTO meta VALUES (?,?)", [("index_version", str(INDEX_VERSION)),
                                                     ("version_uri", f"{SYSTEM}/{SPAIN_MODULE}/version/{versions['sns']}"),
                                                     *((f"release_{k}", v) for k, v in versions.items())])
    counts = dict(db.execute("SELECT tag, count(*) FROM concept GROUP BY tag").fetchall())
    db.commit()
    db.execute("VACUUM")
    db.close()
    tmp.chmod(0o600)
    tmp.replace(target)
    log("índice: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" → {target}")
    return target


@dataclass(frozen=True)
class Candidate:
    code: str
    display: str
    tag: str
    matched: str


class Index:
    def __init__(self, path: Path):
        if not path.is_file():
            raise IndexMissing(f"no hay índice SNOMED CT en {path}: ejecuta `salud-fhir snomed-indice`")
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        meta = dict(self.db.execute("SELECT key, value FROM meta"))
        self.version_uri = meta["version_uri"]

    def concept(self, code: str) -> Candidate | None:
        row = self.db.execute("SELECT id, pt, tag FROM concept WHERE id = ?", (code,)).fetchone()
        return Candidate(row[0], row[1], row[2], row[1]) if row else None

    def search(self, text: str, kind: str, limit: int = 8) -> list[Candidate]:
        words = [w for w in re.findall(r"\w+", fold(text)) if w not in STOPWORDS and (len(w) > 1 or w.isdigit())][:12]
        if not words:
            return []
        stems = [_stem(w) for w in words]
        tags = KIND_TAGS[kind]
        sql = (f"SELECT c.id, c.pt, c.tag, t.term FROM terms t JOIN concept c ON c.id = t.concept_id "
               f"WHERE terms MATCH ? AND c.tag IN ({','.join('?' * len(tags))}) ORDER BY bm25(terms) LIMIT ?")
        terms_q = [f'"{st}"*' if len(st) >= 4 else f'"{st}"' for st in stems]
        rows = list(self.db.execute(sql, (" AND ".join(terms_q), *tags, 300)))
        rows += list(self.db.execute(sql, (" OR ".join(terms_q), *tags, 600)))
        best: dict[str, tuple[float, Candidate]] = {}
        for cid, pt_, tag_, term_ in rows:
            tw = [w for w in re.findall(r"\w+", fold(term_)) if w not in STOPWORDS]
            hit = sum(1 for st in stems if any(w.startswith(st) for w in tw))
            extra = sum(1 for w in tw if not any(w.startswith(st) for st in stems))
            score = hit / len(stems) * 2 - extra / max(len(tw), 1) * 0.6 - len(tw) * 0.01
            if cid not in best or score > best[cid][0]:
                best[cid] = (score, Candidate(cid, pt_, tag_, term_))
        ranked = [c for _, c in sorted(best.values(), key=lambda x: -x[0])][: limit - 2]
        # plus the most general concepts named by the first word (the head noun in Spanish): "entesopatía"
        head = list(self.db.execute(sql, (terms_q[0], *tags, 300)))
        head.sort(key=lambda r: len(re.findall(r"\w+", fold(r[3]))))
        for cid, pt_, tag_, term_ in head:
            if len(ranked) >= limit:
                break
            if all(c.code != cid for c in ranked):
                ranked.append(Candidate(cid, pt_, tag_, term_))
        return ranked


def _stem(w: str) -> str:
    """Crude Spanish stem for prefix search: elevada/elevado -> elevad, pólenes -> polen, bradicárdico -> bradicard."""
    if w.isdigit() or len(w) <= 4:
        return w
    for suf in ("icos", "icas", "ico", "ica", "es", "os", "as", "o", "a", "e", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w
