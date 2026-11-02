"""Corre los 5 casos de src/cases.json contra la API real y compara con el KPI del PE1.

KPI técnico (PE1): exactitud del emparejamiento >= 95 % (productos de la lista
asignados al ítem correcto del catálogo). Métricas de control: tiempo y costo
de la API por lista.
Exactitud de un caso:
  - casos "ok": líneas correctas / líneas esperadas. Una línea es correcta si el
    product_id coincide (o es null cuando el producto no está en el catálogo) y,
    si hay producto, el costo unitario (precio / unidades) difiere <= 1 %;
  - resto: 1 si el status devuelto es el esperado, 0 si no.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from list_reader import load_catalog  # noqa: E402
from motor import DEFAULT_CATALOG, run  # noqa: E402

KPI_ACCURACY = 0.95


def accuracy(case: dict, result) -> float:
    if not result.ok:
        return 0.0
    status = result.output.status.value
    if case["expected_status"] != "ok":
        return 1.0 if status == case["expected_status"] else 0.0
    if status != "ok":
        return 0.0
    got = {ln.line: ln for ln in result.output.lines}
    hits = 0
    for line, (product_id, unit_cost) in case["expected_lines"].items():
        ln = got.get(int(line))
        if ln is None or ln.product_id != product_id:
            continue
        if product_id is None or abs(ln.bulk_price / ln.units_per_bulk - unit_cost) <= 0.01 * unit_cost:
            hits += 1
    return hits / len(case["expected_lines"])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cases = json.loads((ROOT / "src" / "cases.json").read_text(encoding="utf-8"))
    catalog = load_catalog(DEFAULT_CATALOG)
    rows = []
    for case in cases:
        result = run({
            "query": case["query"], "supplier": case["supplier"], "list_format": case["format"],
            "list_path": ROOT / case["list"], "catalog": catalog,
        })
        m = result.metrics
        rows.append({
            "case": case["id"], "kind": case["kind"], "format": case["format"],
            "status": result.output.status.value if result.ok else f"error:{result.error.kind}",
            "expected": case["expected_status"], "accuracy": round(accuracy(case, result), 3),
            "proposals": len(result.proposals), "review": len(result.review),
            "attempts": m.attempts, "input_tokens": m.input_tokens, "output_tokens": m.output_tokens,
            "cost_usd": m.cost_usd, "latency_ms": m.latency_ms,
        })

    n = len(rows)
    avg = {k: sum(r[k] for r in rows) / n for k in ("accuracy", "input_tokens", "output_tokens", "cost_usd", "latency_ms")}
    print(f"\n{'case':<5}{'kind':<11}{'fmt':<7}{'status':<22}{'acc.':>6}{'prop.':>6}{'rev.':>5}{'att.':>5}"
          f"{'tok in':>8}{'tok out':>8}{'USD':>9}{'ms':>8}")
    for r in rows:
        print(f"{r['case']:<5}{r['kind']:<11}{r['format']:<7}{r['status']:<22}{r['accuracy']:>6.0%}{r['proposals']:>6}"
              f"{r['review']:>5}{r['attempts']:>5}{r['input_tokens']:>8}{r['output_tokens']:>8}{r['cost_usd']:>9.4f}{r['latency_ms']:>8}")
    print(f"{'AVG':<45}{avg['accuracy']:>6.0%}{'':>16}{avg['input_tokens']:>8.0f}{avg['output_tokens']:>8.0f}"
          f"{avg['cost_usd']:>9.4f}{avg['latency_ms']:>8.0f}")
    verdict = "CUMPLE" if avg["accuracy"] >= KPI_ACCURACY else "NO CUMPLE"
    print(f"\nKPI PE1 -> exactitud del emparejamiento {avg['accuracy']:.0%} (meta >= 95 %): {verdict}"
          f" | control: {avg['latency_ms'] / 1000:.1f} s y USD {avg['cost_usd']:.4f} por lista")

    out = ROOT / "results" / f"run_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"
    out.parent.mkdir(exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Resultados guardados en {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
