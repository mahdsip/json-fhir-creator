import json
from pathlib import Path

import pytest

from salud_fhir.config import Config, Persona, persona_id
from salud_fhir.llm import Extractor

LAB_TEXT = """LABORATORIO CLINICO DEMO
Fecha de extracción: 12/04/2025
HEMATOLOGÍA
Hemoglobina        13,5 g/dL     (12,0 - 16,0)
Leucocitos         11.200 /µL    (4.000 - 10.000)
Glucosa            92 mg/dL      (70 - 100)
Colesterol total   245 mg/dL     (0 - 200)
Tratamiento actual: Ibuprofeno 600 mg cada 8 horas
Alergias: Penicilina (urticaria)
Vacunas: Tétanos 03/05/2019
""" + ("Observaciones del laboratorio sin datos relevantes. " * 3)

LLM_ANSWER = {
    "tipo_documento": "analitica",
    "fecha_documento": "2025-04-12",
    "observaciones": [
        {"nombre": "Hemoglobina", "valor": "13,5", "unidad": "g/dL", "ref_min": "12,0", "ref_max": "16,0", "ref_texto": ""},
        {"nombre": "Leucocitos", "valor": "11.200", "unidad": "/µL", "ref_min": "4.000", "ref_max": "10.000", "ref_texto": ""},
        {"nombre": "Glucosa", "valor": "92", "unidad": "mg/dL", "ref_min": "70", "ref_max": "100", "ref_texto": ""},
        {"nombre": "Colesterol total", "valor": "245", "unidad": "mg/dL", "ref_min": "0", "ref_max": "200", "ref_texto": ""},
        {"nombre": "Ferritina", "valor": "55", "unidad": "ng/mL", "ref_min": "", "ref_max": "", "ref_texto": ""},   # invented
        {"nombre": "Glucosa", "valor": "9", "unidad": "mg/dL", "ref_min": "", "ref_max": "", "ref_texto": ""},        # '9' is only part of '92'
    ],
    "diagnosticos": [],
    "medicacion": [{"nombre": "Ibuprofeno", "dosis": "600 mg", "pauta": "cada 8 horas"}],
    "alergias": [{"sustancia": "Penicilina", "reaccion": "urticaria"}, {"sustancia": "Polen", "reaccion": ""}],  # Polen invented
    "vacunas": [{"nombre": "Tétanos", "fecha": "2019-05-03"}],
}


class FakeLlm:
    def __init__(self, answer=LLM_ANSWER):
        self.answer, self.calls = answer, 0

    def __call__(self, payload):
        self.calls += 1
        return {"message": {"content": json.dumps(self.answer)}}


@pytest.fixture
def llm():
    return FakeLlm()


@pytest.fixture
def extractor(llm):
    return Extractor(llm, "modelo-de-prueba")


@pytest.fixture
def cfg(tmp_path):
    source = tmp_path / "salud"
    (source / "PersonaA" / "2025").mkdir(parents=True)
    (source / "PersonaA" / "2025" / "analitica.txt").write_text(LAB_TEXT, encoding="utf-8")
    state = tmp_path / "state"
    return Config(source_dir=source, output_dir=source / "FHIR", state_dir=state,
                  personas={"PersonaA": Persona("PersonaA", persona_id("PersonaA"), "Ana", "Prueba", "1980-01-02", "female", "A+")},
                  extensions=("txt", "pdf"), model="modelo-de-prueba")
