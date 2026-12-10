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
- **El modelo no elige códigos** (ver [Codificación](#codificación)). Los LOINC salen de `src/salud_fhir/data/loinc.json`, verificado contra un servidor de
  terminología (`salud-fhir verificar-loinc`). El código depende de la unidad: glucosa en mg/dL y en mmol/L son códigos
  distintos, así que con una unidad no admitida el resultado se escribe **solo con texto**, sin código.
- **Medicación con código ATC**, sin modelo de lenguaje: el nombre escrito en el documento se reduce a sus primeras
  palabras (sin dosis ni forma) y se busca en la [API pública CIMA](https://cima.aemps.es/cima/rest/) de la AEMPS. Solo
  cuentan los medicamentos cuyo nombre empieza por esas palabras (así "omeprazol" no coge esomeprazol ni "ibuprofeno" un
  antigripal que lo contiene), y sus ATC tienen que coincidir: el mismo código de sustancia (7 caracteres) o, como mínimo,
  el mismo subgrupo químico (5). Si no, no hay código. El texto original se conserva siempre y la codificación lleva
  `userSelected = false` (asignada automáticamente). Detalle paso a paso en
  [ATC: medicación](#atc-medicación).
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

## Codificación

Cada recurso conserva siempre el texto literal del documento. Encima se añaden códigos de tres estándares, cada uno para
lo que mejor describe. **El modelo de lenguaje no elige ningún código**: o sale de una tabla verificada, o de una
consulta determinista a una fuente oficial, o (SNOMED CT, pendiente) de una lista cerrada de candidatos de la terminología
oficial.

| Estándar | Qué codifica | Fuente | Cómo se asigna | Estado |
|---|---|---|---|---|
| **LOINC** | Resultados de laboratorio y constantes vitales (`Observation`) | Tabla propia `src/salud_fhir/data/loinc.json`, verificada contra un servidor de terminología | Nombre de la prueba + unidad compatible | En uso |
| **ATC** (OMS) | Medicación (`MedicationStatement`) | API pública CIMA de la AEMPS | Búsqueda por nombre; los productos tienen que coincidir | En uso |
| **SNOMED CT** | Diagnósticos (`Condition`), alergias (`AllergyIntolerance`), vacunas (`Immunization`) | Edición en español + Extensión para España (Ministerio de Sanidad) | Candidatos de la terminología; el modelo solo elige entre ellos | Pendiente de licencia |

| Estándar | `system` en FHIR |
|---|---|
| LOINC | `http://loinc.org` |
| ATC | `http://www.whocc.no/atc` |
| SNOMED CT | `http://snomed.info/sct` |
| Unidades (UCUM) | `http://unitsofmeasure.org` |

### LOINC: resultados y constantes

**1. Normalizar la unidad a UCUM** (`units.normalize_unit`): "mg/dl" → `mg/dL`, "µUI/mL" → `u[IU]/mL`, "°C" → `Cel`, y las
formas habituales de escribir los recuentos: "x 10³ µl", "·10³/µl", "10^9^/l" → `10*3/uL`, `10*9/L`; también "kgs", "cms",
"litros", "litros/s" o "sg" (segundos). Una unidad desconocida se queda como texto, sin código UCUM.

**2. Interpretar el número** (`units.parse_value`): coma o punto decimal, separador de miles en recuentos
("11.200 /µL" → 11200) y comparadores ("<0,5" → 0,5 con `comparator = "<"`).

**3. Buscar el código** (`loinc.lookup`): el nombre de la prueba se normaliza (minúsculas, sin tildes, sin paréntesis y
sin "en suero", "en sangre"…) y se compara con los alias en español de la tabla. **El código solo se asigna si la unidad
del documento es compatible** con la propiedad del código: el mismo análisis con otra unidad es otro código LOINC
(glucosa en mg/dL es `2345-7`; en mmol/L sería otro), y el porcentaje y el valor absoluto de un leucocito también
(neutrófilos % `770-8`, neutrófilos absolutos `751-8`). Con una unidad no admitida, el resultado se escribe **solo con
texto**. Los resultados en texto ("Negativo", "+") solo encajan con códigos cualitativos, como los de la tira de orina, y
solo si el nombre lo deja claro ("glucosa en orina", no "glucosa").

**4. Completar la observación**: categoría `laboratory` o `vital-signs`, rango de referencia si el documento lo trae e
interpretación (`H` alto, `L` bajo, `N` normal) calculada por el código a partir de ese rango, nunca por el modelo.

**La tabla**: 86 códigos: hemograma y fórmula leucocitaria, volumen plaquetar medio, bioquímica, lípidos (incluido VLDL),
función hepática y renal (incluido BUN), iones, tiroides, vitaminas, hierro, PCR, PSA, coagulación (tiempo de protrombina,
TTPA y su ratio, INR, fibrinógeno), tira de orina (glucosa, proteínas, cetonas, bilirrubina, urobilinógeno, nitritos,
leucocitos, hematíes, densidad, pH), espirometría (FVC, FEV1, FEV1/FVC, FEF 25-75 %, PEF), constantes vitales y perímetro
abdominal, con sus grupos de unidades compatibles. **El índice de Quick (%) no se codifica**: no tiene un equivalente
LOINC limpio (5894-1 es un cociente de tiempos y 3289-6 mide la actividad del factor II). El nombre oficial de cada código está en la tabla y se comprueba con `salud-fhir verificar-loinc` contra
[tx.fhir.org](https://tx.fhir.org). El grupo sanguíneo del paciente, si se configura, se escribe como `Observation`
LOINC `882-1`. Las pruebas que no están en la tabla se escriben solo con su nombre.

### ATC: medicación

El código **ATC** (clasificación Anatómica, Terapéutica y Química de la OMS) se obtiene de **CIMA**, la API pública de
la Agencia Española de Medicamentos (AEMPS). Es una búsqueda determinista, sin modelo de lenguaje, y se hace una vez por
cada nombre de medicamento escrito en el documento (`src/salud_fhir/atc.py`).

#### Paso a paso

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

**3. Quedarse solo con los productos exactos** (y, si no hay ninguno, buscar de nuevo quitando palabras del final, como el
nombre de un laboratorio: "Analgex Laboratorios Sur" → "analgex", pero nunca hasta quedarse en una palabra genérica como "complejo"
o "ácido"; y por último por **principio activo**, solo con productos de una única sustancia, que sea exactamente esa): cuenta un producto si su nombre, normalizado igual, es el término o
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

**Correcciones confirmadas**: un nombre mal escrito (OCR o errata) no se adivina. Si tú confirmas la corrección, se pone
en la configuración privada y se aplica antes de buscar:

```toml
[atc.correcciones]
"Paracetamo" = "Paracetamol"
```

#### Detalles
- **Caché**: cada nombre limpio se consulta una sola vez. La respuesta, también "sin código", se guarda en
  `~/.local/state/salud-fhir/atc_cache.json` (permisos 600). Un error de red no se guarda: se reintenta en la siguiente ejecución.
- **Ritmo**: al menos 0,2 s entre llamadas a CIMA.
- **Qué sale del equipo**: solo el nombre del medicamento. Nada de la persona ni del documento.
- **Cuándo se ejecuta**: automáticamente para documentos nuevos (`salud-fhir ejecutar`) y con `salud-fhir codificar-atc`
  para ficheros ya generados (no toca los revisados por una persona). Se desactiva con `codigos_atc = false` en `[opciones]`.

#### Límites conocidos
- Abreviaturas ("AAS"), nombres comerciales poco comunes o errores de OCR en el nombre no encuentran producto y se quedan
  sin código.
- Con un nombre comercial, el nombre de la sustancia ATC no aparece en el texto del documento: son los códigos que más
  conviene revisar.
- CIMA también devuelve el `vtm` de cada producto, un identificador de concepto SNOMED CT del principio activo. Todavía no
  se usa; se podría añadir como codificación SNOMED CT con una licencia de afiliado.

### SNOMED CT: diagnósticos, alergias y vacunas (pendiente)

Aún no está implementado: los diagnósticos, las alergias y las vacunas van **solo con texto**.

**Por qué SNOMED CT y no CIE-10-ES**: SNOMED CT describe el problema clínico y es la terminología de referencia para la
historia clínica en el Sistema Nacional de Salud. CIE-10-ES es una clasificación para estadística y facturación. Se puede
añadir más adelante si hace falta, a partir de SNOMED CT.

**Licencia y acceso**: España es miembro de SNOMED International, así que su uso en España es gratuito para quien tenga
**licencia de afiliado**, que concede el Centro Nacional de Referencia del Ministerio de Sanidad (también a particulares).
Con la licencia se descargan los ficheros RF2 de la *Spanish Edition* y de la *Extensión para España*. Los ficheros de
SNOMED CT **no** se incluyen en este repositorio. El Ministerio tiene además un servidor de terminologías (strSNS) con API
REST y FHIR, pensado para las entidades del SNS.

**Diseño previsto** (para no dejar que el modelo invente códigos):
1. Cargar los ficheros RF2 en una base SQLite local con búsqueda de texto sobre las descripciones en español.
2. Para cada diagnóstico, alergia o vacuna, buscar entre 10 y 20 **candidatos**, solo en la jerarquía que corresponde:
   hallazgos clínicos y trastornos (`404684003 |hallazgo clínico|`) para diagnósticos, sustancias (`105590001 |sustancia|`)
   para alergias y productos vacunales para vacunas.
3. El modelo **solo elige uno de esos candidatos** o responde "ninguno".
4. Se comprueba que el concepto existe, está activo y pertenece a la jerarquía, y se añade junto al texto original con
   `userSelected = false`. Los diagnósticos siguen como `verificationStatus = unconfirmed`.
5. Medicación: CIMA ya devuelve el `vtm` de cada producto, un concepto SNOMED CT del principio activo, que se podrá añadir
   junto al ATC.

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
salud-fhir codificar                    # añadir lo que falte (LOINC, unidades UCUM, ATC) a ficheros ya generados
salud-fhir codificar-atc                # solo ATC
salud-fhir snomed-indice                # índice SNOMED CT local a partir de los paquetes RF2
salud-fhir codificar-snomed --estimar   # SNOMED CT + estado de los diagnósticos (sin --estimar llama a Bedrock)
salud-fhir exportar-sqlite              # copia SQLite plana (para Grafana); la publica si hay [grafana] publicar
salud-fhir aplicar-verificaciones       # marcar como revisados los documentos verificados desde Grafana
salud-fhir verificar-loinc              # comprobar la tabla LOINC en línea
```

La primera pasada tarda: con `glm4:9b` un documento corto son decenas de segundos. Los documentos repetidos (mismo
contenido) se detectan por hash y no vuelven a pasar por el modelo.

### SNOMED CT (diagnósticos, alergias y vacunas)

Hace falta la licencia de afiliado de SNOMED CT (gratuita en España, en el Área de Descarga del Ministerio de
Sanidad). Se descargan tres paquetes RF2 de versiones compatibles: **Extensión para España del SNS**, **International
Edition (Dependencia EE SNS)** y **Spanish Edition (Dependencia EE SNS)**, y se dejan sin descomprimir en
`~/.local/share/salud-fhir/snomed/` (o en `[snomed] carpeta`). La licencia no permite redistribuirlos: ni los paquetes
ni el índice van al repositorio ni a la carpeta sincronizada.

`salud-fhir snomed-indice` crea `snomed_es.sqlite` (unos 50 MB, segundos) con los conceptos activos de trastorno,
hallazgo, situación, evento, sustancia, organismo y producto medicinal, su término preferido en español (el de la
Spanish Edition) y una búsqueda de texto con todas sus descripciones en español.

`salud-fhir codificar-snomed` hace una llamada a Bedrock por documento: le pasa el texto del documento y, para cada
diagnóstico, alergia y vacuna, los candidatos del índice. El modelo elige un candidato o ninguno (un código que no
esté entre los candidatos se descarta) y clasifica cada diagnóstico como activo (`clinicalStatus` active), resuelto
(resolved), descartado (`verificationStatus` refuted) o antecedente familiar (se convierte en `FamilyMemberHistory`).
También codifica los ficheros revisados por una persona (conserva la etiqueta). Los documentos hechos se apuntan en
`snomed_hecho.json` con la versión del índice; `--rehacer` los repite. El servicio semanal lo ejecuta tras `ejecutar`.

### Resumen de cada paciente

`salud-fhir resumen` (y cualquier ejecución que cambie documentos) escribe en `00_Resumen_Clinico/` de cada persona:

- `resumen.md`: resumen legible con datos básicos, problemas activos (los mencionados en los últimos 3 años y, aparte,
  los más antiguos), antecedentes personales resueltos, alergias, medicación de los últimos 2 años, vacunas y el último
  valor fuera de rango de cada prueba en los últimos 2 años.
- `resumen_ips.fhir.json`: lo mismo como Bundle `document` con una Composition con las secciones del International
  Patient Summary (problemas 11450-4, antecedentes 11348-0, alergias 48765-2, medicación 10160-0, vacunas 11369-6,
  resultados 30954-2). No se declara conforme al perfil IPS porque parte de los elementos no tienen código.

No usa ningún modelo: agrupa lo que dicen los documentos (por código SNOMED CT, ATC o LOINC si lo hay y no es demasiado
general; si no, por nombre), deja fuera los hallazgos normales y se queda con la mención más reciente. El servicio
semanal lo regenera para que las ventanas de tiempo se actualicen.

### Copia SQLite y Grafana

`salud-fhir exportar-sqlite` crea `~/.local/state/salud-fhir/salud.sqlite` (modo 600) con una fila por dato clínico:
tablas `patients`, `documents`, `observations` (con LOINC, valor, unidad, rango e interpretación), `conditions`,
`medications` (con ATC), `allergies` e `immunizations`. Sale de los ficheros por documento; los resúmenes no se cuentan
para no duplicar. Con `[grafana] publicar = "alias:./"` en la configuración, la copia se envía por `rsync` (por ejemplo, a
la [Grafana de salud de monitoring](https://github.com/mahdsip/monitoring#grafana-de-salud-grafana-salud)). Con una clave
`rrsync -wo` (solo escritura) el destino tiene que ser la carpeta (`alias:./`), no el nombre del fichero. El servicio
semanal la regenera y la publica al terminar (`ExecStopPost`), también si algún documento ha fallado.

**Verificar desde Grafana.** Las tablas del dashboard de paciente tienen una columna «verificar» que abre el servicio
`salud-verificar` de monitoring. Al confirmar, el servicio marca el documento como revisado en su copia SQLite (el
dashboard lo muestra al momento) y lo apunta en una cola (`verificaciones.jsonl`, una línea JSON por documento con
`doc_id` y `fhir_file`). Con `[grafana] cola = "alias:verificaciones.jsonl"` (clave `rrsync -ro`, solo lectura),
`exportar-sqlite` trae la cola y marca esos documentos como `revisado` en los FHIR antes de crear la copia nueva (lo
mismo que `salud-fhir aprobar`); `--sin-cola` lo salta. La cola solo crece y aplicarla de nuevo no cambia nada. Se
verifica el documento entero. Si la cola no se puede traer, se avisa y la exportación sigue.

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
