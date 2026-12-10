import json
import zipfile

import pytest

from salud_fhir import codificar_snomed as cs, fhir_build, pipeline, snomed
from salud_fhir.state import State

H_CONCEPT = "id\teffectiveTime\tactive\tmoduleId\tdefinitionStatusId"
H_DESC = "id\teffectiveTime\tactive\tmoduleId\tconceptId\tlanguageCode\ttypeId\tterm\tcaseSignificanceId"
H_LANG = "id\teffectiveTime\tactive\tmoduleId\trefsetId\treferencedComponentId\tacceptabilityId"
PREF, ACC = snomed.PREFERRED, "900000000000549004"

CONCEPTS = [("37796009", "1"), ("91936005", "1"), ("333621002", "1"), ("38341003", "1"), ("99999999", "0")]
# (descId, conceptId, type, term, acceptability in the Spanish Edition refset or None)
DESCS = [
    ("1", "37796009", snomed.FSN, "migraña (trastorno)", PREF), ("2", "37796009", snomed.SYNONYM, "migraña", PREF),
    ("3", "37796009", snomed.SYNONYM, "jaqueca", ACC),
    ("4", "91936005", snomed.FSN, "alergia a la penicilina (trastorno)", PREF),
    ("5", "91936005", snomed.SYNONYM, "alergia a la penicilina", PREF),
    ("6", "333621002", snomed.FSN, "penicilina (sustancia)", PREF), ("7", "333621002", snomed.SYNONYM, "penicilina", PREF),
    ("8", "38341003", snomed.FSN, "hipertensión arterial (trastorno)", PREF),
    ("9", "38341003", snomed.SYNONYM, "hipertensión arterial", PREF),
    ("10", "99999999", snomed.FSN, "migraña antigua (trastorno)", PREF), ("11", "99999999", snomed.SYNONYM, "migraña antigua", PREF),
]


def _zip(path, top, files):
    with zipfile.ZipFile(path, "w") as z:
        for name, lines in files.items():
            z.writestr(f"{top}/Snapshot/{name}", "\r\n".join(lines) + "\r\n")


@pytest.fixture
def index(tmp_path):
    d = tmp_path / "snomed"
    d.mkdir()
    _zip(d / "int.zip", "SnomedCT_InternationalRF2_PRODUCTION_20261001T120000Z", {
        "Terminology/sct2_Concept_Snapshot_INT_20261001.txt": [H_CONCEPT] + [f"{c}\t2026\t{a}\t1\t1" for c, a in CONCEPTS],
        "Terminology/sct2_Description_Snapshot-en_INT_20261001.txt": [H_DESC],
    })
    _zip(d / "es.zip", "SnomedCT_SpanishRelease-es_PRODUCTION_20261110T120000Z", {
        "Terminology/sct2_Description_SpanishExtensionSnapshot-es_INT_20261110.txt":
            [H_DESC] + [f"{i}\t2026\t1\t1\t{c}\tes\t{t}\t{term}\t1" for i, c, t, term, _ in DESCS],
        "Refset/Language/der2_cRefset_LanguageSpanishExtensionSnapshot-es_INT_20261110.txt":
            [H_LANG] + [f"l{i}\t2026\t1\t1\t{snomed.SPANISH_EDITION_REFSET}\t{i}\t{a}" for i, _, _, _, a in DESCS if a],
    })
    _zip(d / "sns.zip", "SnomedCT_SpainExtension_ES_PRODUCTION_20261201T120000Z", {
        "Terminology/sct2_Concept_Snapshot_ES1000122_20261201.txt": [H_CONCEPT],
    })
    return snomed.Index(snomed.build_index(d, log=lambda *a: None))


def test_index_keeps_active_concepts_and_filters_by_hierarchy(index):
    assert index.version_uri == "http://snomed.info/sct/900000001000122104/version/20261201"
    found = [c.code for c in index.search("Migraña", "diagnostico")]
    assert found[0] == "37796009" and "99999999" not in found       # inactive concept left out
    assert index.search("jaqueca", "diagnostico")[0].display == "migraña"   # preferred term as display
    assert [c.code for c in index.search("Penicilina", "alergia")] == ["333621002"]   # substances only


def _bundle(conditions=(), allergies=()):
    entries = [{"fullUrl": f"urn:uuid:c{i}", "resource": {
        "resourceType": "Condition", "subject": {"reference": "Patient/p"}, "code": {"text": t},
        "recordedDate": "2025-01-01"}} for i, t in enumerate(conditions)]
    entries += [{"fullUrl": f"urn:uuid:a{i}", "resource": {
        "resourceType": "AllergyIntolerance", "patient": {"reference": "Patient/p"}, "code": {"text": t}}}
        for i, t in enumerate(allergies)]
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


def test_apply_codes_classifies_and_rejects_unknown_codes(index):
    b = _bundle(["Migraña", "hipertensión arterial del padre", "hipertensión arterial"], ["penicilina"])
    items = cs._items(b)
    for it in items:
        it.candidates = index.search(it.text, it.kind)
    answer = {"diagnosticos": [
        {"indice": 0, "codigo": "37796009", "estado": "resuelto", "parentesco": ""},
        {"indice": 1, "codigo": "38341003", "estado": "antecedente_familiar", "parentesco": "FTH"},
        {"indice": 2, "codigo": "12345", "estado": "descartado", "parentesco": ""}],
        "alergias": [{"indice": 0, "codigo": "333621002"}], "vacunas": []}
    n = cs.apply(b, items, answer, index.version_uri)
    assert n == {"codigos": 3, "familiares": 1, "descartados": 1, "estados": 1, "codigos_no_validos": 1}
    mig, fam, hta, pen = (e["resource"] for e in b["entry"])
    assert mig["code"]["coding"][0]["code"] == "37796009" and mig["clinicalStatus"]["coding"][0]["code"] == "resolved"
    assert fam["resourceType"] == "FamilyMemberHistory" and fam["relationship"]["coding"][0]["code"] == "FTH"
    assert fam["condition"][0]["code"]["coding"][0]["code"] == "38341003" and fam["date"] == "2025-01-01"
    assert "coding" not in hta["code"] and hta["verificationStatus"]["coding"][0]["code"] == "refuted"
    assert pen["code"]["coding"][0]["display"] == "penicilina"
    fhir_build.validate(b)                                            # still valid FHIR


def test_run_codes_reviewed_files_once(cfg, extractor, index, tmp_path):
    with State(cfg.state_dir) as st:
        pipeline.run(cfg, extractor, st, ocr_ok=False)
    f = next(p for p in cfg.output_dir.rglob("*.fhir.json") if "00_Resumen" not in str(p))
    b = fhir_build.mark(json.loads(f.read_text()), fhir_build.TAG_REVIEWED)
    f.write_text(json.dumps(b))
    prompts = []

    def coder(prompt):
        prompts.append(prompt)
        return {"diagnosticos": [], "alergias": [{"indice": 0, "codigo": "333621002"}], "vacunas": []}

    tot = cs.run(cfg, index, coder, log=lambda *a: None)
    assert (tot["documentos"], tot["codigos"]) == (1, 1)
    assert "Penicilina" in prompts[0] and "333621002 | penicilina" in prompts[0]
    b = json.loads(f.read_text())
    al = next(e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "AllergyIntolerance")
    assert al["code"]["coding"][0]["code"] == "333621002"
    assert any(t["code"] == "revisado" for t in al["meta"]["tag"])     # review tag kept
    assert cs.run(cfg, index, coder, log=lambda *a: None)["ya_hechos"] == 1   # not redone
    assert len(prompts) == 1
