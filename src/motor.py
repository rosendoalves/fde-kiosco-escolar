"""Motor LLM base del kiosco y buffet escolar (PE2).

Recibe un EngineInput validado (lista de un proveedor en texto, CSV, Excel, PDF o
imagen + catálogo del kiosco), arma el prompt desde las plantillas de
src/prompts/, llama a la API de Anthropic, valida la respuesta contra
EngineOutput y mide tokens, costo (USD) y latencia (ms). Con la salida válida,
el código (no el modelo) calcula las propuestas de precio para que apruebe la
dueña y la vista del vendedor sin costos. Si la salida no valida, registra qué
campo falló, reintenta una vez y, si vuelve a fallar, devuelve un error
estructurado.

El nombre del archivo (src/motor.py) lo fija la consigna del PE2.

Uso:
    python src/motor.py --list data/sample/lists/golosinas_norte_2026-11.xlsx \
        --format xlsx --supplier "Golosinas del Norte" --query "Llegó la lista nueva"
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from string import Template
from typing import Literal, Optional

import anthropic
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

sys.path.insert(0, str(Path(__file__).parent))
from contract import EngineInput, EngineOutput, ListLine, PriceProposal, SellerPrice  # noqa: E402
from list_reader import list_content_blocks, load_catalog  # noqa: E402
from pricing import build_proposals, seller_view  # noqa: E402

load_dotenv()
log = logging.getLogger("motor")

ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = Path(__file__).parent / "prompts"
DEFAULT_CATALOG = ROOT / "data" / "sample" / "catalog.csv"
MODEL = os.getenv("MODEL", "claude-opus-5-5")
EFFORT = os.getenv("EFFORT", "low")
MAX_TOKENS = 16000
MAX_ATTEMPTS = 2  # el intento original + 1 reintento

# Precios publicados por Anthropic, USD por millón de tokens (entrada, salida).
PRICES_USD_PER_MTOK = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
# Modelos que aceptan el fallback del lado del servidor ante un rechazo.
MODELS_WITH_FALLBACK = {"claude-opus-5-5", "claude-sonnet-5-5"}


class EngineError(BaseModel):
    kind: Literal["input_validation", "output_validation", "api", "refusal"]
    message: str
    fields: list[str] = []


class Metrics(BaseModel):
    model: str
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    request_ids: list[str] = []


class EngineResult(BaseModel):
    ok: bool
    output: Optional[EngineOutput] = None
    proposals: list[PriceProposal] = []   # vista de la dueña: costos y precios propuestos
    review: list[ListLine] = []           # líneas sin emparejar o con baja confianza
    seller_view: list[SellerPrice] = []   # vista del vendedor: solo precios de venta
    error: Optional[EngineError] = None
    metrics: Metrics


# ---------------------------------------------------------------- prompts --

def build_messages(e: EngineInput) -> tuple[str, list[dict]]:
    schema = json.dumps(EngineOutput.model_json_schema(), ensure_ascii=False)
    system = Template((PROMPTS_DIR / "system.txt").read_text(encoding="utf-8")).substitute(schema=schema)
    catalog = "\n".join(f"{c.product_id} | {c.name} | {c.current_cost:.0f}" for c in e.catalog)
    user_text = Template((PROMPTS_DIR / "user.txt").read_text(encoding="utf-8")).substitute(
        query=e.query, supplier=e.supplier, list_format=e.list_format.value, catalog=catalog
    )
    # La lista va primero (documento o imagen antes del texto) y después las instrucciones.
    content = list_content_blocks(e) + [{"type": "text", "text": user_text}]
    return system, [{"role": "user", "content": content}]


# ------------------------------------------------------------- validation --

def _text(response) -> str:
    return "".join(b.text for b in response.content if b.type == "text").strip()


def validate_output(text: str, e: EngineInput) -> EngineOutput:
    """Extrae el JSON, lo valida contra EngineOutput y chequea que los product_id existan."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("la respuesta no contiene un objeto JSON")
    output = EngineOutput.model_validate_json(text[start : end + 1])
    known = {c.product_id for c in e.catalog}
    unknown = [ln.product_id for ln in output.lines if ln.product_id and ln.product_id not in known]
    if unknown:
        raise ValueError(f"product_id inexistentes en el catálogo: {unknown}")
    return output


def _failed_fields(error: Exception) -> list[str]:
    if isinstance(error, ValidationError):
        return [".".join(str(p) for p in err["loc"]) or "(model)" for err in error.errors()]
    if "product_id" in str(error):
        return ["lines.product_id"]
    return ["(json)"]


# ----------------------------------------------------------------- engine --

def _call_model(client: anthropic.Anthropic, system: str, messages: list):
    params = dict(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=messages,
        output_config={"effort": EFFORT},
    )
    if MODEL in MODELS_WITH_FALLBACK:
        return client.beta.messages.create(
            **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
        )
    return client.messages.create(**params)


def _add_usage(m: Metrics, response) -> None:
    u = response.usage
    m.input_tokens += u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
    m.output_tokens += u.output_tokens
    price_in, price_out = PRICES_USD_PER_MTOK.get(MODEL, (0.0, 0.0))
    m.cost_usd = round(m.input_tokens * price_in / 1_000_000 + m.output_tokens * price_out / 1_000_000, 6)
    if getattr(response, "_request_id", None):
        m.request_ids.append(response._request_id)


def run(data: dict, client: Optional[anthropic.Anthropic] = None) -> EngineResult:
    metrics = Metrics(model=MODEL)
    start = time.perf_counter()

    def finish(**kw) -> EngineResult:
        metrics.latency_ms = round((time.perf_counter() - start) * 1000)
        return EngineResult(metrics=metrics, **kw)

    try:
        engine_input = EngineInput.model_validate(data)
    except ValidationError as e:
        fields = _failed_fields(e)
        log.error("Entrada inválida, no se llama a la API. Campos: %s", fields)
        return finish(ok=False, error=EngineError(kind="input_validation", message=str(e.errors()[0]["msg"]), fields=fields))

    system, messages = build_messages(engine_input)
    if client is None:
        if not os.getenv("ANTHROPIC_API_KEY"):
            log.error("Falta ANTHROPIC_API_KEY (copiá .env.example a .env y completala)")
            return finish(ok=False, error=EngineError(kind="api", message="Falta la variable ANTHROPIC_API_KEY"))
        client = anthropic.Anthropic(max_retries=2, timeout=90.0)
    last_error: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        metrics.attempts = attempt
        try:
            response = _call_model(client, system, messages)
        except anthropic.AuthenticationError:
            return finish(ok=False, error=EngineError(kind="api", message="API key inválida (ANTHROPIC_API_KEY)"))
        except anthropic.NotFoundError as e:
            return finish(ok=False, error=EngineError(kind="api", message=f"Modelo o endpoint inexistente: {e.message}"))
        except anthropic.RateLimitError:
            return finish(ok=False, error=EngineError(kind="api", message="Límite de uso de la API (429) tras los reintentos del SDK"))
        except anthropic.APIStatusError as e:
            return finish(ok=False, error=EngineError(kind="api", message=f"Error HTTP {e.status_code}: {e.message}"))
        except anthropic.APIConnectionError:
            return finish(ok=False, error=EngineError(kind="api", message="Sin conexión con la API de Anthropic"))

        _add_usage(metrics, response)

        if response.stop_reason == "refusal":
            return finish(ok=False, error=EngineError(kind="refusal", message="El modelo rechazó la consulta"))

        try:
            output = validate_output(_text(response), engine_input)
        except ValueError as e:  # ValidationError de Pydantic también es ValueError
            last_error = e
            log.warning("Intento %d: salida inválida. Campos que fallaron: %s", attempt, _failed_fields(e))
            # Se agrega la respuesta completa (append-only) y se pide la corrección.
            messages.append({"role": "assistant", "content": response.content})
            messages.append({
                "role": "user",
                "content": f"Tu respuesta no pasó la validación ({e}). Devolvé SOLO el JSON corregido.",
            })
            continue

        proposals, review = build_proposals(output, engine_input.catalog, engine_input.markup, engine_input.min_confidence)
        return finish(ok=True, output=output, proposals=proposals, review=review, seller_view=seller_view(proposals))

    return finish(
        ok=False,
        error=EngineError(
            kind="output_validation",
            message=f"La salida no validó tras {MAX_ATTEMPTS} intentos: {last_error}",
            fields=_failed_fields(last_error) if last_error else [],
        ),
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Motor LLM de actualización de precios del kiosco")
    parser.add_argument("--list", required=True, help="archivo de la lista del proveedor")
    parser.add_argument("--format", required=True, choices=["text", "csv", "xlsx", "pdf", "image"])
    parser.add_argument("--supplier", required=True, help="nombre del proveedor")
    parser.add_argument("--query", default="Llegó una lista nueva del proveedor", help="pedido de la dueña")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="catálogo del kiosco (CSV)")
    parser.add_argument("--role", choices=["owner", "seller"], default="owner",
                        help="owner ve costos y propuestas; seller solo precios de venta")
    args = parser.parse_args()

    data = {
        "query": args.query, "supplier": args.supplier, "list_format": args.format,
        "list_path": Path(args.list), "catalog": load_catalog(Path(args.catalog)),
    }
    result = run(data)
    if args.role == "seller":
        print(json.dumps([p.model_dump() for p in result.seller_view], ensure_ascii=False, indent=2))
    else:
        print(result.model_dump_json(indent=2, exclude_none=True))
    m = result.metrics
    print(
        f"\n[{'OK' if result.ok else 'ERROR'}] model={m.model} attempts={m.attempts} "
        f"tokens={m.input_tokens}+{m.output_tokens} cost=USD {m.cost_usd:.4f} latency={m.latency_ms} ms",
        file=sys.stderr,
    )
    sys.exit(0 if result.ok else 1)


if __name__ == "__main__":
    main()
