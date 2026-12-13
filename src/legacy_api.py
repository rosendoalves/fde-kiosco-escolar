"""Sistema legacy simulado del kiosco (PE5): API FastAPI que se comporta como un sistema de gestión viejo.

Representa el programa de gestión de mostrador (stock, precios y compras) que usan muchos kioscos: una base
vieja, con nombres de campo crípticos y datos cargados a mano durante años. Por eso devuelve datos SUCIOS a
propósito, de forma determinística por fila (siempre la misma suciedad para el mismo producto):

  - montos como texto en formato argentino ("1.890,00", "$ 1.310") mezclados con números
  - fechas en dos (y tres) formatos: "05/11/2026", "2026-11-05", "20261105"
  - nulos escritos de varias formas: "", "N/D", "-", null
  - mayúsculas inconsistentes y espacios de más en descripciones, códigos y proveedores
  - cantidades con unidad ("25 u.", "x40", "12,0") y banderas "S"/"N"/"1"/"si"

Los datos viven en la misma base SQLite de la PE4 (src/kiosk_db.py): esta API es su única puerta HTTP.

Seguridad (OAuth2, flujo de credenciales de cliente, RFC 6749 §4.4):
  POST /token  -> JWT HS256 de 15 minutos con aud, iss, sub (client_id), scope y jti.
  Scopes: kiosk:read (leer), kiosk:write (registrar cambios de precio y órdenes) y kiosk:cost.write
  (cambiar costos). El cliente del agente (kiosk-agent) NO puede pedir kiosk:cost.write: los costos solo los
  carga la dueña desde su backoffice (cliente kiosk-backoffice).

Límites: 120 pedidos por minuto por cliente (429 + Retry-After), páginas de hasta 50 filas.
Caídas: si existe data/legacy_outage.flag (o LEGACY_OUTAGE=1) todas las rutas /api devuelven 503.

Uso:
    uvicorn legacy_api:app --app-dir src --port 8001
"""
from __future__ import annotations

import math
import os
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Optional

import jwt
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).parent))
import kiosk_db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ISSUER = "kiosk-legacy-auth"
AUDIENCE = "kiosk-legacy-api"
TOKEN_TTL_S = 15 * 60
READ, WRITE, COST_WRITE = "kiosk:read", "kiosk:write", "kiosk:cost.write"
MAX_PAGE_SIZE = 50
OUTAGE_FLAG = Path(os.getenv("LEGACY_OUTAGE_FLAG", ROOT / "data" / "legacy_outage.flag"))


def _jwt_secret() -> str:
    return os.getenv("LEGACY_JWT_SECRET", "dev-only-jwt-secret-change-me-0123456789")


def _clients() -> dict[str, dict]:
    """Clientes registrados en el servidor de autorización. En producción esto vive en el IdP (Keycloak, Auth0) y
    los secretos en un gestor de secretos; acá se leen de variables de entorno para poder rotarlos sin tocar código."""
    return {
        os.getenv("LEGACY_CLIENT_ID", "kiosk-agent"): {
            "secret": os.getenv("LEGACY_CLIENT_SECRET", "dev-only-agent-secret"),
            "allowed_scopes": {READ, WRITE},          # a propósito, sin kiosk:cost.write
        },
        "kiosk-backoffice": {
            "secret": os.getenv("LEGACY_BACKOFFICE_SECRET", "dev-only-backoffice-secret"),
            "allowed_scopes": {READ, WRITE, COST_WRITE},
        },
    }


app = FastAPI(title="Kiosk legacy system (simulado)", version="5.0")
basic = HTTPBasic(auto_error=False)


# ----------------------------------------------------------------------------- límites y caídas --

class RateLimiter:
    def __init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, client_id: str) -> Optional[int]:
        """Devuelve los segundos a esperar si el cliente pasó el límite; None si puede seguir."""
        limit = int(os.getenv("LEGACY_RATE_LIMIT", "120"))
        now = time.monotonic()
        with self.lock:
            q = self.hits[client_id]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= limit:
                return max(1, math.ceil(60 - (now - q[0])))
            q.append(now)
        return None


limiter = RateLimiter()


@app.middleware("http")
async def outage_and_latency(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        if os.getenv("LEGACY_OUTAGE") == "1" or OUTAGE_FLAG.exists():
            return JSONResponse({"ERR": "SERVICIO NO DISPONIBLE", "COD": 503}, status_code=503)
        delay = int(os.getenv("LEGACY_LATENCY_MS", "0"))
        if delay:
            time.sleep(delay / 1000)
    return await call_next(request)


# ------------------------------------------------------------------------------------ /token --

def _oauth_error(status: int, error: str, description: str) -> JSONResponse:
    headers = {"WWW-Authenticate": 'Basic realm="kiosk"'} if status == 401 else {}
    return JSONResponse({"error": error, "error_description": description}, status_code=status, headers=headers)


@app.post("/token")
def token(
    grant_type: Annotated[str, Form()],
    scope: Annotated[str, Form()] = READ,
    client_id: Annotated[Optional[str], Form()] = None,
    client_secret: Annotated[Optional[str], Form()] = None,
    creds: Optional[HTTPBasicCredentials] = Depends(basic),
):
    """Credenciales de cliente: el agente se identifica como sí mismo (máquina a máquina), no como un usuario."""
    if grant_type != "client_credentials":
        return _oauth_error(400, "unsupported_grant_type", "Solo se admite client_credentials.")
    if creds:
        client_id, client_secret = creds.username, creds.password
    client = _clients().get(client_id or "")
    if not client or not secrets.compare_digest(client["secret"], client_secret or ""):
        return _oauth_error(401, "invalid_client", "Credenciales de cliente inválidas.")
    requested = set(scope.split())
    if not requested or not requested <= client["allowed_scopes"]:
        denied = " ".join(sorted(requested - client["allowed_scopes"])) or "(vacío)"
        return _oauth_error(400, "invalid_scope", f"El cliente {client_id} no puede pedir: {denied}.")
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": client_id, "client_id": client_id,
              "scope": " ".join(sorted(requested)), "iat": now, "exp": now + TOKEN_TTL_S,
              "jti": secrets.token_hex(8)}
    return {"access_token": jwt.encode(claims, _jwt_secret(), algorithm="HS256"), "token_type": "Bearer",
            "expires_in": TOKEN_TTL_S, "scope": claims["scope"]}


def require_scope(scope: str):
    """Dependencia: valida firma, vencimiento, emisor y audiencia del token, y que traiga el scope pedido."""
    def dep(authorization: Annotated[Optional[str], Header()] = None) -> dict:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "Falta el token Bearer.", headers={"WWW-Authenticate": "Bearer"})
        try:
            claims = jwt.decode(authorization[7:], _jwt_secret(), algorithms=["HS256"], audience=AUDIENCE,
                                issuer=ISSUER, options={"require": ["exp", "aud", "iss", "sub", "scope"]})
        except jwt.ExpiredSignatureError:
            raise HTTPException(401, "Token vencido.", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        except jwt.InvalidTokenError as e:
            raise HTTPException(401, f"Token inválido: {e}", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        if scope not in claims["scope"].split():
            raise HTTPException(403, f"Scope insuficiente: hace falta {scope}.",
                                headers={"WWW-Authenticate": f'Bearer error="insufficient_scope" scope="{scope}"'})
        wait = limiter.check(claims["sub"])
        if wait is not None:
            raise HTTPException(429, "Demasiados pedidos.", headers={"Retry-After": str(wait)})
        return claims
    return dep


# ------------------------------------------------------------------------- suciedad del legacy --

SUPPLIER_NAMES = {   # cómo aparece cada proveedor en el legacy (cargado a mano, sin criterio)
    "golosinas_norte": ["GOLOSINAS DEL NORTE", "Golosinas del Norte S.R.L.", " golosinas norte "],
    "bebidas_sur": ["BEBIDAS DEL SUR", "Bebidas del Sur S.A.", "bebidas del sur  "],
    "panificadora_la_espiga": ["PANIFICADORA LA ESPIGA", "Panif. La Espiga", "panificadora la espiga"],
}


def _ar_money(x: float, symbol: bool = False) -> str:
    s = f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"$ {s[:-3]}" if symbol and s.endswith(",00") else s


def _dirty_amount(x: float, i: int) -> Any:
    return [_ar_money(x), x, _ar_money(x, symbol=True), f"{x:.2f}"][i % 4]


def _dirty_qty(n: int, i: int) -> Any:
    return [str(n), n, f"{n} u.", f"{n},0"][i % 4]


def _dirty_date(d: datetime, i: int) -> Any:
    return [d.strftime("%d/%m/%Y"), d.strftime("%Y-%m-%d"), d.strftime("%Y%m%d"), None, "N/D"][i % 5]


def _dirty_text(s: str, i: int) -> str:
    return [s.upper(), s.lower() + "  ", f"  {s}", s][i % 4]


def _dirty_null(i: int) -> Any:
    return ["", "N/D", "-", None][i % 4]


def _dirty_item(row, i: int) -> dict:
    base = datetime(2026, 11, 1 + i % 25)
    code = row["product_id"] if i % 5 else f" {row['product_id'].lower()} "
    item = {
        "ITM_CD": code,
        "ITM_DESC": _dirty_text(row["name"], i),
        "SUPP_NM": SUPPLIER_NAMES[row["supplier"]][i % 3],
        "UNIT_PRC": _dirty_amount(row["price"], i),
        "UNIT_CST": _dirty_amount(row["cost"], i + 1),
        "QTY_OH": _dirty_qty(row["stock"], i),
        "QTY_MIN": _dirty_qty(row["min_stock"], i + 2),
        "QTY_TGT": _dirty_qty(row["target_stock"], i + 3),
        "WK_SLS": _dirty_qty(row["weekly_sales"], i + 1),
        "PK_QTY": [f"x{row['units_per_bulk']}", str(row["units_per_bulk"]), row["units_per_bulk"]][i % 3],
        "UPD_DT": _dirty_date(base, i),
        "ACTV_FL": ["S", "1", "si", True, "SI"][i % 5],
    }
    if row["min_stock"] == 0:      # panificados: el legacy nunca tuvo stock mínimo cargado
        item["QTY_MIN"] = _dirty_null(i)
    return item


# ------------------------------------------------------------------------------- lectura --

@app.get("/api/v1/items")
def list_items(claims: dict = Depends(require_scope(READ)),
               page: Annotated[int, Query(ge=1)] = 1,
               page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 10,
               supp: Annotated[str, Query(max_length=40)] = ""):
    with kiosk_db.session() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY product_id").fetchall()
    data = [_dirty_item(r, i) for i, r in enumerate(rows)
            if not supp or r["supplier"] == supp]
    total_pages = max(1, math.ceil(len(data) / page_size))
    start = (page - 1) * page_size
    return {"DATA": data[start:start + page_size], "PAGE": page, "TOTAL_PAGES": total_pages, "TOTAL_ROWS": len(data)}


@app.get("/api/v1/suppliers")
def list_suppliers(claims: dict = Depends(require_scope(READ))):
    with kiosk_db.session() as conn:
        rows = conn.execute("SELECT * FROM suppliers ORDER BY slug").fetchall()
    out = []
    for i, r in enumerate(rows):
        out.append({"SUPP_CD": r["slug"].upper() if i % 2 else r["slug"],
                    "SUPP_NM": SUPPLIER_NAMES[r["slug"]][i % 3],
                    "MIN_AMT": _dirty_amount(r["min_order_amount"], i) if r["min_order_amount"] else _dirty_null(i),
                    "MIN_PK": str(r["min_order_bulks"]) if r["min_order_bulks"] else _dirty_null(i + 1),
                    "ORD_DAY": _dirty_text(r["order_day"], i)})
    return {"DATA": out}


# ------------------------------------------------------------------------------ escritura --

class PriceUpdate(BaseModel):
    UNIT_PRC: str = Field(pattern=r"^\d{1,3}(\.\d{3})*,\d{2}$", description="Precio en formato del legacy: 1.234,50")
    REASON: str = Field(min_length=1, max_length=200)
    REQ_BY: str = Field(min_length=1, max_length=40)     # usuario en cuyo nombre actúa el agente
    APPR_BY: str = Field(min_length=1, max_length=40)    # quién aprobó (la dueña)


class OrderLine(BaseModel):
    ITM_CD: str = Field(pattern=r"^P\d{3}$")
    PK: int = Field(ge=1, le=50)


class PurchaseOrder(BaseModel):
    SUPP_CD: str
    LINES: list[OrderLine] = Field(min_length=1, max_length=30)
    NOTE: str = Field(default="", max_length=200)
    REQ_BY: str = Field(min_length=1, max_length=40)
    APPR_BY: str = Field(min_length=1, max_length=40)


def _parse_ar(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@app.put("/api/v1/items/{code}/price")
def update_price(code: str, body: PriceUpdate, claims: dict = Depends(require_scope(WRITE))):
    with kiosk_db.session() as conn:
        row = conn.execute("SELECT * FROM products WHERE product_id = ?", (code,)).fetchone()
        if row is None:
            raise HTTPException(404, f"ARTICULO {code} INEXISTENTE")
        new = _parse_ar(body.UNIT_PRC)
        conn.execute("UPDATE products SET price = ? WHERE product_id = ?", (new, code))
        cur = conn.execute(
            "INSERT INTO price_changes (product_id, old_price, new_price, reason, requested_by, approved_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", (code, row["price"], new, body.REASON, body.REQ_BY, body.APPR_BY, _now()))
        conn.commit()
    # auditoría: el legacy registra qué cliente (agente) hizo el cambio y en nombre de quién
    return {"RESULT": "OK", "CHG_ID": cur.lastrowid, "ITM_CD": code, "OLD_PRC": _ar_money(row["price"]),
            "NEW_PRC": body.UNIT_PRC, "CLIENT": claims["sub"], "REQ_BY": body.REQ_BY, "APPR_BY": body.APPR_BY}


@app.put("/api/v1/items/{code}/cost")
def update_cost(code: str, claims: dict = Depends(require_scope(COST_WRITE))):
    """Existe en el legacy pero el agente nunca obtiene un token con este scope (permiso negado a propósito)."""
    raise HTTPException(501, "Carga de costos solo desde el backoffice de la dueña.")


@app.post("/api/v1/purchase-orders")
def create_order(body: PurchaseOrder, claims: dict = Depends(require_scope(WRITE))):
    supplier = body.SUPP_CD.strip().lower()
    with kiosk_db.session() as conn:
        if conn.execute("SELECT 1 FROM suppliers WHERE slug = ?", (supplier,)).fetchone() is None:
            raise HTTPException(404, f"PROVEEDOR {body.SUPP_CD} INEXISTENTE")
        lines, total, bulks = [], 0.0, 0
        for ln in body.LINES:
            row = conn.execute("SELECT * FROM products WHERE product_id = ?", (ln.ITM_CD,)).fetchone()
            if row is None:
                raise HTTPException(404, f"ARTICULO {ln.ITM_CD} INEXISTENTE")
            units = ln.PK * row["units_per_bulk"]
            lines.append((ln.ITM_CD, ln.PK, units, row["cost"]))
            total += units * row["cost"]
            bulks += ln.PK
        n = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] + 1
        order_id = f"OC-{datetime.now():%Y%m%d}-{n:03d}"
        conn.execute("INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (order_id, supplier, "approved", round(total, 2), bulks, body.NOTE, body.REQ_BY, body.APPR_BY,
                      _now()))
        conn.executemany("INSERT INTO purchase_order_lines VALUES (?, ?, ?, ?, ?)",
                         [(order_id, *line) for line in lines])
        conn.commit()
    return {"RESULT": "OK", "ORD_NO": order_id, "SUPP_CD": supplier.upper(), "N_LINES": str(len(lines)),
            "TOT_PK": f"{bulks} bultos", "TOT_AMT": _ar_money(round(total, 2)), "CLIENT": claims["sub"],
            "REQ_BY": body.REQ_BY, "APPR_BY": body.APPR_BY}


@app.get("/health")
def health():
    return {"status": "down" if (os.getenv("LEGACY_OUTAGE") == "1" or OUTAGE_FLAG.exists()) else "ok"}
