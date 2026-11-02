# fde-kiosco-escolar

Motor LLM base del proyecto **Kiosco y buffet escolar** (Coderhouse, Forward Deployed Engineer, preentrega 2).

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
results/          # CSV de cada corrida de evaluate.py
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
