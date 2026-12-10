import json

import pytest

from salud_fhir import config, pipeline, resumen, text as textmod
from salud_fhir.state import AlreadyRunning, State
from salud_fhir.writer import UnsafePath, safe_path, write_json


def do_run(cfg, extractor, **kw):
    with State(cfg.state_dir) as st:
        return pipeline.run(cfg, extractor, st, ocr_ok=False, **kw)


def test_end_to_end_writes_bundle_and_is_idempotent(cfg, extractor, llm):
    rep = do_run(cfg, extractor)
    assert rep.procesados == 1 and len(rep.escritos) == 1
    out = cfg.output_dir / rep.escritos[0]
    assert out.is_file() and out.name.startswith("2025-04-12_analitica_") and out.parent.name == "2025"
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    calls = llm.calls
    rep2 = do_run(cfg, extractor)
    assert rep2.procesados == 0 and rep2.sin_cambios == 1 and llm.calls == calls
    assert not list(cfg.output_dir.rglob("*.part"))


def test_never_modifies_or_deletes_originals(cfg, extractor):
    src = cfg.source_dir / "PersonaA" / "2025" / "analitica.txt"
    before = (src.read_bytes(), src.stat().st_mtime_ns)
    do_run(cfg, extractor)
    assert (src.read_bytes(), src.stat().st_mtime_ns) == before


def test_duplicate_file_does_not_call_the_model_again(cfg, extractor, llm):
    do_run(cfg, extractor)
    calls = llm.calls
    dup = cfg.source_dir / "PersonaA" / "2025" / "copia.txt"
    dup.write_bytes((cfg.source_dir / "PersonaA" / "2025" / "analitica.txt").read_bytes())
    rep = do_run(cfg, extractor)
    assert rep.duplicados == 1 and llm.calls == calls and len(list(cfg.output_dir.rglob("*_analitica_*.fhir.json"))) == 1


def test_changed_document_is_reprocessed_and_old_output_reported_not_deleted(cfg, extractor):
    first = do_run(cfg, extractor).escritos[0]
    src = cfg.source_dir / "PersonaA" / "2025" / "analitica.txt"
    src.write_text(src.read_text(encoding="utf-8") + "\nHemoglobina 13,5 g/dL (corregido)\n", encoding="utf-8")
    rep = do_run(cfg, extractor)
    assert rep.procesados == 1 and rep.huerfanos == [first] and (cfg.output_dir / first).exists()


def test_scanned_pdf_without_ocr_is_marked_pending_and_retried(cfg, extractor, tmp_path):
    pdf = cfg.source_dir / "PersonaA" / "escaneo.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")

    def no_text(path, lang):
        if path.suffix == ".pdf":
            raise textmod.OcrUnavailable("sin capa de texto")
        return textmod.extract_text(path, lang)

    rep = do_run(cfg, extractor, text_fn=no_text)
    assert rep.pendientes_ocr == ["PersonaA/escaneo.pdf"]
    with State(cfg.state_dir) as st:
        assert st.files["PersonaA/escaneo.pdf"]["estado"] == "pendiente_ocr"


def test_one_failing_file_does_not_stop_the_run(cfg, extractor):
    (cfg.source_dir / "PersonaA" / "roto.txt").write_text("x" * 200, encoding="utf-8")

    def flaky(path, lang):
        if path.name == "roto.txt":
            raise OSError("boom")
        return textmod.extract_text(path, lang)

    rep = do_run(cfg, extractor, text_fn=flaky)
    assert rep.errores == [("PersonaA/roto.txt", "OSError")] and rep.procesados == 1


def test_scan_skips_software_folders_output_folder_and_hidden(cfg):
    from salud_fhir.scan import scan
    viewer = cfg.source_dir / "PersonaA" / "CD"
    viewer.mkdir()
    (viewer / "viewer.dll").write_bytes(b"x")
    (viewer / "ayuda.txt").write_text("y" * 200)
    (cfg.output_dir / "PersonaA").mkdir(parents=True)
    (cfg.output_dir / "PersonaA" / "a.txt").write_text("z" * 200)
    (cfg.source_dir / "PersonaA" / ".oculto.txt").write_text("h" * 200)
    rels = [c.rel for c in scan(cfg).candidates]
    assert rels == ["PersonaA/2025/analitica.txt"]
    assert scan(cfg).pruned_dirs == ["PersonaA/CD"]


def test_summary_is_built_from_documents_and_not_rewritten_when_unchanged(cfg, extractor):
    do_run(cfg, extractor)
    p = cfg.personas["PersonaA"]
    assert len(resumen.rebuild(cfg, p)) == 5            # 3 FHIR summaries + resumen.md + resumen_ips.fhir.json
    assert resumen.rebuild(cfg, p) == []
    meds = json.loads((cfg.output_dir / "PersonaA" / "00_Resumen_Clinico" / "medicacion.fhir.json").read_text())
    assert meds["entry"][0]["resource"]["medicationCodeableConcept"]["text"] == "Ibuprofeno"
    pat = json.loads((cfg.output_dir / "PersonaA" / "00_Resumen_Clinico" / "patient.fhir.json").read_text())
    assert [e["resource"]["resourceType"] for e in pat["entry"]] == ["Patient", "Observation"]


def test_approve_marks_reviewed_and_final(cfg, extractor):
    out = cfg.output_dir / do_run(cfg, extractor).escritos[0]
    n, personas = resumen.approve(cfg, out)
    assert n == 1 and personas == {"PersonaA"}
    entries = json.loads(out.read_text())["entry"]
    obs = next(e["resource"] for e in entries if e["resource"]["resourceType"] == "Observation")
    assert obs["status"] == "final" and obs["meta"]["tag"][0]["code"] == "revisado"


def test_approve_refuses_paths_outside_output(cfg, tmp_path):
    with pytest.raises(ValueError):
        resumen.approve(cfg, cfg.source_dir / "PersonaA")


def test_writer_refuses_to_escape_output(cfg):
    with pytest.raises(UnsafePath):
        safe_path(cfg.output_dir, "..", "fuera.json")
    with pytest.raises(UnsafePath):
        write_json(cfg.output_dir, ("PersonaA", "..", "..", "x.json"), {})


def test_second_run_in_parallel_is_refused(cfg):
    with State(cfg.state_dir):
        with pytest.raises(AlreadyRunning):
            State(cfg.state_dir).__enter__()


def test_config_rejects_state_inside_synced_folder(tmp_path):
    src = tmp_path / "salud"
    src.mkdir()
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(f'source_dir = "{src}"\nstate_dir = "{src}/estado"\n[personas.A]\n')
    with pytest.raises(config.ConfigError, match="state_dir"):
        config.load(cfgfile)


def test_pdftotext_text_layer_is_used_and_scan_needs_ocr():
    class R:
        def __init__(self, out, rc=0):
            self.stdout, self.returncode = out, rc

    from pathlib import Path
    good = textmod.extract_text(Path("a.pdf"), runner=lambda c: R("palabra " * 40), which=lambda n: None)
    assert good.method == "pdftotext"
    with pytest.raises(textmod.OcrUnavailable):
        textmod.extract_text(Path("a.pdf"), runner=lambda c: R(""), which=lambda n: None)


def test_redo_discards_regenerates_drafts_but_never_approved_files(cfg, extractor, llm):
    rep = do_run(cfg, extractor)
    out = rep.escritos[0]
    calls = llm.calls
    assert do_run(cfg, extractor, redo_discards=True).procesados == 1 and llm.calls == calls + 1   # draft with discards: redone
    resumen.approve(cfg, cfg.output_dir / out)
    assert do_run(cfg, extractor, redo_discards=True).procesados == 0                              # approved: left alone
    assert (cfg.output_dir / out).exists()


def _tags(bundle: dict) -> set[str]:
    return {t["code"] for e in bundle["entry"] for t in e["resource"].get("meta", {}).get("tag", [])}


def test_auto_approve_outputs_final_with_its_own_tag(cfg, extractor):
    import dataclasses
    cfg = dataclasses.replace(cfg, auto_approve=True)
    out = cfg.output_dir / do_run(cfg, extractor).escritos[0]
    bundle = json.loads(out.read_text())
    assert _tags(bundle) == {"aprobado_auto"}
    for e in bundle["entry"]:
        if e["resource"]["resourceType"] in ("Observation", "DiagnosticReport"):
            assert e["resource"]["status"] == "final"
    resumen.rebuild(cfg, cfg.personas["PersonaA"])
    pat = json.loads((cfg.output_dir / "PersonaA" / "00_Resumen_Clinico" / "patient.fhir.json").read_text())
    assert pat["entry"][0]["resource"]["meta"]["tag"][0]["code"] == "aprobado_auto"


def test_human_review_replaces_auto_and_auto_never_downgrades_review(cfg, extractor):
    out = cfg.output_dir / do_run(cfg, extractor).escritos[0]
    resumen.approve(cfg, out, automatic=True)
    assert _tags(json.loads(out.read_text())) == {"aprobado_auto"}
    resumen.approve(cfg, out)
    assert _tags(json.loads(out.read_text())) == {"revisado"}
    n, _ = resumen.approve(cfg, cfg.output_dir, automatic=True)
    assert n == 0 and _tags(json.loads(out.read_text())) == {"revisado"}
