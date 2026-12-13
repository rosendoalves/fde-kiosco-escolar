"""Adaptador (capa anticorrupción) entre el sistema legacy del kiosco y el resto del sistema (PE5).

Dos responsabilidades:

1. Normalizar los datos sucios del legacy a modelos Pydantic limpios (Item, Supplier, PriceChange, Order).
   Tipos de suciedad que resuelve, cada uno con su función y su test (tests/test_integration.py):
     1. montos como texto en formato argentino o con símbolo ("1.234,50", "$ 1.310", "1890.00")  -> parse_amount
     2. fechas en varios formatos ("05/11/2026", "2026-11-05", "20261105")                       -> parse_date
     3. nulos escritos de distintas formas ("", "N/D", "-", "null", None)                         -> is_null
     4. mayúsculas inconsistentes y espacios de más ("ALFAJOR JORGITO  ")                         -> clean_text
     5. cantidades con unidad o decimales ("25 u.", "x40", "12,0")                                 -> parse_qty
     6. banderas sí/no ("S", "1", "si", true)                                                      -> parse_flag
     7. proveedor escrito de varias formas ("Bebidas del Sur S.A.", "BEBIDAS DEL SUR")            -> supplier_slug
     8. códigos con espacios y minúsculas (" p001 ")                                               -> clean_code

2. Hablar con la API legacy de forma segura y resiliente:
   - pide tokens OAuth2 (credenciales de cliente) con el scope MÍNIMO para cada operación: kiosk:read para
     leer y kiosk:write solo para escribir. Los tokens se guardan en memoria hasta un minuto antes de vencer.
   - reintenta con tope (3 intentos, espera exponencial) ante caídas, timeouts, 5xx y 429 (respeta Retry-After).
     Si no hay caso, levanta LegacyUnavailable con un mensaje para el usuario.
   - recorre la paginación del legacy.

Configuración por entorno: LEGACY_API_URL, LEGACY_CLIENT_ID, LEGACY_CLIENT_SECRET.
"""
from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from datetime import date, datetime
from typing import Any, Literal, Optional

import httpx
from pydantic import BaseModel, Field

log = logging.getLogger("legacy_adapter")

READ, WRITE = "kiosk:read", "kiosk:write"
SupplierSlug = Literal["golosinas_norte", "bebidas_sur", "panificadora_la_espiga"]
NULLS = {"", "n/d", "nd", "-", "--", "null", "none", "s/d", "0000-00-00", "00/00/0000"}


class LegacyError(Exception):
    """Error de negocio o de datos que devolvió el legacy (no tiene sentido reintentar)."""


class LegacyForbidden(LegacyError):
    """El token no tiene el scope necesario (403)."""


class LegacyUnavailable(Exception):
    """El legacy no respondió después de los reintentos."""


# ---------------------------------------------------------------------------------- normalizar --

def is_null(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip().lower() in NULLS)


def clean_text(v: Any) -> Optional[str]:
    """Saca espacios de más y aplica UN criterio de mayúsculas a todas las filas, vengan como vengan:
    'ALFAJOR JORGITO CHOCOLATE  ', 'alfajor jorgito chocolate' -> 'Alfajor Jorgito Chocolate'.
    Unidades y conectores van en minúscula ('500 ml', 'Agua Villavicencio sin Gas')."""
    if is_null(v):
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    words = []
    for w in s.split(" "):
        lw = w.lower()
        if re.fullmatch(r"\d+([.,]\d+)?(ml|l|g|kg|cc|u)?|ml|l|g|kg|cc|x|de|del|la|el|y|o|con|sin", lw):
            words.append(lw)
        else:   # 'coca-cola' -> 'Coca-Cola'
            words.append("-".join(p[:1].upper() + p[1:] for p in lw.split("-")))
    s = " ".join(words)
    return s[:1].upper() + s[1:]


def clean_code(v: Any) -> str:
    return str(v).strip().upper()


def parse_amount(v: Any) -> Optional[float]:
    """'1.234,50' -> 1234.5 ; '$ 1.310' -> 1310.0 ; '1890.00' -> 1890.0 ; 870 -> 870.0 ; 'N/D' -> None.

    Regla para el punto: si hay punto y coma, el punto es de miles (formato argentino). Si solo hay punto y le
    siguen exactamente 3 dígitos, es de miles ('1.310'); si no, es decimal ('1890.00')."""
    if is_null(v):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = re.sub(r"[^\d,.\-]", "", str(v))
    if not s or not re.search(r"\d", s):
        raise ValueError(f"monto ilegible: {v!r}")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    return float(s)


DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%d/%m/%y")


def parse_date(v: Any) -> Optional[date]:
    if is_null(v):
        return None
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"fecha en formato desconocido: {v!r}")


def parse_qty(v: Any) -> Optional[int]:
    """'25 u.' -> 25 ; 'x40' -> 40 ; '12,0' -> 12 ; 7 -> 7 ; '' -> None."""
    if is_null(v):
        return None
    amount = parse_amount(v)
    if amount is None or amount != int(amount):
        raise ValueError(f"cantidad no entera: {v!r}")
    return int(amount)


def parse_flag(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if is_null(v):
        return False
    s = str(v).strip().lower()
    if s in {"s", "si", "sí", "1", "y", "yes", "true", "t"}:
        return True
    if s in {"n", "no", "0", "false", "f"}:
        return False
    raise ValueError(f"bandera ilegible: {v!r}")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", " ", s)


SUPPLIER_KEYWORDS = {"golosinas_norte": "golosinas", "bebidas_sur": "bebidas", "panificadora_la_espiga": "espiga"}


def supplier_slug(v: Any) -> str:
    """'Bebidas del Sur S.A.', 'BEBIDAS DEL SUR', 'bebidas_sur' -> 'bebidas_sur'."""
    if is_null(v):
        raise ValueError("proveedor vacío")
    s = str(v).strip().lower()
    if s in SUPPLIER_KEYWORDS:
        return s
    folded = _fold(s)
    for slug, kw in SUPPLIER_KEYWORDS.items():
        if kw in folded.split():
            return slug
    raise ValueError(f"proveedor desconocido: {v!r}")


# ------------------------------------------------------------------------------ modelos limpios --

class Item(BaseModel):
    product_id: str = Field(pattern=r"^P\d{3}$")
    name: str = Field(min_length=2)
    supplier: SupplierSlug
    sale_price: float = Field(gt=0)
    cost: float = Field(gt=0)
    stock: int = Field(ge=0)
    min_stock: int = Field(ge=0)
    target_stock: int = Field(ge=0)
    weekly_sales: int = Field(ge=0)
    units_per_bulk: int = Field(ge=1, le=500)
    updated_at: Optional[date] = None
    active: bool = True

    @classmethod
    def from_legacy(cls, raw: dict) -> "Item":
        return cls(product_id=clean_code(raw["ITM_CD"]), name=clean_text(raw.get("ITM_DESC")) or "",
                   supplier=supplier_slug(raw.get("SUPP_NM")), sale_price=parse_amount(raw.get("UNIT_PRC")),
                   cost=parse_amount(raw.get("UNIT_CST")), stock=parse_qty(raw.get("QTY_OH")) or 0,
                   min_stock=parse_qty(raw.get("QTY_MIN")) or 0, target_stock=parse_qty(raw.get("QTY_TGT")) or 0,
                   weekly_sales=parse_qty(raw.get("WK_SLS")) or 0, units_per_bulk=parse_qty(raw.get("PK_QTY")),
                   updated_at=parse_date(raw.get("UPD_DT")), active=parse_flag(raw.get("ACTV_FL")))


class Supplier(BaseModel):
    slug: SupplierSlug
    name: str
    min_order_amount: float = Field(ge=0)
    min_order_bulks: int = Field(ge=0)
    order_day: str

    @classmethod
    def from_legacy(cls, raw: dict) -> "Supplier":
        slug = supplier_slug(raw.get("SUPP_CD"))
        return cls(slug=slug, name=OFFICIAL_SUPPLIER_NAMES[slug], min_order_amount=parse_amount(raw.get("MIN_AMT")) or 0,
                   min_order_bulks=parse_qty(raw.get("MIN_PK")) or 0,
                   order_day=(clean_text(raw.get("ORD_DAY")) or "").lower())


OFFICIAL_SUPPLIER_NAMES = {"golosinas_norte": "Golosinas del Norte", "bebidas_sur": "Bebidas del Sur",
                           "panificadora_la_espiga": "Panificadora La Espiga"}


class PriceChange(BaseModel):
    change_id: int
    product_id: str
    old_price: float
    new_price: float


class Order(BaseModel):
    order_id: str = Field(pattern=r"^OC-\d{8}-\d{3}$")
    supplier: SupplierSlug
    lines: int = Field(ge=1)
    total_bulks: int = Field(ge=1)
    total_cost: float = Field(ge=0)


def to_legacy_amount(x: float) -> str:
    s = f"{x:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


# --------------------------------------------------------------------------------- cliente HTTP --

class LegacyAdapter:
    """Cliente del legacy. `http` permite inyectar un cliente (en los tests, TestClient de FastAPI en memoria)."""

    def __init__(self, base_url: Optional[str] = None, client_id: Optional[str] = None,
                 client_secret: Optional[str] = None, http: Optional[httpx.Client] = None,
                 max_attempts: int = 3, backoff_s: float = 0.3, timeout_s: float = 3.0, page_size: int = 10):
        self.base_url = (base_url or os.getenv("LEGACY_API_URL", "http://127.0.0.1:8001")).rstrip("/")
        self.client_id = client_id or os.getenv("LEGACY_CLIENT_ID", "kiosk-agent")
        self.client_secret = client_secret or os.getenv("LEGACY_CLIENT_SECRET", "dev-only-agent-secret")
        self.http = http or httpx.Client(base_url=self.base_url, timeout=timeout_s)
        self.max_attempts, self.backoff_s, self.page_size = max_attempts, backoff_s, page_size
        self._tokens: dict[str, tuple[str, float]] = {}
        self.stats = {"requests": 0, "retries": 0, "token_requests": 0}

    # -- tokens --
    def token(self, scope: str) -> str:
        cached = self._tokens.get(scope)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        r = self._send("POST", "/token", data={"grant_type": "client_credentials", "scope": scope},
                       auth=(self.client_id, self.client_secret))
        self.stats["token_requests"] += 1
        if r.status_code != 200:
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            raise LegacyForbidden(f"El sistema de gestión no dio el permiso {scope}: "
                                  f"{body.get('error_description') or r.status_code}")
        data = r.json()
        self._tokens[scope] = (data["access_token"], time.time() + data["expires_in"])
        return data["access_token"]

    # -- transporte con reintentos --
    def _send(self, method: str, path: str, **kw) -> httpx.Response:
        last = ""
        for attempt in range(1, self.max_attempts + 1):
            self.stats["requests"] += 1
            try:
                r = self.http.request(method, path, **kw)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                last = f"{type(e).__name__}"
            else:
                if r.status_code < 500 and r.status_code != 429:
                    return r
                last = f"HTTP {r.status_code}"
                if r.status_code == 429:
                    wait = min(float(r.headers.get("Retry-After", "1")), 5.0)
                    if attempt < self.max_attempts:
                        self.stats["retries"] += 1
                        log.warning("legacy %s %s -> 429, espero %.1f s (intento %d/%d)", method, path, wait,
                                    attempt, self.max_attempts)
                        time.sleep(wait)
                        continue
            if attempt < self.max_attempts:
                self.stats["retries"] += 1
                wait = self.backoff_s * 2 ** (attempt - 1)
                log.warning("legacy %s %s -> %s, reintento en %.1f s (intento %d/%d)", method, path, last, wait,
                            attempt, self.max_attempts)
                time.sleep(wait)
        log.error("legacy %s %s -> %s después de %d intentos", method, path, last, self.max_attempts)
        raise LegacyUnavailable(f"El sistema de gestión del kiosco no responde ({last}, {self.max_attempts} intentos). "
                                "No se pudo completar la operación; probá de nuevo en unos minutos.")

    def _call(self, method: str, path: str, scope: str, **kw) -> Any:
        for _ in range(2):   # un segundo intento solo si el token venció o lo revocaron (401)
            r = self._send(method, path, headers={"Authorization": f"Bearer {self.token(scope)}"}, **kw)
            if r.status_code == 401:
                self._tokens.pop(scope, None)
                continue
            break
        if r.status_code == 403:
            raise LegacyForbidden(f"Permiso insuficiente en el sistema de gestión ({scope}).")
        if r.status_code >= 400:
            detail = r.json().get("detail", r.text) if "json" in r.headers.get("content-type", "") else r.text
            raise LegacyError(f"El sistema de gestión rechazó la operación: {detail}")
        return r.json()

    # -- operaciones --
    def list_items(self, supplier: str = "") -> list[Item]:
        items, page = [], 1
        while True:
            data = self._call("GET", "/api/v1/items", READ,
                              params={"page": page, "page_size": self.page_size, **({"supp": supplier} if supplier else {})})
            for raw in data["DATA"]:
                try:
                    items.append(Item.from_legacy(raw))
                except (ValueError, KeyError) as e:   # una fila irrecuperable no tira abajo toda la consulta
                    log.warning("fila descartada del legacy %s: %s", raw.get("ITM_CD"), e)
            if page >= int(data["TOTAL_PAGES"]):
                return items
            page += 1

    def list_suppliers(self) -> dict[str, Supplier]:
        data = self._call("GET", "/api/v1/suppliers", READ)
        return {s.slug: s for s in (Supplier.from_legacy(r) for r in data["DATA"])}

    def update_price(self, product_id: str, new_price: float, reason: str, requested_by: str,
                     approved_by: str) -> PriceChange:
        data = self._call("PUT", f"/api/v1/items/{product_id}/price", WRITE,
                          json={"UNIT_PRC": to_legacy_amount(new_price), "REASON": reason, "REQ_BY": requested_by,
                                "APPR_BY": approved_by})
        return PriceChange(change_id=int(data["CHG_ID"]), product_id=clean_code(data["ITM_CD"]),
                           old_price=parse_amount(data["OLD_PRC"]), new_price=parse_amount(data["NEW_PRC"]))

    def create_order(self, supplier: str, items: list[dict], note: str, requested_by: str, approved_by: str) -> Order:
        data = self._call("POST", "/api/v1/purchase-orders", WRITE,
                          json={"SUPP_CD": supplier.upper(), "NOTE": note, "REQ_BY": requested_by,
                                "APPR_BY": approved_by,
                                "LINES": [{"ITM_CD": i["product_id"], "PK": int(i["bulks"])} for i in items]})
        return Order(order_id=data["ORD_NO"], supplier=supplier_slug(data["SUPP_CD"]), lines=parse_qty(data["N_LINES"]),
                     total_bulks=parse_qty(data["TOT_PK"]), total_cost=parse_amount(data["TOT_AMT"]))


_default: Optional[LegacyAdapter] = None


def get_adapter() -> LegacyAdapter:
    """Adaptador del proceso. Los tests lo reemplazan con set_adapter() por uno en memoria."""
    global _default
    if _default is None:
        _default = LegacyAdapter()
    return _default


def set_adapter(adapter: Optional[LegacyAdapter]) -> None:
    global _default
    _default = adapter
