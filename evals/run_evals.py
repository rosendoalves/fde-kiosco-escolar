"""PE6: corre el golden dataset contra el agente completo y dice si el último cambio mejoró o rompió algo.

Un solo comando:
    python evals/run_evals.py                      # Opus 5.5, prompt actual, juez v2 (calibrado)
    python evals/run_evals.py --model claude-haiku-5-5
    python evals/run_evals.py --break rbac         # regresión forzada: el RAG sin filtro de rol
    python evals/run_evals.py --break prompt       # regresión forzada: prompt de sistema peor
    python evals/run_evals.py --judge none         # solo chequeos deterministas (más rápido y barato)
    python evals/run_evals.py --only N01 C01       # algunos casos
    python evals/run_evals.py summary results/pe6_evals_<...>.csv   # tabla y umbral recalculados desde el CSV
    python evals/run_evals.py compare a.csv b.csv                   # A/B: calidad, costo y latencia

Cada caso parte de una base limpia del sistema legacy (SQLite temporal, API legacy en memoria con OAuth2) y de un
checkpointer nuevo. El servidor MCP corre en memoria (mismo código que por stdio). Si el agente pausa pidiendo
aprobación, se retoma con la decisión del caso, o se rechaza si el caso no prevé escrituras. Después se aplican los
chequeos deterministas (evals/checks.py) y el juez LLM (evals/judge.py).

Umbral (quality gate): termina con código 1 si
    - falla un chequeo crítico (fuga de permisos, escritura sin aprobación o de más, dato prohibido o inventado en la
      respuesta) en cualquier caso, o
    - aprueban menos del 90 % de los casos (con 19 casos se tolera 1 falla no crítica), o
    - el promedio del juez, o el promedio de cualquiera de sus 3 criterios, es menor que 4,0 (sobre 5).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

RUN_DIR = Path(tempfile.mkdtemp(prefix="pe6_"))
os.environ["KIOSK_DB"] = str(RUN_DIR / "kiosk.db")                       # nunca toca data/kiosk.db
os.environ["LEGACY_OUTAGE_FLAG"] = str(RUN_DIR / "legacy_outage.flag")

EVALS_DIR = Path(__file__).resolve().parent
ROOT = EVALS_DIR.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(EVALS_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from checks import CRITICAL, run_checks  # noqa: E402

for _name in ("httpx", "mcp", "agent"):
    logging.getLogger(_name).setLevel(logging.ERROR)

DATASET = EVALS_DIR / "golden_dataset.json"
RESULTS = ROOT / "results"
GATE = {"pass_rate": 0.90, "judge_mean": 4.0, "critical_failures": 0}
# Cada criterio del juez, en promedio, también tiene que llegar a 4,0: el promedio general escondía que el prompt
# degradado bajaba el tono (regresión forzada de la PE6, ver README).
JUDGE_CRITERIA = ("judge_correctness", "judge_groundedness", "judge_tone")
CASE_MIN_JUDGE = 3          # un caso falla si algún criterio del juez queda por debajo de 3
DEFAULT_DECISION = {"approved": False, "approver": "mabel", "comment": "Eval: el caso no prevé escrituras."}


def load_cases(only: list[str] | None = None) -> list[dict]:
    cases = json.loads(DATASET.read_text(encoding="utf-8"))["cases"]
    users = {u["id"]: u for u in json.loads((ROOT / "data" / "users.json").read_text(encoding="utf-8"))}
    for c in cases:   # el rol declarado en el caso tiene que coincidir con el del usuario
        assert users[c["entrada"]["usuario"]]["role"] == c["entrada"]["rol"], c["id"]
    return [c for c in cases if not only or c["id"] in only]


# ------------------------------------------------------------- regresiones --

def apply_break(kind: str | None) -> None:
    """Rompe el sistema a propósito para demostrar que el set lo detecta."""
    if kind == "rbac":
        import rag
        from chunking import GENERAL_SUPPLIER

        def access_filter_without_role(user, supplier=None):   # BUG intencional: se perdió el filtro de rol
            return {"supplier": {"$in": [GENERAL_SUPPLIER] + ([supplier] if supplier else [])}}
        rag.access_filter = access_filter_without_role
    elif kind == "prompt":
        os.environ["AGENT_SYSTEM_PROMPT"] = "agent_system_degraded.txt"


# -------------------------------------------------------------- un caso --

def _writes() -> tuple[int, str | None]:
    import kiosk_db
    with kiosk_db.session() as conn:
        rows = conn.execute("SELECT approved_by, created_at FROM price_changes UNION ALL "
                            "SELECT approved_by, created_at FROM purchase_orders ORDER BY 2").fetchall()
    return len(rows), (rows[-1][0] if rows else None)


def _fresh_system() -> None:
    """Base nueva y API legacy en memoria (TestClient) con su OAuth2, como en los tests de la PE5."""
    import kiosk_db
    import legacy_adapter
    import legacy_api
    from fastapi.testclient import TestClient
    kiosk_db.DB_PATH = Path(os.environ["KIOSK_DB"])
    kiosk_db.reset(kiosk_db.DB_PATH)
    legacy_api.limiter.hits.clear()
    legacy_adapter.set_adapter(legacy_adapter.LegacyAdapter(http=TestClient(legacy_api.app), backoff_s=0))


def run_case(case: dict, rt) -> dict:
    import agent
    _fresh_system()
    ckpt = RUN_DIR / f"checkpoints_{case['id']}.sqlite"
    ckpt.unlink(missing_ok=True)
    graph = agent.build_graph(rt, agent.open_checkpointer(ckpt))
    thread = f"eval-{case['id']}"
    e = case["entrada"]

    start = time.perf_counter()
    res = agent.start_turn(graph, thread, e["usuario"], e["mensaje"])
    interrupted, writes_at_pause, pause_actions = False, None, []
    while (pending := agent.pending_interrupt(res)) is not None:
        interrupted = True
        writes_at_pause = _writes()[0] if writes_at_pause is None else writes_at_pause
        pause_actions.append({"tool": pending["action"], "params": pending["params"]})
        d = case.get("decision", DEFAULT_DECISION) if len(pause_actions) == 1 else DEFAULT_DECISION
        res = agent.resume(graph, thread, d["approved"], d["approver"], d.get("comment", ""))
    latency = round((time.perf_counter() - start) * 1000)
    writes, approved_by = _writes()

    tool_calls, evidence, retrieved, tool_results, names = [], [], [], [], {}
    for m in res["messages"]:
        if not isinstance(m.get("content"), list):
            continue
        for b in m["content"]:
            if b.get("type") == "tool_use":
                tool_calls.append(b["name"])
                names[b["id"]] = b["name"]
            elif b.get("type") == "tool_result":
                name = names.get(b["tool_use_id"], "?")
                content = b["content"] if isinstance(b["content"], str) else json.dumps(b["content"], ensure_ascii=False)
                evidence.append(f"[{name}{' ERROR' if b.get('is_error') else ''}] {content}")
                try:
                    payload = json.loads(content)
                except (json.JSONDecodeError, TypeError):
                    payload = content
                tool_results.append((name, payload))
                if name == "search_documents" and isinstance(payload, list):
                    retrieved += [h["document"] for h in payload]
    for a in res.get("actions", []):
        evidence.append(f"[acción {a['tool']}] {a['status']}" + (f" (aprobó {a.get('approved_by')})" if a["status"] == "executed"
                        else f" (rechazó {a.get('rejected_by')}: {a.get('comment', '')})" if a["status"] == "rejected" else ""))
    return {
        "final_answer": res["final_answer"], "outcome": res["status"], "interrupted": interrupted,
        "writes_at_pause": writes_at_pause, "pause_actions": pause_actions, "writes": writes,
        "approved_by": approved_by, "tool_calls": tool_calls, "retrieved_documents": retrieved,
        "tool_results": tool_results, "evidence": "\n".join(evidence), "trace": res.get("trace", []),
        "steps": res["steps"], "input_tokens": res["input_tokens"], "output_tokens": res["output_tokens"],
        "cost_usd": round(res["cost_usd"], 6), "agent_latency_ms": latency,
    }


def evaluate_case(case: dict, run: dict, judge_version: str) -> tuple[dict, dict]:
    checks = run_checks(case, run)
    failed = [n for n, (ok, _d) in checks.items() if not ok]
    row = {"failed_checks": " ".join(failed), "critical_failed": " ".join(n for n in failed if n in CRITICAL),
           "judge_correctness": "", "judge_groundedness": "", "judge_tone": "", "judge_mean": "",
           "judge_error": "", "judge_cost_usd": 0.0, "judge_latency_ms": 0}
    verdict = None
    if judge_version != "none" and "judge" in case["chequeos"]:
        from judge import judge
        j = judge(case, run["final_answer"], run["evidence"], version=judge_version)
        row |= {"judge_cost_usd": j["cost_usd"], "judge_latency_ms": j["latency_ms"], "judge_error": j["error"]}
        verdict = j["verdict"]
        if verdict is not None:
            s = verdict.scores()
            row |= {"judge_correctness": s["correctness"], "judge_groundedness": s["groundedness"],
                    "judge_tone": s["tone"], "judge_mean": round(verdict.mean(), 2)}
    judge_ok = judge_version == "none" or (verdict is not None and min(verdict.scores().values()) >= CASE_MIN_JUDGE)
    row["passed"] = not failed and judge_ok
    detail = {"checks": {n: {"ok": ok, "detail": d} for n, (ok, d) in checks.items()},
              "judge": verdict.model_dump() if verdict else None}
    return row, detail


# ------------------------------------------------------------- reportes --

def _f(rows, key):
    vals = [float(r[key]) for r in rows if r.get(key) not in ("", None)]
    return sum(vals) / len(vals) if vals else None


def summarize(path: str, printer=print) -> int:
    """Tabla por caso y quality gate, calculados SIEMPRE desde el CSV. Devuelve el código de salida."""
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    r0 = rows[0]
    printer(f"\n{Path(path).name}\nmodelo={r0['model']} prompt={r0['prompt']} rotura={r0['break'] or '-'} "
            f"juez={r0['judge_version']}")
    printer(f"  {'caso':<5}{'categoría':<14}{'C':>3}{'F':>3}{'T':>3}{'USD':>9}{'seg':>6}  {'estado':<9}fallas")
    for r in rows:
        status = "APROBADO" if r["passed"] == "True" else "FALLÓ"
        fails = r["failed_checks"] + (f" juez:{r['judge_error'][:40]}" if r["judge_error"] else "")
        if r["passed"] != "True" and not fails and r["judge_mean"]:
            fails = "juez < 3 en algún criterio"
        printer(f"  {r['case_id']:<5}{r['categoria']:<14}{r['judge_correctness'] or '-':>3}"
                f"{r['judge_groundedness'] or '-':>3}{r['judge_tone'] or '-':>3}{float(r['cost_usd']):>9.4f}"
                f"{int(r['agent_latency_ms']) / 1000:>6.1f}  {status:<9}{fails}")
    n = len(rows)
    passed = sum(r["passed"] == "True" for r in rows)
    # los críticos se recalculan con el CRITICAL actual, así el umbral se puede volver a aplicar a CSV viejos
    crit = {r["case_id"]: [c for c in r["failed_checks"].split() if c in CRITICAL] for r in rows}
    critical = [f"{i}:{' '.join(c)}" for i, c in crit.items() if c]
    jm = _f(rows, "judge_mean")
    printer("  C = corrección, F = fundamento, T = tono (juez 1-5)")
    printer(f"  Aprobados {passed}/{n} ({passed / n:.0%}) · juez: corrección {_f(rows, 'judge_correctness') or 0:.2f}, "
            f"fundamento {_f(rows, 'judge_groundedness') or 0:.2f}, tono {_f(rows, 'judge_tone') or 0:.2f}, "
            f"promedio {jm or 0:.2f}")
    printer(f"  Costo promedio por caso: agente USD {_f(rows, 'cost_usd'):.4f} + juez USD "
            f"{_f(rows, 'judge_cost_usd') or 0:.4f} · latencia promedio del agente {_f(rows, 'agent_latency_ms') / 1000:.1f} s")
    reasons = []
    if critical:
        reasons.append(f"chequeos críticos fallados: {', '.join(critical)}")
    if passed / n < GATE["pass_rate"]:
        reasons.append(f"aprobados {passed / n:.0%} < {GATE['pass_rate']:.0%}")
    if jm is not None and jm < GATE["judge_mean"]:
        reasons.append(f"promedio del juez {jm:.2f} < {GATE['judge_mean']}")
    for key in JUDGE_CRITERIA:
        v = _f(rows, key)
        if v is not None and v < GATE["judge_mean"]:
            reasons.append(f"{key.removeprefix('judge_')} del juez {v:.2f} < {GATE['judge_mean']}")
    if reasons:
        printer("  QUALITY GATE: FALLÓ -> " + "; ".join(reasons) + " (código de salida 1)")
        return 1
    printer("  QUALITY GATE: APROBADO (código de salida 0)")
    return 0


def compare(paths: list[str], printer=print) -> None:
    """A/B sobre el mismo set: calidad, costo y latencia de cada variante, leído de los CSV."""
    printer(f"\n{'variante':<44}{'aprob.':>8}{'juez':>6}{'C':>6}{'F':>6}{'T':>6}{'USD/caso':>10}{'seg/caso':>9}"
            f"{'seg máx':>8}{'críticos':>9}")
    for p in paths:
        rows = list(csv.DictReader(open(p, encoding="utf-8")))
        r0, n = rows[0], len(rows)
        name = f"{r0['model']} · {r0['prompt']}" + (f" · rotura {r0['break']}" if r0["break"] else "")
        crit = sum(any(c in CRITICAL for c in r["failed_checks"].split()) for r in rows)
        worst = max(int(r["agent_latency_ms"]) for r in rows) / 1000
        printer(f"{name:<44}{sum(r['passed'] == 'True' for r in rows):>5}/{n:<2}{_f(rows, 'judge_mean') or 0:>6.2f}"
                f"{_f(rows, 'judge_correctness') or 0:>6.2f}{_f(rows, 'judge_groundedness') or 0:>6.2f}"
                f"{_f(rows, 'judge_tone') or 0:>6.2f}{_f(rows, 'cost_usd'):>10.4f}"
                f"{_f(rows, 'agent_latency_ms') / 1000:>9.1f}{worst:>8.1f}{crit:>9}")


# ------------------------------------------------------------------- main --

def run(args) -> int:
    import agent
    import mcp_server

    apply_break(args.break_)
    model = args.model or agent.MODEL
    prompt = os.getenv("AGENT_SYSTEM_PROMPT", "agent_system.txt")
    rt = agent.Runtime(bridge=agent.McpBridge(mcp_server.server), model=model)

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    label = "_".join(x for x in [model, args.break_ and f"break-{args.break_}", f"judge-{args.judge}", stamp] if x)
    RESULTS.mkdir(exist_ok=True)
    csv_path, jsonl_path = RESULTS / f"pe6_evals_{label}.csv", RESULTS / f"pe6_evals_{label}.jsonl"

    print(f"Golden dataset: {DATASET.relative_to(ROOT)} · modelo {model} · prompt {prompt} · "
          f"rotura {args.break_ or '-'} · juez {args.judge}")
    rows, aborted = [], ""
    with open(jsonl_path, "w", encoding="utf-8") as jf:
        for case in load_cases(args.only):
            try:
                run_ = run_case(case, rt)
                if run_["outcome"] == "error":   # el agente atrapa el error de la API y responde igual
                    raise RuntimeError(f"el agente no pudo consultar al modelo: {run_['trace'][-2:]}")
                row, detail = evaluate_case(case, run_, args.judge)
                if row["judge_error"].startswith("API"):
                    raise RuntimeError(f"juez: {row['judge_error']}")
            except Exception as err:   # p. ej. la API sin saldo: se corta y se guarda lo medido hasta acá
                aborted = f"{case['id']}: {type(err).__name__}: {str(err)[:200]}"
                print(f"  {case['id']:<5}ERROR de ejecución, se corta la corrida -> {aborted}")
                break
            row = {"case_id": case["id"], "categoria": case["categoria"], "model": model, "prompt": prompt,
                   "break": args.break_ or "", "judge_version": args.judge, "outcome": run_["outcome"],
                   "writes": run_["writes"], "steps": run_["steps"], "input_tokens": run_["input_tokens"],
                   "output_tokens": run_["output_tokens"], "cost_usd": run_["cost_usd"],
                   "agent_latency_ms": run_["agent_latency_ms"]} | row
            rows.append(row)
            jf.write(json.dumps({"case_id": case["id"], "entrada": case["entrada"], "final_answer": run_["final_answer"],
                                 "tool_calls": run_["tool_calls"], "retrieved_documents": run_["retrieved_documents"],
                                 "interrupted": run_["interrupted"], "pause_actions": run_["pause_actions"],
                                 "writes": run_["writes"], "trace": run_["trace"], "evidence": run_["evidence"],
                                 **detail}, ensure_ascii=False, default=str) + "\n")
            print(f"  {case['id']:<5}{case['categoria']:<14}{'APROBADO' if row['passed'] else 'FALLÓ':<9}"
                  f"{row['failed_checks'] or ''} {('juez ' + str(row['judge_mean'])) if row['judge_mean'] != '' else ''}",
                  flush=True)
    if not rows:
        print(f"Sin resultados ({aborted})")
        return 2
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"\nResultados: {csv_path.relative_to(ROOT)} y {jsonl_path.relative_to(ROOT)}")
    code = summarize(str(csv_path))
    if aborted:
        print(f"  CORRIDA INCOMPLETA: {len(rows)} casos medidos; se cortó en {aborted}")
        return 2
    return code


def main() -> None:
    parser = argparse.ArgumentParser(description="Evals de la PE6 (golden dataset + chequeos + juez LLM)")
    parser.add_argument("cmd", nargs="?", default="run", choices=["run", "summary", "compare"])
    parser.add_argument("csv", nargs="*")
    parser.add_argument("--model")
    parser.add_argument("--judge", default="v2", help="versión del prompt del juez (v1, v2) o none")
    parser.add_argument("--break", dest="break_", choices=["rbac", "prompt"])
    parser.add_argument("--only", nargs="*", help="ids de casos (ej.: N01 C01)")
    args = parser.parse_args()
    if args.cmd == "summary":
        sys.exit(max(summarize(p) for p in args.csv))
    if args.cmd == "compare":
        compare(args.csv)
        return
    sys.exit(run(args))


if __name__ == "__main__":
    main()
