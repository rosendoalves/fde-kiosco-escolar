# fde-kiosco-escolar

Motor LLM del proyecto **Kiosco y buffet escolar** (Coderhouse, Forward Deployed Engineer): motor base con validación estructurada (preentrega 2) y RAG con permisos y búsqueda híbrida (preentrega 3, más abajo).

La dueña carga la lista de precios de un proveedor, que puede llegar como texto, CSV, Excel, PDF o imagen. El motor lee cada línea, la empareja con el catálogo del kiosco y devuelve:

- **para la dueña:** los productos cuyo costo cambió, con el costo nuevo y el precio de venta propuesto (markup del 45 %, redondeado a $10), más las líneas que no pudo emparejar, para revisarlas a mano;
- **para el vendedor:** solo los precios de venta nuevos, sin costos ni ganancia.

Ningún precio cambia sin aprobación de la dueña (`requires_owner_approval` es siempre `true`). Los precios los calcula el código, no el modelo.

## Cómo correrlo desde un clon limpio

```bash
git clone https://github.com/rosendoalves/fde-kiosco-escolar.git
cd fde-kiosco-escolar
python -m venv .venv && source .venv/bin/activate   # en Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env      # y completá ANTHROPIC_API_KEY
```

Una lista:

```bash
python src/motor.py --list data/sample/lists/golosinas_norte_2026-11.xlsx --format xlsx \
  --supplier "Golosinas del Norte" --query "Llegó la lista nueva, fijate qué subió"

# lo mismo, pero con la vista del vendedor (solo precios de venta)
python src/motor.py --list data/sample/lists/golosinas_norte_2026-11.xlsx --format xlsx \
  --supplier "Golosinas del Norte" --role seller
```

Los 5 casos de evaluación (Excel, PDF, imagen, un mensaje confuso y una imagen fuera de tema), con la tabla de métricas y la comparación contra el KPI del PE1:

```bash
python src/evaluate.py
```

Pruebas sin API key (un cliente falso simula al modelo):

```bash
python -m unittest discover tests
```

## PE3: RAG con permisos y búsqueda híbrida

El asistente responde consultas de Mabel (dueña, rol `owner`) y de Ignacio (vendedor, rol `seller`) con los
documentos del negocio de `knowledge_base/` (14 documentos **ficticios**), citando la fuente, y devuelve
`requires_human = true` cuando no encuentra evidencia.

```bash
python src/rag.py ingest                     # un solo comando: limpia, fragmenta (2 configuraciones) y guarda en ChromaDB
python src/rag.py show-chunk "golosinas_norte_conditions::section::001"   # metadatos de un fragmento
python src/rag.py search --user ignacio --compare "P019"                  # vectorial vs híbrida
python src/rag.py ask --user mabel "¿Cuánto hay que vender por mes para cubrir el punto de equilibrio?"
python src/rag.py ask --user mabel --supplier bebidas_sur "¿Qué bonificación da por pack?"
python src/rag.py ask --user mabel --supplier golosinas_norte --force-invalid 1 "¿Cuál es el pedido mínimo?"  # reintento forzado

python -m unittest discover tests            # tests de permisos por rol y por proveedor (sin API key)
python src/evaluate_rag.py topk              # medición top-k: 2 fragmentados x (vectorial | híbrida)
python src/evaluate_rag.py demo              # consultas donde la híbrida acierta y la vectorial falla
python src/evaluate_rag.py answers [--model claude-haiku-5-5]   # 10 preguntas (+2 accesos denegados) contra la API
python src/evaluate_rag.py summary results/rag_answers_*.csv    # promedios y KPI recalculados desde los CSV
```

**Piezas** (`src/rag.py`; equivalencias con la consigna en `src/rag_contract.py`):

- `ingest(folder)` → colección de ChromaDB. Cada fragmento lleva `document`, `section`, `roles`,
  `role_owner`/`role_seller`, `supplier`, `version`, `effective_date` y `owner` (responsable de actualizarlo).
- `search(query, user, k, supplier=None)` → fragmentos con `document`, `chunk_id`, `text` y `score`.
  Búsqueda vectorial (embeddings locales all-MiniLM-L6-v2) + BM25, fusionadas con Reciprocal Rank Fusion.
- `answer(entrada)` → recibe la `EngineInput` de la PE2 y devuelve la `EngineOutput` extendida (`RagOutput`)
  con `answer`, `requires_human` y `sources`. Las fuentes se arman en código desde los fragmentos recuperados:
  el modelo no puede citar algo que no recibió.

**Permisos antes de buscar.** El filtro va en el `where` de cada consulta a ChromaDB (la vectorial y el corpus
de BM25): `{"$and": [{"role_<rol>": true}, {"supplier": {"$in": ["all", <proveedor en contexto>]}}]}`.
Costos, condiciones de proveedores, markup, punto de equilibrio y resultados son solo de la dueña.

**Varios proveedores.** Las condiciones y entregas de cada proveedor llevan `supplier: <slug>` y solo se
recuperan con ese proveedor en contexto (el campo `supplier` de la Entrada; `data/suppliers.json` mapea nombre
→ slug). Sin proveedor en contexto solo se ven documentos generales, así una respuesta nunca mezcla las
condiciones de Bebidas del Sur con las de Golosinas del Norte.

**Archivos:** `data/rag_questions.json` (10 preguntas: 6 normales, 2 sin respuesta y 2 restringidas, cada una con
su documento, evidencia y condición de aprobación), `data/hybrid_demo.json`, `data/users.json`,
`data/suppliers.json`, `results/rag_*.csv`.

## Estructura

El código y los nombres de archivos están en inglés; comentarios y documentación, en castellano. `src/motor.py` conserva el nombre que pide la consigna.

```
src/
  motor.py        # motor: prompt -> API de Anthropic -> validación -> propuestas, métricas, reintento y errores
  contract.py     # contrato Pydantic: EngineInput y EngineOutput (la "Entrada" y "Salida" de la consigna)
  prompts/        # plantillas del prompt (system.txt y user.txt), separadas del código
  list_reader.py  # lista del proveedor -> bloques para la API (texto, Excel como texto, PDF, imagen)
  pricing.py      # reglas de precio (markup y redondeo) y vista del vendedor
  evaluate.py     # corre los 5 casos de cases.json y compara con el KPI
data/sample/      # catálogo y listas FICTICIAS
scripts/          # make_sample_data.py regenera los datos de ejemplo
tests/            # pruebas offline del contrato, las propuestas, el reintento y los errores
results/          # CSV de cada corrida de evaluate.py y evaluate_rag.py
src/rag.py, src/rag_contract.py, src/chunking.py, src/evaluate_rag.py, src/prompts/rag_*.txt   # PE3
knowledge_base/   # documentos FICTICIOS del negocio con metadatos de rol, proveedor y vigencia
tests/test_rag.py # permisos por rol y por proveedor, fuentes y requires_human
```

## Contrato de datos

**EngineInput (Entrada)**: `query` (5 a 1000 caracteres), `supplier`, `list_format` (enum `text` | `csv` | `xlsx` | `pdf` | `image`), `list_path` (tiene que existir y la extensión tiene que coincidir con el formato), `catalog` (al menos un producto; `product_id` con patrón `P000`, sin repetidos; costo y precio > 0), `markup` (0 a 2; 0,45 por defecto) y `min_confidence` (0 a 1; 0,8 por defecto).

**EngineOutput (Salida)**: `status` (enum `ok` | `needs_clarification` | `out_of_scope`), `supplier`, `lines` (por línea: `line`, `supplier_description`, `bulk_price` > 0, `units_per_bulk` de 1 a 500, `product_id` con patrón `P000` o `null`, `confidence` 0 a 1), `explanation` (20 a 1500 caracteres) y `requires_owner_approval` (siempre `true`). Además se valida que los números de línea sean únicos y estén en orden, que un producto no quede asignado a dos líneas, que cada `product_id` exista en el catálogo y que un status distinto de `ok` no traiga líneas.

## Comportamiento ante fallas

- **Entrada inválida**: no se llama a la API; `error.kind = "input_validation"` con los campos que fallaron.
- **Salida inválida** (JSON roto, campo fuera de rango o un `product_id` que no existe): se registra en el log qué campos fallaron, se le devuelve el error al modelo y se reintenta **una vez**. Si vuelve a fallar: `error.kind = "output_validation"`.
- **Errores de la API** (key inválida, modelo inexistente, 429, 5xx, sin conexión): el SDK reintenta 2 veces los transitorios y después el motor devuelve `error.kind = "api"`.
- **Rechazo del modelo**: `error.kind = "refusal"`. En Opus y Sonnet 5.5 está activado el fallback del lado del servidor (`fallbacks="default"`).
- Las líneas que el modelo no empareja, o empareja con confianza menor a `min_confidence`, van a `review` para que la dueña las revise; nunca generan una propuesta de precio.

Cada resultado trae `metrics`: modelo, intentos, tokens de entrada y salida (de `usage`), costo en USD con los precios publicados, latencia en ms y los `request_id`.

## Datos

Todo lo que está en `data/sample/` es **ficticio**: catálogo, proveedores y precios. Los nombres de productos son marcas que se venden en un kiosco, con costos inventados. Las listas y catálogos reales del negocio van en `data/real/`, que está en `.gitignore`.
