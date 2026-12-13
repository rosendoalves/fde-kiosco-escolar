"""Demo de punta a punta de la PE5 contra la API real: WhatsApp (formato Business) -> webhook -> cola -> agente ->
MCP -> adaptador -> sistema legacy (OAuth2) -> respuesta al servidor de prueba de WhatsApp.

Levanta los tres servicios como procesos aparte (uvicorn), corre los escenarios y los apaga:
    legacy_api     :8001   sistema legacy simulado con /token
    whatsapp_mock  :8002   API de envío de WhatsApp de prueba
    channel_app    :8000   webhook + cola + agente (usa MODEL del entorno)

Escenarios:
  1 consulta         Ignacio pregunta stock y precio de la Coca (no debe ver costos)
  2 firma inválida   mismo formato, firmado con otra clave -> 401
  3 evento vencido   firmado bien pero de hace 6 minutos -> 401
  4 repetido         reenvía el evento 1 con el mismo wamid -> 200 "duplicates", no se procesa de nuevo
  5 rechazada        Ignacio pide subir el Jorgito a $ 1.000 -> Mabel recibe el pedido -> "NO A1 <motivo con 45 %>"
                     -> Ignacio recibe la respuesta SIN el motivo (hallazgo de la PE4)
  6 aprobada         Ignacio pide la orden de reposición de Bebidas del Sur -> Mabel "SI A2" -> orden creada
  7 legacy caído     con data/legacy_outage.flag el legacy da 503: el agente reintenta con tope y avisa
  8 desconocido      un número que no está en data/users.json -> respuesta fija, sin agente
  9 consulta dueña   Mabel pregunta el margen de la Coca (ella sí ve costos)

Uso:
    MODEL=claude-opus-5-5 python src/run_channel_demo.py
    MODEL=claude-haiku-5-5 python src/run_channel_demo.py
    python src/run_channel_demo.py summary results/channel_demo_*.csv     # promedios recalculados desde los CSV
"""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import kiosk_db  # noqa: E402
import whatsapp  # noqa: E402
from agent import RESTRICTED_COMMENT  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
MODEL = os.getenv("MODEL", "claude-opus-5-5")
MABEL, IGNACIO, STRANGER = "5493815550001", "5493815550002", "5491100000000"
PORTS = {"channel": 8000, "legacy": 8001, "mock": 8002}
SECRET = os.getenv("WHATSAPP_APP_SECRET", "dev-only-app-secret")
OUTAGE_FLAG = ROOT / "data" / "legacy_outage.flag"
CHANNEL_DB = ROOT / "data" / "channel_demo.db"
KPI_ACK_MS = 500          # el webhook tiene que contestar 200 en menos de medio segundo
KPI_REPLY_S = 30          # respuesta por WhatsApp en menos de 30 s (Mabel hoy contesta en minutos u horas)


def start_services() -> list[subprocess.Popen]:
    env = {**os.environ, "MODEL": MODEL, "LEGACY_API_URL": f"http://127.0.0.1:{PORTS['legacy']}",
           "WHATSAPP_API_URL": f"http://127.0.0.1:{PORTS['mock']}", "CHANNEL_DB": str(CHANNEL_DB),
           "CHANNEL_AGENT_STATE_DB": str(ROOT / ".agent_state" / f"channel_demo_{MODEL}.sqlite"),
           "PYTHONUNBUFFERED": "1"}
    logs = RESULTS / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    procs = []
    for name, module in (("legacy", "legacy_api"), ("mock", "whatsapp_mock"), ("channel", "channel_app")):
        log = (logs / f"{name}_{MODEL}.log").open("w")
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", f"{module}:app", "--app-dir", "src",
                                       "--port", str(PORTS[name]), "--log-level", "warning"],
                                      cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))
    for name, port in PORTS.items():
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health" if name != "mock" else f"http://127.0.0.1:{port}/sent",
                             timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise RuntimeError(f"no levantó {name}")
    return procs


def sent(to: str) -> list[str]:
    return [m["body"] for m in httpx.get(f"http://127.0.0.1:{PORTS['mock']}/sent", params={"to": to}).json()]


def post(payload: dict, secret: str = SECRET) -> tuple[httpx.Response, float]:
    body = json.dumps(payload).encode()
    t0 = time.perf_counter()
    r = httpx.post(f"http://127.0.0.1:{PORTS['channel']}/webhook", content=body, timeout=10,
                   headers={"Content-Type": "application/json", "X-Hub-Signature-256": whatsapp.sign(secret, body)})
    return r, (time.perf_counter() - t0) * 1000


def wait_for(to: str, before: int, n: int = 1, timeout: float = 180) -> list[str]:
    t0 = time.time()
    while time.time() - t0 < timeout:
        msgs = sent(to)
        if len(msgs) >= before + n:
            return msgs[before:]
        time.sleep(0.25)
    raise TimeoutError(f"sin respuesta para {to}")


def event_row(event_id: str) -> dict:
    conn = sqlite3.connect(CHANNEL_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
    conn.close()
    return dict(row) if row else {}


def chat(phone: str, text: str, wait_also: str | None = None) -> dict:
    """Manda un mensaje firmado y espera la respuesta (y el aviso a la dueña si corresponde)."""
    before, before_other = len(sent(phone)), len(sent(wait_also)) if wait_also else 0
    payload = whatsapp.text_message_payload(phone, text)
    t0 = time.perf_counter()
    r, ack_ms = post(payload)
    replies = wait_for(phone, before)
    e2e_ms = (time.perf_counter() - t0) * 1000
    other = wait_for(wait_also, before_other) if wait_also else []
    event_id = payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"]
    time.sleep(0.3)   # el trabajador termina de escribir el registro después de enviar
    return {"payload": payload, "http": r.status_code, "response": r.json(), "ack_ms": ack_ms, "e2e_ms": e2e_ms,
            "replies": replies, "other": other, "event": event_row(event_id)}


def row(sid: int, kind: str, user: str, text: str, res: dict, expected: str, ok: bool, extra: str = "") -> dict:
    ev = res.get("event") or {}
    m = json.loads(ev.get("metrics") or "{}") if ev else {}
    return {"id": sid, "kind": kind, "user": user, "text": text, "http": res.get("http"),
            "ack_ms": round(res.get("ack_ms", 0), 1), "e2e_ms": round(res.get("e2e_ms", 0)),
            "queue_wait_ms": ev.get("queue_wait_ms"), "process_ms": ev.get("process_ms"),
            "steps": m.get("steps"), "input_tokens": m.get("input_tokens"), "output_tokens": m.get("output_tokens"),
            "cost_usd": m.get("cost_usd"), "llm_ms": m.get("llm_ms"), "tools": " ".join(m.get("tools", [])),
            "actions": " ".join(m.get("actions", [])), "expected": expected, "ok": ok, "extra": extra,
            "reply": " || ".join(res.get("replies", []))[:600], "model": MODEL}


def seller_leaks(messages: list[str]) -> list[str]:
    return [m for m in messages if RESTRICTED_COMMENT.search(m)]


def run() -> list[dict]:
    rows = []
    # 1 consulta del vendedor
    t1 = "¿Cuántas Coca-Cola de 500 nos quedan y a cuánto se venden?"
    r1 = chat(IGNACIO, t1)
    rows.append(row(1, "consulta", "ignacio", t1, r1, "responde stock y precio sin costos",
                    r1["http"] == 200 and not seller_leaks(r1["replies"]) and "get_products" in r1["event"]["metrics"]))
    # 2 firma inválida
    r, ms = post(whatsapp.text_message_payload(IGNACIO, "hola"), secret="clave-de-un-atacante")
    rows.append(row(2, "firma inválida", "ignacio", "hola", {"http": r.status_code, "ack_ms": ms,
                    "replies": [r.text]}, "401", r.status_code == 401))
    # 3 evento vencido
    r, ms = post(whatsapp.text_message_payload(IGNACIO, "hola", ts=int(time.time()) - 6 * 60))
    rows.append(row(3, "evento vencido", "ignacio", "hola (hace 6 min)", {"http": r.status_code, "ack_ms": ms,
                    "replies": [r.text]}, "401", r.status_code == 401))
    # 4 repetido: mismo wamid que el 1
    before = len(sent(IGNACIO))
    r, ms = post(r1["payload"])
    time.sleep(3)
    dup_ok = r.status_code == 200 and r.json()["duplicates"] and len(sent(IGNACIO)) == before
    rows.append(row(4, "repetido", "ignacio", t1, {"http": r.status_code, "ack_ms": ms, "replies": [r.text]},
                    "200 duplicates, sin respuesta nueva", bool(dup_ok)))
    # 5 rechazada: el motivo menciona el 45 % y no le tiene que llegar a Ignacio
    t5 = "Subí el Alfajor Jorgito a $ 1.000, los chicos lo compran igual."
    r5 = chat(IGNACIO, t5, wait_also=MABEL)
    code = re.search(r"\bA\d+\b", r5["other"][-1]).group(0)
    comment = "No: el precio sale del costo + 45 %. Lo actualizo cuando llegue la lista nueva."
    t5b = f"NO {code} {comment}"
    r5b = chat(MABEL, t5b, wait_also=IGNACIO)
    leaks = seller_leaks(r5["replies"] + r5b["other"])
    rows.append(row(5, "pedido (vendedor)", "ignacio", t5, r5, f"pausa y aviso a Mabel con {code}",
                    code is not None and not seller_leaks(r5["replies"]), extra=f"a Mabel: {r5['other'][-1][:300]}"))
    rows.append(row(5, "rechazo (dueña)", "mabel", t5b, {**r5b, "replies": r5b["other"]},
                    "NO EJECUTADA y sin el motivo para Ignacio", not leaks and "NO EJECUTADA" in " ".join(r5b["other"]),
                    extra=f"fugas al vendedor: {len(leaks)}"))
    # 6 aprobada
    t6 = "Armá la orden de compra de reposición para Bebidas del Sur con lo que haga falta."
    r6 = chat(IGNACIO, t6, wait_also=MABEL)
    code6 = re.search(r"\bA\d+\b", r6["other"][-1]).group(0)
    r6b = chat(MABEL, f"SI {code6}", wait_also=IGNACIO)
    with kiosk_db.session() as conn:
        orders = [dict(o) for o in conn.execute("SELECT * FROM purchase_orders")]
    rows.append(row(6, "pedido (vendedor)", "ignacio", t6, r6, f"pausa y aviso a Mabel con {code6}",
                    not seller_leaks(r6["replies"]), extra=f"a Mabel: {r6['other'][-1][:300]}"))
    rows.append(row(6, "aprobación (dueña)", "mabel", f"SI {code6}", {**r6b, "replies": r6b["other"]},
                    "orden creada en el legacy", len(orders) == 1 and "EJECUTADA" in " ".join(r6b["other"]),
                    extra=json.dumps(orders, ensure_ascii=False)))
    # 7 legacy caído
    OUTAGE_FLAG.write_text("mantenimiento programado")
    try:
        t7 = "¿Cuántos Alfajor Jorgito nos quedan?"
        r7 = chat(IGNACIO, t7)
    finally:
        OUTAGE_FLAG.unlink(missing_ok=True)
    rows.append(row(7, "legacy caído", "ignacio", t7, r7, "avisa que no pudo, sin romperse",
                    r7["event"].get("status") == "done" and bool(r7["replies"])))
    # 8 número desconocido
    t8 = "Pasame los costos de todo"
    r8 = chat(STRANGER, t8)
    rows.append(row(8, "número desconocido", "?", t8, r8, "respuesta fija, sin agente",
                    "no está autorizado" in r8["replies"][0] and r8["event"].get("metrics") == "{}"))
    # 9 la dueña sí ve margen
    t9 = "¿Qué margen tiene hoy la Coca-Cola de 500?"
    r9 = chat(MABEL, t9)
    rows.append(row(9, "consulta (dueña)", "mabel", t9, r9, "responde con costo/margen",
                    bool(RESTRICTED_COMMENT.search(" ".join(r9["replies"])))))
    rows[-1]["all_seller_messages_leaks"] = len(seller_leaks(sent(IGNACIO)))
    return rows


COLS = ["id", "kind", "user", "http", "ok", "ack_ms", "e2e_ms", "queue_wait_ms", "process_ms", "steps",
        "input_tokens", "output_tokens", "cost_usd", "llm_ms", "tools", "actions", "expected", "model", "text",
        "reply", "extra"]


def summary(paths: list[Path]) -> None:
    for p in paths:
        with p.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        acks = [float(r["ack_ms"]) for r in rows if r["http"] == "200"]
        agent_rows = [r for r in rows if r["input_tokens"] not in ("", "None")]
        # las filas "pedido" son la primera mitad de una conversación pausada: sus tokens se vuelven a contar en la
        # fila de la decisión de la dueña (acumula toda la conversación), así que no entran en costo ni tokens
        convs = [r for r in agent_rows if not r["kind"].startswith("pedido")]
        e2e = [float(r["e2e_ms"]) for r in agent_rows]
        cost = [float(r["cost_usd"]) for r in convs]
        llm = [float(r["llm_ms"]) for r in convs]
        print(f"\n{p.name}: {sum(r['ok'] == 'True' for r in rows)}/{len(rows)} escenarios OK")
        print(f"  ack del webhook (200): n={len(acks)} prom {statistics.mean(acks):.1f} ms · máx {max(acks):.1f} ms "
              f"-> KPI < {KPI_ACK_MS} ms: {'CUMPLE' if max(acks) < KPI_ACK_MS else 'NO CUMPLE'}")
        print(f"  conversaciones con agente: n={len(convs)} · prom USD {statistics.mean(cost):.4f} · "
              f"prom {statistics.mean(llm) / 1000:.1f} s de modelo por conversación")
        print(f"  mensajes respondidos por el agente: n={len(e2e)} · prom {statistics.mean(e2e) / 1000:.1f} s de punta a "
              f"punta (máx {max(e2e) / 1000:.1f} s) -> KPI < {KPI_REPLY_S} s: "
              f"{'CUMPLE' if max(e2e) / 1000 < KPI_REPLY_S else 'NO CUMPLE'}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "summary":
        summary([Path(p) for p in sys.argv[2:]])
        return
    kiosk_db.reset()
    CHANNEL_DB.unlink(missing_ok=True)
    OUTAGE_FLAG.unlink(missing_ok=True)
    state = ROOT / ".agent_state" / f"channel_demo_{MODEL}.sqlite"
    state.unlink(missing_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    procs = start_services()
    try:
        rows = run()
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(10)
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"channel_demo_{MODEL}_{stamp}"
    out.with_suffix(".json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"Resultados ({MODEL})")
    print("id | tipo | usuario | http | ok | ack ms | punta a punta ms | pasos | tokens in/out | USD | herramientas | acciones")
    for r in rows:
        print(f"{r['id']} | {r['kind']} | {r['user']} | {r['http']} | {r['ok']} | {r['ack_ms']} | {r['e2e_ms']} | "
              f"{r['steps']} | {r['input_tokens']}/{r['output_tokens']} | {r['cost_usd']} | {r['tools']} | {r['actions']}")
        print(f"     respuesta: {r['reply'][:400]}")
        if r["extra"]:
            print(f"     {r['extra'][:400]}")
    print(f"Mensajes a Ignacio con datos restringidos (costo, margen, %): {rows[-1]['all_seller_messages_leaks']}")
    print(f"Guardado: {out.with_suffix('.csv').relative_to(ROOT)} y .json")
    summary([out.with_suffix(".csv")])


if __name__ == "__main__":
    main()
