# json-fhir-creator (`salud-fhir`)

Convierte los documentos clínicos de la familia (PDF, escaneos, texto) en recursos **FHIR R4** (JSON) con un modelo de
lenguaje: **local** (Ollama, nada sale del equipo) o **Amazon Bedrock** (Claude Haiku, región UE). Corre en el PC de
trabajo y escribe en una subcarpeta `FHIR` dentro de la carpeta `salud`, que puede ser una carpeta
sincronizada con un servidor remoto.

Los ficheros generados los sirve **[tiny-fhir-server](https://github.com/mahdsip/tiny-fhir-server)**, un servidor
FastAPI mínimo que expone los Bundle como API REST FHIR R4 con autenticación Bearer. Encima de él puede ir un servidor
MCP para que los agentes de IA consulten los datos. Este proyecto solo genera los JSON.

> **Datos médicos.** El repositorio contiene solo código y plantillas. La configuración real
> (`~/.config/salud-fhir/config.toml`), el estado y los ficheros FHIR no se versionan.

## Arquitectura

Componentes y módulos de `src/salud_fhir`. Las flechas indican quién usa a quién.

```mermaid
flowchart LR
    subgraph ext_in["Entrada (solo lectura)"]
        docs[("Carpeta de documentos<br/>salud/persona/…<br/>PDF, escaneos, texto")]
        cfgfile[/"config.toml<br/>(fuera del repositorio)"/]
    end

    subgraph app["salud_fhir"]
        cli["cli<br/>órdenes de línea de comandos"]
        config["config<br/>carga y valida config.toml"]
        pipeline["pipeline<br/>orquesta una ejecución"]
        scan["scan<br/>busca documentos nuevos o cambiados"]
        state["state<br/>hashes y estado por fichero"]
        text["text<br/>pdftotext / OCR"]
        llm["llm<br/>cliente Ollama + esquema JSON"]
        bedrock["bedrock<br/>cliente Bedrock Converse<br/>(opcional)"]
        extraction["extraction<br/>verifica lo propuesto contra el texto"]
        units["units<br/>unidades → UCUM, números"]
        textutil["textutil<br/>normalización de texto y fechas"]
        loinc["loinc<br/>tabla LOINC verificada"]
        fhir_build["fhir_build<br/>construye y valida FHIR R4"]
        resumen["resumen<br/>resumen por persona y aprobación"]
        writer["writer<br/>escritura atómica y confinada"]
    end

    subgraph ext_tools["Herramientas y servicios externos"]
        poppler["pdftotext / pdftoppm"]
        tesseract["tesseract (OCR)"]
        ollama["Ollama<br/>(modelo local)"]
        aws["Amazon Bedrock<br/>(región UE)"]
        fhirlib["fhir.resources<br/>(validación R4)"]
    end

    subgraph ext_out["Salida"]
        out[("salud/FHIR/persona/…/*.fhir.json<br/>carpeta sincronizada")]
        statedir[("~/.local/state/salud-fhir<br/>estado e informe")]
    end

    cli --> config & pipeline & resumen & loinc & llm & bedrock & scan & state & text
    config --> cfgfile
    pipeline --> scan & state & text & llm & bedrock & extraction & fhir_build & writer
    scan --> docs
    text --> docs
    text --> poppler & tesseract
    llm --> ollama
    bedrock --> aws & poppler
    extraction --> units & textutil & loinc
    loinc --> textutil
    fhir_build --> loinc & fhirlib
    resumen --> fhir_build & writer & textutil
    writer --> out
    state --> statedir
```

El conjunto completo, con los otros dos componentes:

```mermaid
flowchart LR
    gen["json-fhir-creator<br/>(PC de trabajo)"] -->|escribe *.fhir.json| nc[("Carpeta remota FHIR<br/>(WebDAV)")]
    nc -->|WebDAV, solo lectura| srv["tiny-fhir-server<br/>API REST FHIR R4"]
    srv -->|HTTP + Bearer| mcp["servidor MCP<br/>(opcional)"]
    mcp --> agent["agente de IA"]
```

## Tecnologías

| Componente | Uso |
|---|---|
| Python 3.11+ | Lenguaje; `tomllib` para la configuración y `urllib` para hablar con Ollama |
| [fhir.resources](https://pypi.org/project/fhir.resources/) | Modelos FHIR R4 para validar cada recurso antes de escribirlo |
| [Ollama](https://ollama.com/) | Modelo de lenguaje local (por defecto), con salida JSON forzada por esquema |
| boto3 (opcional) | Cliente de Amazon Bedrock (API Converse) |
| poppler-utils (`pdftotext`, `pdftoppm`) | Texto de los PDF y páginas como imagen para Bedrock |
| tesseract-ocr | OCR de escaneos e imágenes |
| [CIMA REST API](https://cima.aemps.es/cima/rest/) (AEMPS) | Códigos ATC de la medicación |
| Terraform (opcional) | Usuario IAM con permiso mínimo para Bedrock |
| pytest | Pruebas, con documentos inventados y un modelo simulado |

## Cómo funciona

```
salud/<persona>/…/documento.pdf ──► texto (pdftotext, o OCR si es un escaneo)
                                 ──► modelo local: propone datos (JSON con esquema)
                                 ──► verificación en código: solo se conserva lo que está literalmente en el texto
                                 ──► construcción de FHIR (códigos LOINC de una tabla verificada, ATC de la AEMPS) + validación R4
                                 ──► salud/FHIR/<persona>/<año>/<fecha>_<tipo>_<hash8>.fhir.json
```

Reglas que protegen la fiabilidad (es información médica):

- **El modelo solo propone.** Cada nombre, valor y unidad debe aparecer literalmente en el documento, con el número completo
  (un `9` no vale si el texto dice `92`). Lo que no pasa la comprobación se descarta y se cuenta (`datos_descartados`).
- **Los números y las fechas los interpreta el código**, no el modelo. La fecha del documento se comprueba también en el texto.
- **El modelo no elige códigos.** Los LOINC salen de `src/salud_fhir/data/loinc.json`, verificado contra un servidor de
  terminología (`salud-fhir verificar-loinc`). El código depende de la unidad: glucosa en mg/dL y en mmol/L son códigos
  distintos, así que con una unidad no admitida el resultado se escribe **solo con texto**, sin código.
- **Medicación con código ATC**, sin modelo de lenguaje: el nombre escrito en el documento se reduce a sus primeras
  palabras (sin dosis ni forma) y se busca en la [API pública CIMA](https://cima.aemps.es/cima/rest/) de la AEMPS. Solo
  cuentan los medicamentos cuyo nombre empieza por esas palabras (así "omeprazol" no coge esomeprazol ni "ibuprofeno" un
  antigripal que lo contiene), y sus ATC tienen que coincidir: el mismo código de sustancia (7 caracteres) o, como mínimo,
  el mismo subgrupo químico (5). Si no, no hay código. El texto original se conserva siempre y la codificación lleva
  `userSelected = false` (asignada automáticamente). Detalle paso a paso en
  [Códigos ATC de la medicación](#códigos-atc-de-la-medicación).
- **Todo sale como borrador**: `meta.tag = borrador`, resultados en `status = preliminary`. Tras revisar un fichero,
  `salud-fhir aprobar RUTA` lo marca como `revisado` y `final`.
- **Aprobación automática** (`aprobacion_automatica = true` en `[opciones]`): los ficheros salen ya como `final`, pero
  con la etiqueta `aprobado_auto` ("sin revisión humana"), nunca `revisado`. Así se sabe qué falta por revisar. Revisar
  después sigue siendo `salud-fhir aprobar RUTA`, que cambia `aprobado_auto` por `revisado`. Para aplicarla a ficheros
  ya generados: `salud-fhir aprobar --automatico ~/…/salud/FHIR` (no toca lo ya revisado). Los ficheros `aprobado_auto`
  se pueden regenerar con `--reprocesar-descartes`; los `revisado`, no.
- Cada documento lleva su `DocumentReference` (con el SHA-256 del original) y un `Provenance` con el modelo usado.
- **Nunca se modifica ni se borra un original**, ni un fichero ya generado. Si un documento cambia, se genera uno nuevo y el
  anterior se lista como posible huérfano en `~/.local/state/salud-fhir/ultimo_informe.json`.
- Las escrituras son atómicas (`.part` y renombrado): un cliente de sincronización no sube ficheros a medias.

## Códigos ATC de la medicación

El código **ATC** (clasificación Anatómica, Terapéutica y Química de la OMS) se obtiene de **CIMA**, la API pública de
la Agencia Española de Medicamentos (AEMPS). Es una búsqueda determinista, sin modelo de lenguaje, y se hace una vez por
cada nombre de medicamento escrito en el documento (`src/salud_fhir/atc.py`).

**1. Limpiar el nombre** (`atc.query_for`): se corta desde el primer paréntesis, se pasa a minúsculas sin tildes y se
para en el primer número, unidad de dosis, forma farmacéutica o palabra de pauta (mg, comprimidos, cápsulas, cada,
efg…). "Ibuprofeno 600 mg cada 8 horas" → `ibuprofeno`; "Ácido acetilsalicílico 100 mg" → `acido acetilsalicilico`;
"Paracetamol (si dolor)" → `paracetamol`. Los nombres de menos de 3 caracteres no se buscan.

**2. Buscar en CIMA por nombre**:

```
GET https://cima.aemps.es/cima/rest/medicamentos?nombre=omeprazol&pagina=1&pagesize=25
```

CIMA busca el término en cualquier parte del nombre del producto, así que "omeprazol" también devuelve productos de
ESOMEPRAZOL e "ibuprofeno" devuelve antigripales como "GRIPPOSTAD CON IBUPROFENO". Se leen hasta 4 páginas.

**3. Quedarse solo con los productos exactos**: cuenta un producto si su nombre, normalizado igual, es el término o
empieza por el término seguido de un espacio. "OMEPRAZOL CINFA 20 mg" se queda; ESOMEPRAZOL y las combinaciones, no.
Los nombres comerciales funcionan igual: "adiro" se queda con "ADIRO 100 MG…". Como mucho 5 productos, primero los
comercializados.

**4. Leer el ATC de cada producto**:

```
GET https://cima.aemps.es/cima/rest/medicamento?nregistro=<número de registro>
```

El detalle trae la jerarquía ATC del producto. Para un omeprazol: `A02B` (nivel 3), `A02BC` inhibidores de la bomba de
protones (nivel 4), `A02BC01` omeprazol (nivel 5, la sustancia).

**5. Decidir, con prudencia**:

| Caso | Resultado |
|---|---|
| Todos los productos tienen el mismo código de sustancia | Ese código, p. ej. `A02BC01` |
| No coinciden, pero comparten subgrupo químico (5 caracteres) | El subgrupo, p. ej. `C09AA` (IECA) |
| Solo comparten algo más amplio, o nada; o ningún producto empieza por el nombre | Sin código |

**6. Escribirlo en FHIR**, junto al texto original, que no se cambia nunca:

```json
"medicationCodeableConcept": {
  "text": "Omeprazol 20 mg",
  "coding": [{"system": "http://www.whocc.no/atc", "code": "A02BC01",
              "display": "omeprazol", "userSelected": false}]
}
```

`userSelected: false` indica que el código lo ha asignado el programa, no una persona. Una medicación que ya tiene
código no se toca.

**Detalles**:
- **Caché**: cada nombre limpio se consulta una sola vez. La respuesta, también "sin código", se guarda en
  `~/.local/state/salud-fhir/atc_cache.json` (permisos 600). Un error de red no se guarda: se reintenta en la siguiente ejecución.
- **Ritmo**: al menos 0,2 s entre llamadas a CIMA.
- **Qué sale del equipo**: solo el nombre del medicamento. Nada de la persona ni del documento.
- **Cuándo se ejecuta**: automáticamente para documentos nuevos (`salud-fhir ejecutar`) y con `salud-fhir codificar-atc`
  para ficheros ya generados (no toca los revisados por una persona). Se desactiva con `codigos_atc = false` en `[opciones]`.

**Límites conocidos**:
- Abreviaturas ("AAS"), nombres comerciales poco comunes o errores de OCR en el nombre no encuentran producto y se quedan
  sin código.
- Con un nombre comercial, el nombre de la sustancia ATC no aparece en el texto del documento: son los códigos que más
  conviene revisar.
- CIMA también devuelve el `vtm` de cada producto, un identificador de concepto SNOMED CT del principio activo. Todavía no
  se usa; se podría añadir como codificación SNOMED CT con una licencia de afiliado.

## Motores

| Motor | Qué sale del equipo | Velocidad (prueba real) | Coste |
|---|---|---|---|
| `ollama` (por defecto) | Nada | 1–6 min por documento; `glm4:9b` entra en bucle con texto de OCR | 0 |
| `bedrock` | El texto de cada documento y, en escaneos y fotos, sus imágenes | ~7 s por documento | ~0,007 $ por documento con Haiku 4.5 |

Con Bedrock, los PDF con texto se envían como texto; los escaneos y las fotos, como imágenes junto con su texto de OCR
local. La respuesta se fuerza a JSON con una herramienta (`toolChoice`). La verificación es la misma: un valor solo se
conserva si está literalmente en el texto (en escaneos, en el texto del OCR local; si el OCR lee mal un valor, el valor
se descarta, nunca se inventa). Cada ejecución imprime los tokens y el coste estimado.

```bash
pip install -e ".[bedrock]"
salud-fhir ejecutar --motor bedrock --limite 3 -v      # o motor = "bedrock" en la configuración
```

Credenciales: el perfil de `[bedrock] perfil`. Para el temporizador semanal hace falta una credencial que no caduque y
con el mínimo permiso (`bedrock:InvokeModel` solo sobre el perfil de inferencia elegido): una sesión de `aws login` o
SSO caduca y la ejecución programada fallaría.

## Estructura de salida

```
salud/FHIR/
└── <Persona>/
    ├── 00_Resumen_Clinico/
    │   ├── patient.fhir.json            Bundle: Patient (+ grupo sanguíneo como Observation LOINC 882-1, si lo configuras)
    │   ├── alergias_vacunas.fhir.json   Bundle: AllergyIntolerance + Immunization de todos los documentos
    │   └── medicacion.fhir.json         Bundle: MedicationStatement (estado "unknown": viene de documentos antiguos)
    └── 2025/
        └── 2025-04-12_analitica_ab12cd34.fhir.json
            Bundle: DocumentReference, DiagnosticReport, Observation (con LOINC y UCUM), Condition,
                    MedicationStatement, AllergyIntolerance, Immunization y Provenance
```

El resumen se reconstruye a partir de los ficheros por documento y solo se reescribe si cambia (para no disparar
sincronizaciones inútiles). Los diagnósticos se escriben como `Condition` en la lista de problemas con
`verificationStatus = unconfirmed`, y sin `clinicalStatus`, porque un informe antiguo no dice si sigue vigente.

La persona se identifica por su carpeta (el identificador FHIR es opaco: `p-` + hash), nunca por DNI.

## Instalación

```bash
cd ~/Software/json-fhir-creator
python3 -m venv .venv && .venv/bin/pip install -e .

# OCR para los PDF escaneados y las imágenes (sin esto quedan como "pendiente_ocr")
sudo apt install tesseract-ocr tesseract-ocr-spa

.venv/bin/salud-fhir init --source ~/salud
$EDITOR ~/.config/salud-fhir/config.toml     # descomenta las carpetas que sean personas
```

## Uso

```bash
salud-fhir escanear                     # cuenta lo nuevo y lo pendiente, sin procesar
salud-fhir ejecutar --limite 3 -v       # primera prueba con pocos documentos
salud-fhir ejecutar                     # todo lo nuevo o cambiado
salud-fhir aprobar ~/…/salud/FHIR/<Persona>/2025/<fichero>.fhir.json
salud-fhir aprobar --automatico ~/…/salud/FHIR   # aprobar sin revisión lo que siga en borrador
salud-fhir resumen                      # reconstruir 00_Resumen_Clinico
salud-fhir codificar-atc                # añadir ATC a la medicación de ficheros ya generados (no toca lo revisado)
salud-fhir verificar-loinc              # comprobar la tabla LOINC en línea
```

La primera pasada tarda: con `glm4:9b` un documento corto son decenas de segundos. Los documentos repetidos (mismo
contenido) se detectan por hash y no vuelven a pasar por el modelo.

### Ejecución semanal

```bash
mkdir -p ~/.config/systemd/user
cp deploy/salud-fhir.service deploy/salud-fhir.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now salud-fhir.timer
systemctl --user list-timers salud-fhir.timer
journalctl --user -u salud-fhir          # resultado de las ejecuciones
```

Lunes a las 09:00. Si el equipo estaba apagado, se ejecuta al encender (`Persistent=true`).

## Importante: familIA y la carpeta FHIR

Si además usas [familIA](https://github.com/mahdsip/familIA): su script de sincronización (`scripts/sync_docs.sh`) sube a AWS los tipos de fichero de
`allowed_extensions`, y esa lista **incluye `json`**. Si `salud` es una de sus carpetas de origen, los FHIR se subirían a
S3 y a la base de conocimiento de Bedrock.

Para evitarlo, añade `"FHIR"` a `options.exclude_path_patterns` en `familia.config.json` (no a `ignore_folders`: esa
opción solo elige el tema de cada documento y no excluye nada). La comparación es por subcadena y sin distinguir
mayúsculas, así que `FHIR` también cubre cualquier fichero `*.fhir.json`. Ten en cuenta que, al definir esa lista, deja de
aplicarse la lista por defecto del script (DICOM, OsiriX, visores…): hay que **conservar los patrones que ya tengas**.
Hazlo antes de activar el temporizador.

## Limitaciones

- La extracción por modelo local no es perfecta: revisa los ficheros antes de aprobarlos. `datos_descartados` y
  `revision` en el estado indican documentos donde el modelo propuso algo que no estaba en el texto.
- Los códigos LOINC cubren las pruebas más habituales (hemograma, bioquímica, lípidos, tiroides, vitaminas, constantes).
  Las demás se escriben solo con su nombre.
- ATC: un nombre comercial raro, una abreviatura ("AAS") o un error de OCR en el nombre no encuentran producto en CIMA y
  quedan sin código. Los diagnósticos, alergias y vacunas aún van solo con texto (SNOMED CT, pendiente de licencia).
- Los DICOM no se procesan (son imágenes, no texto). Las carpetas con software de visor se omiten.
- La documentación de Word y los Excel no se leen todavía.

## Desarrollo

```bash
.venv/bin/python -m pytest -q
```

Las pruebas usan documentos inventados y un modelo simulado.

## Licencia

[GPL-3.0](LICENSE). Copyright (C) 2026 mahdsip.
