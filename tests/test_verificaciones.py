import json
import sqlite3

from salud_fhir import export, pipeline, verificaciones
from salud_fhir.state import State


def _run(cfg, extractor):
    with State(cfg.state_dir) as st:
        pipeline.run(cfg, extractor, st, ocr_ok=False)


def _queue(tmp_path, cfg, *entries):
    q = tmp_path / "cola.jsonl"
    q.write_text("".join(json.dumps(e) + "\n" for e in entries) + "no es json\n", encoding="utf-8")
    return q


def _doc(cfg, tmp_path):
    export.build(cfg, tmp_path / "s.sqlite")
    db = sqlite3.connect(tmp_path / "s.sqlite")
    return db.execute("SELECT doc_id, fhir_file, review FROM documents").fetchone()


def test_queue_marks_document_reviewed_once(cfg, extractor, tmp_path):
    _run(cfg, extractor)
    doc_id, rel, review = _doc(cfg, tmp_path)
    assert review != "revisado"
    q = _queue(tmp_path, cfg, {"doc_id": doc_id, "fhir_file": rel}, {"doc_id": doc_id, "fhir_file": rel})
    res = verificaciones.apply(cfg, q)
    assert (res.marked, res.already, res.missing) == (1, 0, [])
    assert _doc(cfg, tmp_path)[2] == "revisado"
    res = verificaciones.apply(cfg, q)                       # idempotent
    assert (res.marked, res.already, res.missing) == (0, 1, [])


def test_queue_finds_moved_file_and_reports_unknown(cfg, extractor, tmp_path):
    _run(cfg, extractor)
    doc_id, rel, _ = _doc(cfg, tmp_path)
    q = _queue(tmp_path, cfg, {"doc_id": doc_id, "fhir_file": "../../fuera.fhir.json"}, {"doc_id": "no-existe"})
    res = verificaciones.apply(cfg, q)
    assert (res.marked, res.missing) == (1, ["no-existe"])
    assert _doc(cfg, tmp_path)[2] == "revisado"


def test_queue_ignores_path_of_another_document(cfg, extractor, tmp_path):
    _run(cfg, extractor)
    _, rel, _ = _doc(cfg, tmp_path)
    q = _queue(tmp_path, cfg, {"doc_id": "otro-documento", "fhir_file": rel})
    res = verificaciones.apply(cfg, q)
    assert (res.marked, res.missing) == (0, ["otro-documento"])
    assert _doc(cfg, tmp_path)[2] != "revisado"
