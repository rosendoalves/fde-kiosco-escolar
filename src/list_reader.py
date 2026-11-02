"""Convierte la lista del proveedor (texto, CSV, Excel, PDF o imagen) en bloques de
contenido para la API de Anthropic, y carga el catálogo del kiosco."""
from __future__ import annotations

import base64
import csv
from pathlib import Path

from openpyxl import load_workbook

from contract import CatalogItem, EngineInput, ListFormat

IMAGE_MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def load_catalog(path: Path) -> list[CatalogItem]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [CatalogItem(**row) for row in csv.DictReader(f, delimiter=";")]


def _xlsx_as_text(path: Path) -> str:
    wb = load_workbook(path, read_only=True, data_only=True)
    rows = []
    for ws in wb.worksheets:
        rows.append(f"[Hoja: {ws.title}]")
        for row in ws.iter_rows(values_only=True):
            cells = ["" if c is None else str(c) for c in row]
            if any(cells):
                rows.append(" | ".join(cells))
    return "\n".join(rows)


def list_content_blocks(e: EngineInput) -> list[dict]:
    """Bloques de contenido con la lista: texto plano, documento PDF o imagen."""
    path = e.list_path
    if e.list_format in (ListFormat.TEXT, ListFormat.CSV):
        return [{"type": "text", "text": "LISTA DEL PROVEEDOR:\n" + path.read_text(encoding="utf-8-sig")}]
    if e.list_format == ListFormat.XLSX:
        return [{"type": "text", "text": "LISTA DEL PROVEEDOR (Excel):\n" + _xlsx_as_text(path)}]
    data = base64.standard_b64encode(path.read_bytes()).decode()
    if e.list_format == ListFormat.PDF:
        return [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}]
    return [{"type": "image", "source": {"type": "base64", "media_type": IMAGE_MEDIA_TYPES[path.suffix.lower()], "data": data}}]
