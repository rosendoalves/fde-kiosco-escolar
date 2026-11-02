"""Reglas de precio del kiosco, en código (no las decide el modelo).

precio propuesto = costo unitario nuevo x (1 + markup), redondeado hacia arriba a $10.
"""
from __future__ import annotations

import math

from contract import CatalogItem, EngineOutput, ListLine, PriceProposal, SellerPrice


def round_up_10(value: float) -> float:
    return float(math.ceil(value / 10) * 10)


def build_proposals(
    output: EngineOutput, catalog: list[CatalogItem], markup: float, min_confidence: float
) -> tuple[list[PriceProposal], list[ListLine]]:
    """Devuelve (propuestas de precio para aprobar, líneas para revisión manual)."""
    by_id = {c.product_id: c for c in catalog}
    proposals, review = [], []
    for ln in output.lines:
        item = by_id.get(ln.product_id) if ln.product_id else None
        if item is None or ln.confidence < min_confidence:
            review.append(ln)
            continue
        new_cost = round(ln.bulk_price / ln.units_per_bulk, 2)
        if abs(new_cost - item.current_cost) < 0.5:
            continue  # el costo no cambió: no hay nada que aprobar
        proposals.append(PriceProposal(
            product_id=item.product_id,
            name=item.name,
            current_cost=item.current_cost,
            new_cost=new_cost,
            cost_change_pct=round((new_cost / item.current_cost - 1) * 100, 1),
            current_price=item.current_price,
            proposed_price=round_up_10(new_cost * (1 + markup)),
        ))
    return proposals, review


def seller_view(proposals: list[PriceProposal]) -> list[SellerPrice]:
    """Vista del vendedor: solo producto y precio de venta (rol sin acceso a costos)."""
    return [SellerPrice(name=p.name, price=p.proposed_price) for p in proposals]
