import json
from datetime import date

from salud_fhir import pipeline, resumen, resumen_paciente
from salud_fhir.state import State


def test_patient_summary_markdown_and_ips(cfg, extractor):
    with State(cfg.state_dir) as st:
        pipeline.run(cfg, extractor, st, ocr_ok=False)
    p = cfg.personas["PersonaA"]
    changed = resumen_paciente.rebuild(cfg, p, resumen.SUMMARY_DIR, today=date(2026, 1, 1))
    assert changed == ["PersonaA/00_Resumen_Clinico/resumen.md", "PersonaA/00_Resumen_Clinico/resumen_ips.fhir.json"]
    folder = cfg.output_dir / "PersonaA" / resumen.SUMMARY_DIR
    md = (folder / "resumen.md").read_text()
    assert "# Resumen clínico · PersonaA" in md and "| Penicilina |" in md and "urticaria" in md
    assert "| Leucocitos | 11200" in md and "| alto |" in md          # out of range, recent
    assert "Glucosa" not in md                                         # normal result left out
    assert "| Ibuprofeno |" in md and "| Tétanos |" in md
    ips = json.loads((folder / "resumen_ips.fhir.json").read_text())
    assert ips["type"] == "document"
    comp = ips["entry"][0]["resource"]
    assert comp["resourceType"] == "Composition" and comp["type"]["coding"][0]["code"] == "60591-5"
    sections = {s["code"]["coding"][0]["code"]: s for s in comp["section"]}
    urls = {e["fullUrl"] for e in ips["entry"]}
    for code in ("48765-2", "10160-0", "11369-6", "30954-2"):
        assert all(ref["reference"] in urls for ref in sections[code]["entry"])
    assert "emptyReason" in sections["11450-4"]                       # no problems in the test document
    # same content on another day: the IPS file is not rewritten
    again = resumen_paciente.rebuild(cfg, p, resumen.SUMMARY_DIR, today=date(2026, 1, 2))
    assert "PersonaA/00_Resumen_Clinico/resumen_ips.fhir.json" not in again
