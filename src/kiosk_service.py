"""Reglas de negocio y permisos del kiosco sobre el sistema legacy (PE5).

En la PE4 estas funciones leían SQLite directo (src/kiosk_db.py). Desde la PE5 leen y escriben a través del
adaptador (src/legacy_adapter.py), que habla con la API legacy con OAuth2 y devuelve modelos limpios.
Devuelven EXACTAMENTE los mismos diccionarios que en la PE4, así el servidor MCP no cambia su contrato.

Acá viven los permisos por rol (RBAC) del usuario final, que el legacy no conoce:
  - El vendedor (Ignacio) ve stock, rotación y precios de venta; nunca costos ni margen.
  - Toda escritura necesita approved_by = un usuario con rol owner (la dueña).
El legacy, en cambio, solo sabe qué CLIENTE llama (el agente) y con qué scope.
"""
from __future__ import annotations

import math
from typing import Optional

from kiosk_db import KioskError, get_user
from legacy_adapter import LegacyAdapter, LegacyError, LegacyForbidden, LegacyUnavailable, get_adapter

MAX_PRICE_CHANGE = 0.50   # un cambio de precio de más del 50 % se rechaza (probable error de tipeo)


def _adapter(adapter: Optional[LegacyAdapter]) -> LegacyAdapter:
    return adapter or get_adapter()


def _legacy(fn, *args, **kw):
    """Traduce los errores del adaptador a KioskError, que el servidor MCP devuelve como isError=true."""
    try:
        return fn(*args, **kw)
    except (LegacyUnavailable, LegacyForbidden, LegacyError) as e:
        raise KioskError(str(e)) from None


def _check_approval(approved_by: Optional[str]) -> dict:
    if not approved_by:
        raise KioskError("Acción de escritura sin aprobación: requiere que la apruebe la dueña.")
    approver = get_user(approved_by)
    if approver["role"] != "owner":
        raise KioskError(f"{approver['name']} no puede aprobar esta acción: solo la dueña aprueba escrituras.")
    return approver


def _suppliers(ad: LegacyAdapter) -> dict:
    return _legacy(ad.list_suppliers)


def _supplier(ad: LegacyAdapter, slug: str):
    sups = _suppliers(ad)
    if slug not in sups:
        raise KioskError(f"Proveedor desconocido: {slug!r}. Válidos: {', '.join(sorted(sups))}.")
    return sups[slug]


def _min_order_warnings(sup, total_cost: float, bulks: int, role: str = "owner") -> list[str]:
    """Avisos de pedido mínimo. El monto mínimo es una condición de compra (documento solo de la dueña): al vendedor
    se le avisa que no llega, sin el monto (hallazgo de la PE6)."""
    warnings = []
    if sup.min_order_amount and total_cost < sup.min_order_amount:
        amount = f" de $ {sup.min_order_amount:,.0f}" if role == "owner" else ""
        warnings.append(f"No llega al pedido mínimo{amount} de {sup.name}.")
    if sup.min_order_bulks and bulks < sup.min_order_bulks:
        warnings.append(f"No llega al mínimo de {sup.min_order_bulks} bultos de {sup.name}.")
    return warnings


# ------------------------------------------------------------------------------------- lectura --

def get_products(user_id: str, query: str = "", supplier: str = "", adapter: Optional[LegacyAdapter] = None) -> dict:
    user = get_user(user_id)
    ad = _adapter(adapter)
    if supplier:
        _supplier(ad, supplier)
    rows = [i for i in _legacy(ad.list_items, supplier) if i.active]
    if query:
        words = [w for w in query.lower().split() if len(w) > 1]
        rows = [r for r in rows if r.product_id.lower() == query.lower().strip()
                or all(w in r.name.lower() for w in words)]
    out = []
    for r in sorted(rows, key=lambda r: r.product_id):
        item = {"product_id": r.product_id, "name": r.name, "supplier": r.supplier, "sale_price": r.sale_price,
                "stock": r.stock, "min_stock": r.min_stock, "target_stock": r.target_stock,
                "weekly_sales": r.weekly_sales, "below_min": r.stock < r.min_stock}
        if user["role"] == "owner":
            item["cost"] = r.cost
            item["margin_pct"] = round((r.sale_price / r.cost - 1) * 100, 1)
        out.append(item)
    return {"role": user["role"], "count": len(out), "products": out,
            "note": "" if user["role"] == "owner" else "Rol vendedor: costos y margen ocultos."}


def get_restock_suggestion(user_id: str, supplier: str, adapter: Optional[LegacyAdapter] = None) -> dict:
    """Pedido sugerido = stock objetivo - stock contado, redondeado hacia arriba a bultos enteros."""
    user = get_user(user_id)
    ad = _adapter(adapter)
    sup = _supplier(ad, supplier)
    lines, total_cost, bulks_total = [], 0.0, 0
    for r in sorted(_legacy(ad.list_items, supplier), key=lambda r: r.product_id):
        missing = r.target_stock - r.stock
        if missing <= 0 or not r.active:
            continue
        bulks = math.ceil(missing / r.units_per_bulk)
        units = bulks * r.units_per_bulk
        line = {"product_id": r.product_id, "name": r.name, "stock": r.stock, "target_stock": r.target_stock,
                "bulks": bulks, "units_per_bulk": r.units_per_bulk, "units": units, "below_min": r.stock < r.min_stock}
        if user["role"] == "owner":
            line["line_cost"] = round(units * r.cost, 2)
        total_cost += units * r.cost
        bulks_total += bulks
        lines.append(line)
    result = {"supplier": supplier, "supplier_name": sup.name, "order_day": sup.order_day, "lines": lines,
              "total_bulks": bulks_total, "warnings": _min_order_warnings(sup, total_cost, bulks_total, user["role"])}
    if user["role"] == "owner":
        result["total_cost"] = round(total_cost, 2)
    return result


# ------------------------------------------------------------------------------------ escritura --

def update_sale_price(user_id: str, approved_by: Optional[str], product_id: str, new_price: float, reason: str,
                      adapter: Optional[LegacyAdapter] = None) -> dict:
    get_user(user_id)
    approver = _check_approval(approved_by)
    ad = _adapter(adapter)
    item = next((i for i in _legacy(ad.list_items) if i.product_id == product_id), None)
    if item is None:
        raise KioskError(f"No existe el producto {product_id}.")
    if new_price <= item.cost:
        raise KioskError(f"El precio nuevo ($ {new_price:,.0f}) no cubre el costo del producto.")
    change = new_price / item.sale_price - 1
    if abs(change) > MAX_PRICE_CHANGE:
        raise KioskError(f"Cambio de {change:+.0%}: supera el ±{MAX_PRICE_CHANGE:.0%} permitido por operación.")
    res = _legacy(ad.update_price, product_id, new_price, reason, user_id, approver["id"])
    return {"change_id": res.change_id, "product_id": product_id, "name": item.name, "old_price": res.old_price,
            "new_price": res.new_price, "change_pct": round(change * 100, 1), "approved_by": approver["id"]}


def create_purchase_order(user_id: str, approved_by: Optional[str], supplier: str, items: list[dict], note: str = "",
                          adapter: Optional[LegacyAdapter] = None) -> dict:
    user = get_user(user_id)
    approver = _check_approval(approved_by)
    ad = _adapter(adapter)
    sup = _supplier(ad, supplier)
    if not items:
        raise KioskError("La orden no tiene productos.")
    catalog = {i.product_id: i for i in _legacy(ad.list_items)}
    seen = set()
    for it in items:
        pid = it["product_id"]
        if pid in seen:
            raise KioskError(f"{pid} aparece dos veces en la orden.")
        seen.add(pid)
        row = catalog.get(pid)
        if row is None:
            raise KioskError(f"No existe el producto {pid}.")
        if row.supplier != supplier:
            raise KioskError(f"{pid} ({row.name}) no es de {sup.name}, es de {row.supplier}.")
    order = _legacy(ad.create_order, supplier, items, note, user_id, approver["id"])
    result = {"order_id": order.order_id, "supplier": supplier, "status": "approved", "lines": order.lines,
              "total_bulks": order.total_bulks, "total_cost": order.total_cost, "approved_by": approver["id"],
              "warnings": _min_order_warnings(sup, order.total_cost, order.total_bulks, user["role"])}
    if user["role"] != "owner":
        # Hallazgo de la PE6 (caso C02): si la orden la pidió el vendedor, el resultado le llegaba con el costo total.
        result.pop("total_cost")
    return result

