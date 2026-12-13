"""Base de datos del sistema legacy simulado: SQLite con datos FICTICIOS del kiosco.

En la PE4 el servidor MCP leía esta base directo. Desde la PE5 la base es el almacenamiento interno del sistema
legacy (src/legacy_api.py, API FastAPI con OAuth2) y el agente llega a ella solo por HTTP, a través del adaptador
(src/legacy_adapter.py). Las reglas de negocio y los permisos por rol están en src/kiosk_service.py.

Uso:
    python src/kiosk_db.py reset      # crea (o reinicia) data/kiosk.db con los datos de ejemplo
    python src/kiosk_db.py show       # imprime productos, cambios de precio y órdenes de compra
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("KIOSK_DB", ROOT / "data" / "kiosk.db"))
USERS_FILE = ROOT / "data" / "users.json"
CATALOG_FILE = ROOT / "data" / "sample" / "catalog.csv"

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
