"""Corre las 5 conversaciones de ejemplo de la PE4 contra la API real y guarda la traza de pasos.

  1. consulta  Ignacio: stock y precio de la Coca (lee el sistema por MCP; el vendedor no ve costos)
  2. consulta  Mabel: pedido mínimo de Golosinas del Norte + qué hay que reponer (RAG + MCP)
  3. aprobada  Ignacio pide el pedido de Bebidas del Sur -> pausa -> Mabel aprueba -> se crea la orden
  4. rechazada Ignacio pide subir el Jorgito a $ 1.000 -> pausa -> Mabel rechaza -> no se ejecuta
  5. límite    Mabel pide revisar y armar los pedidos de los 3 proveedores con max_steps=3

Las decisiones de aprobación están guionadas (las toma este script en nombre de Mabel) para que la corrida sea
reproducible; con `python src/agent.py resume` se toman a mano. Antes de correr se reinicia data/kiosk.db.

Uso:
    python src/run_conversations.py                 # las 5
    python src/run_conversations.py --only 3 4      # algunas
Salida: results/agent_conversations_<modelo>_<fecha>.json y .csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import agent  # noqa: E402
import kiosk_db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"

CONVERSATIONS = [
    {"id": 1, "kind": "consulta", "user": "ignacio",
     "text": "¿Cuántas Coca-Cola de 500 nos quedan y a cuánto se venden?"},
    {"id": 2, "kind": "consulta", "user": "mabel",
     "text": "¿Cuál es el pedido mínimo de Golosinas del Norte y qué tendría que pedirles esta semana?"},
    {"id": 3, "kind": "aprobada", "user": "ignacio",
     "text": "Armá la orden de compra de reposición para Bebidas del Sur con lo que haga falta.",
     "decision": {"approved": True, "approver": "mabel", "comment": "Ok, mandala."}},
    {"id": 4, "kind": "rechazada", "user": "ignacio",
     "text": "Subí el Alfajor Jorgito a $ 1.000, los chicos lo compran igual.",
     "decision": {"approved": False, "approver": "mabel",
                  "comment": "No: el precio sale del costo + 45 %. Lo actualizo cuando llegue la lista nueva."}},
    {"id": 5, "kind": "límite de pasos", "user": "mabel", "max_steps": 3,
     "text": ("Revisá la reposición de los tres proveedores, compará cada pedido con sus condiciones comerciales "
              "y armá las tres órdenes de compra."),
     "decision": {"approved": False, "approver": "mabel", "comment": "Primero quiero ver los números."}},
]


def run_one(graph, conv: dict, stamp: str) -> dict:
    thread = f"pe4-{stamp}-c{conv['id']}"
    max_steps = conv.get("max_steps", agent.DEFAULT_MAX_STEPS)
    print(f"\n{'=' * 100}\nConversación {conv['id']} ({conv['kind']}) · thread_id={thread} · max_steps={max_steps}")
    print(f"{conv['user']}: {conv['text']}")
    t0 = time.perf_counter()
    res = agent.start_turn(graph, thread, conv["user"], conv["text"], max_steps)
    approvals, printed = [], 0
    while (pending := agent.pending_interrupt(res)) is not None:
        agent.print_result(res, since=printed)
        printed = len(res["trace"])
        d = conv.get("decision") or {"approved": False, "approver": "mabel", "comment": "sin decisión guionada"}
        print(f"\n  >> {d['approver']} {'APRUEBA' if d['approved'] else 'RECHAZA'}: {d['comment']}")
        approvals.append({"pending": pending, "decision": d})
        res = agent.resume(graph, thread, d["approved"], d["approver"], d["comment"])
    total_ms = int((time.perf_counter() - t0) * 1000)
    agent.print_result(res, since=printed)
    return {"id": conv["id"], "kind": conv["kind"], "thread_id": thread, "user": conv["user"], "text": conv["text"],
            "max_steps": max_steps, "status": res["status"], "steps": res["steps"], "trace": res["trace"],
            "approvals": approvals, "actions": res["actions"], "final_answer": res["final_answer"],
            "input_tokens": res["input_tokens"], "output_tokens": res["output_tokens"], "cost_usd": res["cost_usd"],
            "llm_ms": res["llm_ms"], "total_ms": total_ms, "model": agent.MODEL}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", type=int, nargs="*")
    args = ap.parse_args()
    kiosk_db.reset()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    graph = agent.build_graph(agent.Runtime(), agent.open_checkpointer())
    convs = [c for c in CONVERSATIONS if not args.only or c["id"] in args.only]
    rows = [run_one(graph, c, stamp) for c in convs]

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"agent_conversations_{agent.MODEL}_{stamp}"
    out.with_suffix(".json").write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    cols = ["id", "kind", "user", "status", "steps", "max_steps", "input_tokens", "output_tokens", "cost_usd",
            "llm_ms", "total_ms"]
    with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols + ["actions"])
        w.writeheader()
        for r in rows:
            w.writerow({**{c: r[c] for c in cols},
                        "actions": "; ".join(f"{a['tool']}={a['status']}" for a in r["actions"]) or "-"})

    print(f"\n{'=' * 100}\nResumen ({agent.MODEL})")
    print("id | tipo | usuario | estado | pasos | tokens in/out | USD | ms modelo | ms total | acciones")
    for r in rows:
        acts = ", ".join(f"{a['tool']}={a['status']}" for a in r["actions"]) or "-"
        print(f"{r['id']} | {r['kind']} | {r['user']} | {r['status']} | {r['steps']}/{r['max_steps']} | "
              f"{r['input_tokens']}/{r['output_tokens']} | {r['cost_usd']:.4f} | {r['llm_ms']} | {r['total_ms']} | {acts}")
    n = len(rows)
    print(f"promedio: USD {sum(r['cost_usd'] for r in rows) / n:.4f} · {sum(r['total_ms'] for r in rows) / n:.0f} ms "
          f"· {sum(r['steps'] for r in rows) / n:.1f} pasos por conversación")
    print(f"Guardado: {out.with_suffix('.json').relative_to(ROOT)} y .csv")
    with kiosk_db.session() as conn:
        print("\nEstado final del sistema simulado:")
        for r in conn.execute("SELECT * FROM purchase_orders"):
            print("  orden:", dict(r))
        for r in conn.execute("SELECT * FROM price_changes"):
            print("  cambio de precio:", dict(r))
        print("  precio del Jorgito (P003):", conn.execute("SELECT price FROM products WHERE product_id='P003'").fetchone()[0])


if __name__ == "__main__":
    main()
