import sqlite3
from datetime import date

from salud_fhir import export, pipeline, resumen
from salud_fhir.state import State


def test_sqlite_export_has_one_row_per_item_and_skips_summaries(cfg, extractor, tmp_path):
    with State(cfg.state_dir) as st:
        pipeline.run(cfg, extractor, st, ocr_ok=False)
    resumen.rebuild(cfg, cfg.personas["PersonaA"])          # summaries exist but must not be counted twice
    target = tmp_path / "out" / "salud.sqlite"
    counts = export.build(cfg, target, today=date(2026, 1, 1))
    assert counts == {"patients": 1, "documents": 1, "observations": 4, "conditions": 0,
                      "medications": 1, "allergies": 1, "immunizations": 1, "family_history": 0, "summaries": 1}
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    db = sqlite3.connect(target)
    assert db.execute("SELECT persona, birth_date, gender, age FROM patients").fetchone() == ("PersonaA", "1980-01-02", "female", 45)
    hb = db.execute("SELECT date, loinc, value, unit, ref_low, ref_high, interpretation FROM observations WHERE name='Hemoglobina'").fetchone()
    assert hb == ("2025-04-12", "718-7", 13.5, "g/dL", 12.0, 16.0, "N")
    assert db.execute("SELECT interpretation FROM observations WHERE name='Leucocitos'").fetchone() == ("H",)
    assert db.execute("SELECT doc_date, doc_type FROM documents").fetchone() == ("2025-04-12", "analitica")


def test_export_is_rebuilt_from_scratch(cfg, extractor, tmp_path):
    with State(cfg.state_dir) as st:
        pipeline.run(cfg, extractor, st, ocr_ok=False)
    target = tmp_path / "salud.sqlite"
    export.build(cfg, target)
    assert export.build(cfg, target)["observations"] == 4
