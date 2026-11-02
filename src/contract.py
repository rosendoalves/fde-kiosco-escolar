"""Contrato de datos del motor (EngineInput / EngineOutput), derivado de la HU1 del PE1.

HU1: "Como dueña del negocio, quiero cargar la lista de un proveedor (Excel, PDF o
imagen) y recibir una alerta con los productos cuyo costo cambió y el nuevo precio
de venta propuesto, para aprobarlo y avisarle al vendedor el mismo día."
Criterios: empareja bien al menos el 95 % de los productos, lo que no empareja
queda aparte para revisión manual y ningún precio cambia sin aprobación de la dueña.

EngineInput y EngineOutput son las clases "Entrada" y "Salida" de la consigna.
"""
from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

PRODUCT_ID_PATTERN = r"^P\d{3}$"


class ListFormat(str, Enum):
    TEXT = "text"
    CSV = "csv"
    XLSX = "xlsx"
    PDF = "pdf"
    IMAGE = "image"


EXTENSIONS = {
    ListFormat.CSV: {".csv"},
    ListFormat.XLSX: {".xlsx"},
    ListFormat.PDF: {".pdf"},
    ListFormat.IMAGE: {".png", ".jpg", ".jpeg"},
    ListFormat.TEXT: {".txt"},
}


class CatalogItem(BaseModel):
    product_id: str = Field(pattern=PRODUCT_ID_PATTERN)
    name: str = Field(min_length=2)
    current_cost: float = Field(gt=0, description="costo unitario actual en ARS")
    current_price: float = Field(gt=0, description="precio de venta actual en ARS")


class EngineInput(BaseModel):
    """Lo que recibe el motor: la lista del proveedor + el catálogo del kiosco."""

    query: str = Field(min_length=5, max_length=1000)
    supplier: str = Field(min_length=2, max_length=100)
    list_format: ListFormat
    list_path: Path
    catalog: list[CatalogItem] = Field(min_length=1)
    markup: float = Field(default=0.45, ge=0, le=2)
    min_confidence: float = Field(default=0.8, ge=0, le=1)

    @model_validator(mode="after")
    def file_matches_format(self) -> "EngineInput":
        if not self.list_path.is_file():
            raise ValueError(f"no existe el archivo {self.list_path}")
        if self.list_path.suffix.lower() not in EXTENSIONS[self.list_format]:
            raise ValueError(f"la extensión {self.list_path.suffix} no corresponde al formato {self.list_format.value}")
        ids = [c.product_id for c in self.catalog]
        if len(ids) != len(set(ids)):
            raise ValueError("el catálogo tiene product_id repetidos")
        return self


class Status(str, Enum):
    OK = "ok"
    NEEDS_CLARIFICATION = "needs_clarification"
    OUT_OF_SCOPE = "out_of_scope"


class ListLine(BaseModel):
    """Una línea de la lista del proveedor y su emparejamiento con el catálogo."""

    line: int = Field(ge=1)
    supplier_description: str = Field(min_length=1)
    bulk_price: float = Field(gt=0, description="precio de la presentación (unidad, caja o pack) en ARS")
    units_per_bulk: int = Field(ge=1, le=500)
    product_id: Optional[str] = Field(default=None, pattern=PRODUCT_ID_PATTERN)
    confidence: float = Field(ge=0, le=1)


class EngineOutput(BaseModel):
    """Lo que devuelve el modelo, validado antes de mostrarse a la dueña."""

    status: Status
    supplier: str = Field(min_length=2)
    lines: list[ListLine] = []
    explanation: str = Field(min_length=20, max_length=1500)
    requires_owner_approval: Literal[True] = True

    @model_validator(mode="after")
    def coherence(self) -> "EngineOutput":
        if self.status == Status.OK:
            if not self.lines:
                raise ValueError("status 'ok' sin líneas leídas")
            numbers = [ln.line for ln in self.lines]
            if numbers != sorted(set(numbers)):
                raise ValueError("los números de línea deben ser únicos y estar en orden")
            matched = [ln.product_id for ln in self.lines if ln.product_id]
            if len(matched) != len(set(matched)):
                raise ValueError("un mismo product_id quedó asignado a dos líneas")
        elif self.lines:
            raise ValueError(f"status '{self.status.value}' no debe traer líneas")
        return self


class PriceProposal(BaseModel):
    """Propuesta que arma el motor (en código, no el modelo) para que apruebe la dueña."""

    product_id: str
    name: str
    current_cost: float
    new_cost: float
    cost_change_pct: float
    current_price: float
    proposed_price: float


class SellerPrice(BaseModel):
    """Lo único que ve el vendedor: producto y precio de venta (sin costos ni ganancia)."""

    name: str
    price: float
