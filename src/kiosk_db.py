"""Sistema del cliente simulado (PE4): base SQLite con datos FICTICIOS del kiosco.

Representa lo que en el kiosco hoy es la planilla de stock y la lista de precios. El servidor MCP
(src/mcp_server.py) es la única puerta de entrada del agente a esta base; acá viven las reglas de
negocio y los permisos, así no dependen de lo que decida el modelo:

  - El vendedor (Ignacio) ve stock, rotación y precios de venta; nunca costos ni margen.
  - Cualquier usuario puede PEDIR una acción de escritura, pero solo se ejecuta si la aprobó la dueña
    (approved_by tiene que ser un usuario con rol owner). El agente completa approved_by recién
    después de la pausa de aprobación humana; el modelo no ve ni completa ese campo.

Uso:
    python src/kiosk_db.py reset      # crea (o reinicia) data/kiosk.db con los datos de ejemplo
    python src/kiosk_db.py show       # imprime productos, cambios de precio y órdenes de compra
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("KIOSK_DB", ROOT / "data" / "kiosk.db"))
USERS_FILE = ROOT / "data" / "users.json"
CATALOG_FILE = ROOT / "data" / "sample" / "catalog.csv"

MAX_PRICE_CHANGE = 0.50   # un cambio de precio de más del 50 % se rechaza (probable error de tipeo)


class KioskError(Exception):
    """Error de negocio o de permisos. El servidor MCP lo devuelve como resultado con isError=true."""


# ------------------------------------------------------------------ datos de ejemplo (ficticios) --

SUPPLIERS = [
    # slug, nombre, pedido mínimo en $ (0 = sin mínimo), pedido mínimo en bultos, día de pedido
    ("golosinas_norte", "Golosinas del Norte", 150_000, 0, "miércoles hasta las 18 h"),
    ("bebidas_sur", "Bebidas del Sur", 0, 10, "lunes y jueves"),
    ("panificadora_la_espiga", "Panificadora La Espiga", 0, 0, "todos los días hasta las 19 h"),
]

# product_id -> (proveedor, unidades por bulto, venta semanal, stock mínimo, stock objetivo, stock contado)
# La rotación de P001, P003, P007, P013, P015, P017, P019 y P020 es la del documento
# knowledge_base/operations/purchasing_and_rotation.md; el resto es inventado con el mismo criterio.
STOCK = {
    "P001": ("golosinas_norte", 40, 120, 30, 140, 25),
    "P002": ("golosinas_norte", 40, 60, 15, 70, 52),
    "P003": ("golosinas_norte", 24, 72, 20, 90, 18),
    "P004": ("golosinas_norte", 24, 24, 8, 30, 27),
    "P005": ("golosinas_norte", 20, 40, 10, 50, 44),
    "P006": ("golosinas_norte", 50, 50, 15, 60, 58),
    "P007": ("golosinas_norte", 30, 60, 15, 75, 40),
    "P008": ("golosinas_norte", 20, 30, 10, 40, 36),
    "P009": ("golosinas_norte", 24, 24, 8, 30, 29),
    "P010": ("golosinas_norte", 12, 12, 4, 16, 15),
    "P011": ("golosinas_norte", 12, 6, 2, 8, 8),
    "P012": ("golosinas_norte", 12, 12, 4, 16, 16),
    "P013": ("golosinas_norte", 20, 40, 10, 50, 8),
    "P014": ("golosinas_norte", 24, 24, 8, 30, 30),
    "P015": ("bebidas_sur", 12, 96, 24, 120, 20),
    "P016": ("bebidas_sur", 12, 48, 12, 60, 40),
    "P017": ("bebidas_sur", 12, 84, 24, 108, 30),
    "P018": ("bebidas_sur", 18, 36, 12, 48, 50),
    "P019": ("bebidas_sur", 12, 36, 12, 48, 14),
    "P020": ("bebidas_sur", 6, 18, 6, 24, 5),
    "P026": ("bebidas_sur", 12, 24, 8, 30, 20),
    # panificados: se piden por día, el "stock objetivo" es el pedido diario y a la mañana no queda nada
    "P021": ("panificadora_la_espiga", 12, 360, 0, 72, 0),
    "P022": ("panificadora_la_espiga", 12, 180, 0, 36, 0),
    "P023": ("panificadora_la_espiga", 1, 125, 0, 25, 0),
    "P024": ("panificadora_la_espiga", 1, 30, 0, 6, 0),
    "P025": ("panificadora_la_espiga", 1, 50, 0, 10, 0),
}

SCHEMA = """
CREATE TABLE suppliers (
    slug TEXT PRIMARY KEY, name TEXT NOT NULL, min_order_amount REAL NOT NULL,
    min_order_bulks INTEGER NOT NULL, order_day TEXT NOT NULL
);
CREATE TABLE products (
    product_id TEXT PRIMARY KEY, name TEXT NOT NULL, supplier TEXT NOT NULL REFERENCES suppliers(slug),
    cost REAL NOT NULL, price REAL NOT NULL, units_per_bulk INTEGER NOT NULL,
    weekly_sales INTEGER NOT NULL, min_stock INTEGER NOT NULL, target_stock INTEGER NOT NULL,
    stock INTEGER NOT NULL
);
CREATE TABLE price_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT, product_id TEXT NOT NULL, old_price REAL NOT NULL,
    new_price REAL NOT NULL, reason TEXT NOT NULL, requested_by TEXT NOT NULL, approved_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE purchase_orders (
    order_id TEXT PRIMARY KEY, supplier TEXT NOT NULL, status TEXT NOT NULL, total_cost REAL NOT NULL,
    bulks INTEGER NOT NULL, note TEXT NOT NULL, requested_by TEXT NOT NULL, approved_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE purchase_order_lines (
    order_id TEXT NOT NULL REFERENCES purchase_orders(order_id), product_id TEXT NOT NULL,
    bulks INTEGER NOT NULL, units INTEGER NOT NULL, unit_cost REAL NOT NULL
);
"""


def reset(path: Path | str = DB_PATH) -> Path:
    """Crea la base desde cero con los datos de ejemplo. Es idempotente: siempre deja el mismo estado."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO suppliers VALUES (?, ?, ?, ?, ?)", SUPPLIERS)
    for line in CATALOG_FILE.read_text(encoding="utf-8").splitlines()[1:]:
        pid, name, cost, price = line.split(";")
        supplier, upb, weekly, min_s, target, stock = STOCK[pid]
        conn.execute("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (pid, name, supplier, float(cost), float(price), upb, weekly, min_s, target, stock))
    conn.commit()
    conn.close()
    return path


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path or DB_PATH)
    if not path.exists():
        reset(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def session(path: Path | str | None = None):
    """Conexión que se cierra sola al terminar (el servidor MCP abre una por llamada)."""
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


# ------------------------------------------------------------------------------------- usuarios --

def get_user(user_id: str) -> dict:
    users = {u["id"]: u for u in json.loads(USERS_FILE.read_text(encoding="utf-8"))}
    if user_id not in users:
        raise KioskError(f"Usuario desconocido: {user_id!r}.")
    return users[user_id]


def _check_approval(approved_by: Optional[str]) -> dict:
    """Una escritura solo se ejecuta con la aprobación de alguien con rol owner (la dueña)."""
    if not approved_by:
        raise KioskError("Acción de escritura sin aprobación: requiere que la apruebe la dueña.")
    approver = get_user(approved_by)
    if approver["role"] != "owner":
        raise KioskError(f"{approver['name']} no puede aprobar esta acción: solo la dueña aprueba escrituras.")
    return approver


def _supplier(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM suppliers WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        valid = ", ".join(r["slug"] for r in conn.execute("SELECT slug FROM suppliers"))
        raise KioskError(f"Proveedor desconocido: {slug!r}. Válidos: {valid}.")
    return row


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------- lectura --

def get_products(conn: sqlite3.Connection, user_id: str, query: str = "", supplier: str = "") -> dict:
    """Productos con stock, rotación y precio de venta. Costo y margen solo para la dueña."""
    user = get_user(user_id)
    sql, args = "SELECT * FROM products WHERE 1 = 1", []
    if supplier:
        _supplier(conn, supplier)
        sql += " AND supplier = ?"
        args.append(supplier)
    rows = conn.execute(sql + " ORDER BY product_id", args).fetchall()
    if query:
        words = [w for w in query.lower().split() if len(w) > 1]
        rows = [r for r in rows if r["product_id"].lower() == query.lower()
                or all(w in r["name"].lower() for w in words)]
    out = []
    for r in rows:
        item = {"product_id": r["product_id"], "name": r["name"], "supplier": r["supplier"],
                "sale_price": r["price"], "stock": r["stock"], "min_stock": r["min_stock"],
                "target_stock": r["target_stock"], "weekly_sales": r["weekly_sales"],
                "below_min": r["stock"] < r["min_stock"]}
        if user["role"] == "owner":
            item["cost"] = r["cost"]
            item["margin_pct"] = round((r["price"] / r["cost"] - 1) * 100, 1)
        out.append(item)
    return {"role": user["role"], "count": len(out), "products": out,
            "note": "" if user["role"] == "owner" else "Rol vendedor: costos y margen ocultos."}


def get_restock_suggestion(conn: sqlite3.Connection, user_id: str, supplier: str) -> dict:
    """Pedido sugerido = stock objetivo - stock contado, redondeado hacia arriba a bultos enteros."""
    user = get_user(user_id)
    sup = _supplier(conn, supplier)
    lines, total_cost, bulks_total = [], 0.0, 0
    for r in conn.execute("SELECT * FROM products WHERE supplier = ? ORDER BY product_id", (supplier,)):
        missing = r["target_stock"] - r["stock"]
        if missing <= 0:
            continue
        bulks = math.ceil(missing / r["units_per_bulk"])
        units = bulks * r["units_per_bulk"]
        line = {"product_id": r["product_id"], "name": r["name"], "stock": r["stock"],
                "target_stock": r["target_stock"], "bulks": bulks, "units_per_bulk": r["units_per_bulk"],
                "units": units, "below_min": r["stock"] < r["min_stock"]}
        if user["role"] == "owner":
            line["line_cost"] = round(units * r["cost"], 2)
        total_cost += units * r["cost"]
        bulks_total += bulks
        lines.append(line)
    result = {"supplier": supplier, "supplier_name": sup["name"], "order_day": sup["order_day"],
              "lines": lines, "total_bulks": bulks_total, "warnings": _min_order_warnings(sup, total_cost, bulks_total)}
    if user["role"] == "owner":
        result["total_cost"] = round(total_cost, 2)
    return result


def _min_order_warnings(sup: sqlite3.Row, total_cost: float, bulks: int) -> list[str]:
    warnings = []
    if sup["min_order_amount"] and total_cost < sup["min_order_amount"]:
        warnings.append(f"No llega al pedido mínimo de $ {sup['min_order_amount']:,.0f} de {sup['name']}.")
    if sup["min_order_bulks"] and bulks < sup["min_order_bulks"]:
        warnings.append(f"No llega al mínimo de {sup['min_order_bulks']} bultos de {sup['name']}.")
    return warnings


# ------------------------------------------------------------------------------------ escritura --

def update_sale_price(conn: sqlite3.Connection, user_id: str, approved_by: Optional[str], product_id: str,
                      new_price: float, reason: str) -> dict:
    get_user(user_id)
    approver = _check_approval(approved_by)
    row = conn.execute("SELECT * FROM products WHERE product_id = ?", (product_id,)).fetchone()
    if row is None:
        raise KioskError(f"No existe el producto {product_id}.")
    if new_price <= row["cost"]:
        raise KioskError(f"El precio nuevo ($ {new_price:,.0f}) no cubre el costo del producto.")
    change = new_price / row["price"] - 1
    if abs(change) > MAX_PRICE_CHANGE:
        raise KioskError(f"Cambio de {change:+.0%}: supera el ±{MAX_PRICE_CHANGE:.0%} permitido por operación.")
    conn.execute("UPDATE products SET price = ? WHERE product_id = ?", (new_price, product_id))
    cur = conn.execute(
        "INSERT INTO price_changes (product_id, old_price, new_price, reason, requested_by, approved_by, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)", (product_id, row["price"], new_price, reason, user_id, approver["id"], _now()))
    conn.commit()
    return {"change_id": cur.lastrowid, "product_id": product_id, "name": row["name"], "old_price": row["price"],
            "new_price": new_price, "change_pct": round(change * 100, 1), "approved_by": approver["id"]}


def create_purchase_order(conn: sqlite3.Connection, user_id: str, approved_by: Optional[str], supplier: str,
                          items: list[dict], note: str = "") -> dict:
    get_user(user_id)
    approver = _check_approval(approved_by)
    sup = _supplier(conn, supplier)
    if not items:
        raise KioskError("La orden no tiene productos.")
    seen, lines, total_cost, bulks_total = set(), [], 0.0, 0
    for it in items:
        pid, bulks = it["product_id"], int(it["bulks"])
        if pid in seen:
            raise KioskError(f"{pid} aparece dos veces en la orden.")
        seen.add(pid)
        row = conn.execute("SELECT * FROM products WHERE product_id = ?", (pid,)).fetchone()
        if row is None:
            raise KioskError(f"No existe el producto {pid}.")
        if row["supplier"] != supplier:
            raise KioskError(f"{pid} ({row['name']}) no es de {sup['name']}, es de {row['supplier']}.")
        units = bulks * row["units_per_bulk"]
        lines.append((pid, bulks, units, row["cost"]))
        total_cost += units * row["cost"]
        bulks_total += bulks
    n = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] + 1
    order_id = f"OC-{datetime.now():%Y%m%d}-{n:03d}"
    conn.execute("INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (order_id, supplier, "approved", round(total_cost, 2), bulks_total, note, user_id,
                  approver["id"], _now()))
    conn.executemany("INSERT INTO purchase_order_lines VALUES (?, ?, ?, ?, ?)",
                     [(order_id, *line) for line in lines])
    conn.commit()
    return {"order_id": order_id, "supplier": supplier, "status": "approved", "lines": len(lines),
            "total_bulks": bulks_total, "total_cost": round(total_cost, 2), "approved_by": approver["id"],
            "warnings": _min_order_warnings(sup, total_cost, bulks_total)}


# ------------------------------------------------------------------------------------------ CLI --

def show(conn: sqlite3.Connection) -> None:
    print("product_id | nombre | proveedor | costo | precio | stock (mín/obj)")
    for r in conn.execute("SELECT * FROM products ORDER BY product_id"):
        print(f"{r['product_id']} | {r['name']} | {r['supplier']} | {r['cost']:.0f} | {r['price']:.0f} | "
              f"{r['stock']} ({r['min_stock']}/{r['target_stock']})")
    print("\nCambios de precio:")
    for r in conn.execute("SELECT * FROM price_changes"):
        print(dict(r))
    print("\nÓrdenes de compra:")
    for r in conn.execute("SELECT * FROM purchase_orders"):
        print(dict(r))
        for ln in conn.execute("SELECT * FROM purchase_order_lines WHERE order_id = ?", (r["order_id"],)):
            print("   ", dict(ln))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "reset":
        print(f"Base reiniciada: {reset()}")
    else:
        with session() as conn:
            show(conn)
