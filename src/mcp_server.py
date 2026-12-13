"""Servidor MCP propio del kiosco (PE4): la puerta del agente al sistema del cliente simulado.

Expone 4 herramientas con parámetros tipados. Desde la PE5 no lee la base directo: llama a src/kiosk_service.py,
que habla con el sistema legacy (API con OAuth2) a través del adaptador src/legacy_adapter.py. Las herramientas,
sus parámetros y sus respuestas son las mismas que en la PE4 (tests/fixtures/mcp_contract_pe4.json):

  lectura   get_products            productos con stock, rotación y precio de venta (costos solo dueña)
  lectura   get_restock_suggestion  pedido sugerido para un proveedor según stock objetivo
  escritura update_sale_price       cambia el precio de venta de un producto
  escritura create_purchase_order   registra una orden de compra a un proveedor

Las herramientas de lectura van marcadas con readOnlyHint=true y las de escritura con
destructiveHint=true (anotaciones estándar de MCP). El agente usa esas marcas para decidir qué
herramienta necesita aprobación humana, sin una lista escrita a mano.

Dos parámetros no los completa el modelo, los inyecta el agente:
  - user_id: quién está hablando con el agente (sale de la sesión, no del texto del usuario).
  - approved_by: quién aprobó la escritura; el agente lo completa recién después de la pausa de
    aprobación. El servidor rechaza cualquier escritura sin una aprobación válida de la dueña.

Uso (transporte stdio, el que usa el agente):
    python src/mcp_server.py
Para probarlo sin el agente: python src/mcp_client_demo.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

import functools

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).parent))
import kiosk_db  # noqa: E402
import kiosk_service  # noqa: E402

SupplierSlug = Literal["golosinas_norte", "bebidas_sur", "panificadora_la_espiga"]
ProductId = Annotated[str, Field(pattern=r"^P\d{3}$", description="Código del producto, ej. P015.")]
UserId = Annotated[str, Field(min_length=1, description="Lo completa el agente: usuario de la sesión.")]

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)

server = MCPServer(
    name="kiosk-system",
    log_level="WARNING",   # el log del servidor va a stderr; los rechazos de negocio no son fallas
    instructions=(
        "Sistema de stock, precios y compras del kiosco y buffet escolar. Las herramientas de lectura no "
        "cambian nada. Las de escritura cambian datos reales y solo se ejecutan con la aprobación de la dueña."
    ),
)


def business_errors(fn):
    """Convierte un KioskError (regla de negocio o permiso) en ToolError: el cliente recibe isError=true con
    el motivo legible, y el agente se lo pasa al modelo como resultado de la herramienta."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except kiosk_db.KioskError as e:
            raise ToolError(str(e)) from None
    return wrapper


class OrderItem(BaseModel):
    product_id: ProductId
    bulks: Annotated[int, Field(ge=1, le=50, description="Cantidad de bultos (cajas o packs), no de unidades.")]


@server.tool(annotations=READ)
@business_errors
def get_products(
    user_id: UserId,
    query: Annotated[str, Field(max_length=80, description=(
        "Texto a buscar en el nombre (ej. 'coca', 'alfajor jorgito') o un código exacto (ej. 'P015'). "
        "Vacío = todos."))] = "",
    supplier: Annotated[SupplierSlug | Literal[""], Field(description="Filtrar por proveedor. Vacío = todos.")] = "",
) -> dict:
    """Consulta productos del kiosco: stock actual, stock mínimo y objetivo, venta semanal y precio de venta.

    Usala para preguntas como "¿cuántas Coca quedan?", "¿a cuánto vendemos X?" o "¿qué está por debajo del
    mínimo?". Para la dueña también devuelve costo y margen; para el vendedor esos campos no vienen.
    No modifica nada.
    """
    return kiosk_service.get_products(user_id, query, supplier)


@server.tool(annotations=READ)
@business_errors
def get_restock_suggestion(user_id: UserId, supplier: SupplierSlug) -> dict:
    """Calcula el pedido de reposición sugerido para UN proveedor.

    Para cada producto: bultos a pedir = (stock objetivo - stock contado) redondeado hacia arriba a bultos
    enteros. Avisa si el pedido no llega al mínimo del proveedor. Usala antes de crear una orden de compra
    para tener las cantidades. No modifica nada.
    """
    return kiosk_service.get_restock_suggestion(user_id, supplier)


@server.tool(annotations=WRITE)
@business_errors
def update_sale_price(
    user_id: UserId,
    product_id: ProductId,
    new_price: Annotated[float, Field(gt=0, le=100_000, description="Precio de venta nuevo en pesos.")],
    reason: Annotated[str, Field(min_length=5, max_length=200, description="Motivo del cambio, en una frase.")],
    approved_by: Annotated[str, Field(description="Lo completa el agente después de la aprobación humana.")] = "",
) -> dict:
    """ACCIÓN DE ESCRITURA: cambia el precio de venta de un producto en el sistema del kiosco.

    El agente pausa y pide la aprobación de la dueña antes de ejecutarla. Rechaza precios que no cubren el
    costo o cambios de más del 50 % en una sola operación.
    """
    return kiosk_service.update_sale_price(user_id, approved_by or None, product_id, new_price, reason)


@server.tool(annotations=WRITE)
@business_errors
def create_purchase_order(
    user_id: UserId,
    supplier: SupplierSlug,
    items: Annotated[list[OrderItem], Field(min_length=1, max_length=30,
                                            description="Productos del proveedor y bultos a pedir de cada uno.")],
    note: Annotated[str, Field(max_length=200, description="Comentario para el proveedor (opcional).")] = "",
    approved_by: Annotated[str, Field(description="Lo completa el agente después de la aprobación humana.")] = "",
) -> dict:
    """ACCIÓN DE ESCRITURA: registra una orden de compra a un proveedor con los bultos de cada producto.

    El agente pausa y pide la aprobación de la dueña antes de ejecutarla. Todos los productos tienen que ser
    de ese proveedor. Devuelve el número de orden y avisa si no llega al pedido mínimo.
    """
    return kiosk_service.create_purchase_order(user_id, approved_by or None, supplier,
                                               [i.model_dump() for i in items], note)


if __name__ == "__main__":
    server.run("stdio")
