"""Canal de mensajería del kiosco (PE5): webhook de WhatsApp Business -> cola -> agente -> respuesta.

    POST /webhook   1. verifica la firma HMAC-SHA256 (X-Hub-Signature-256) sobre los bytes crudos -> 401 si falla
                    2. rechaza eventos con más de 5 minutos (timestamp del mensaje, que va firmado) -> 401
                    3. idempotencia: el wamid de cada mensaje se guarda en SQLite; un repetido no se vuelve a encolar
                    4. encola y responde 200 enseguida; un hilo trabajador procesa la cola en segundo plano
    GET  /webhook   verificación de suscripción de Meta (hub.mode / hub.verify_token / hub.challenge)

El trabajador identifica al usuario por su número (data/users.json), corre el agente de la PE4 en su nombre y
contesta por la API de envío (en desarrollo, el mock src/whatsapp_mock.py). Si el agente pide una escritura, el
canal le manda a Mabel el pedido con un código (A1, A2...) y ella responde "SI A1" o "NO A1 <motivo>" por el
mismo WhatsApp: así la aprobación humana de la PE4 funciona también desde el canal.

Uso:
    uvicorn channel_app:app --app-dir src --port 8000
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

sys.path.insert(0, str(Path(__file__).parent))
import whatsapp  # noqa: E402

log = logging.getLogger("channel")
ROOT = Path(__file__).resolve().parent.parent
MAX_EVENT_AGE_S = 5 * 60
MAX_CLOCK_SKEW_S = 60
DECISION = re.compile(r"^\s*(si|sí|ok|no)\s+(A\d+)\b[\s:,.-]*(.*)$", re.IGNORECASE | re.DOTALL)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, received_at TEXT NOT NULL, sender TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL, kind TEXT, user_id TEXT, thread_id TEXT, reply TEXT, error TEXT,
    ack_ms REAL, process_ms REAL, queue_wait_ms REAL, metrics TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    code TEXT PRIMARY KEY, thread_id TEXT NOT NULL, requester_id TEXT NOT NULL, requester_phone TEXT NOT NULL,
    action TEXT NOT NULL, summary TEXT NOT NULL, summary_public TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, decided_by TEXT, comment TEXT, decided_at TEXT
);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Store:
    """Registro de eventos (idempotencia + auditoría) y aprobaciones pendientes, en SQLite."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    def add_event(self, msg: whatsapp.IncomingMessage, ack_ms: float) -> bool:
        """True si el evento es nuevo. INSERT OR IGNORE sobre la clave primaria: atómico aunque lleguen dos a la vez."""
        with self.lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO events (event_id, received_at, sender, payload, status, ack_ms) "
                "VALUES (?, ?, ?, ?, 'queued', ?)", (msg.id, _now(), msg.sender, msg.model_dump_json(), ack_ms))
            self.conn.commit()
            return cur.rowcount == 1

    def update_event(self, event_id: str, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.lock:
            self.conn.execute(f"UPDATE events SET {cols} WHERE event_id = ?", (*fields.values(), event_id))
            self.conn.commit()

    def event(self, event_id: str) -> Optional[sqlite3.Row]:
        with self.lock:
            return self.conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()

    def unfinished(self) -> list[str]:
        with self.lock:
            return [r[0] for r in self.conn.execute(
                "SELECT event_id FROM events WHERE status IN ('queued', 'processing') ORDER BY received_at")]

    def new_approval(self, thread_id: str, requester: dict, phone: str, pending: dict) -> str:
        with self.lock:
            n = self.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] + 1
            code = f"A{n}"
            self.conn.execute("INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, NULL)",
                              (code, thread_id, requester["id"], phone, pending["action"], pending["summary"],
                               pending.get("summary_public", pending["summary"]), _now()))
            self.conn.commit()
        return code

    def approval(self, code: str) -> Optional[sqlite3.Row]:
        with self.lock:
            return self.conn.execute("SELECT * FROM approvals WHERE code = ?", (code.upper(),)).fetchone()

    def decide(self, code: str, approved: bool, by: str, comment: str) -> bool:
        """Marca la decisión solo si seguía pendiente (una misma aprobación no se decide dos veces)."""
        with self.lock:
            cur = self.conn.execute(
                "UPDATE approvals SET status = ?, decided_by = ?, comment = ?, decided_at = ? "
                "WHERE code = ? AND status = 'pending'",
                ("approved" if approved else "rejected", by, comment, _now(), code.upper()))
            self.conn.commit()
            return cur.rowcount == 1


def load_users() -> list[dict]:
    return json.loads((ROOT / "data" / "users.json").read_text(encoding="utf-8"))


def default_graph_factory():
    import agent
    return agent.build_graph(agent.Runtime(), agent.open_checkpointer(
        Path(os.getenv("CHANNEL_AGENT_STATE_DB", ROOT / ".agent_state" / "channel_checkpoints.sqlite"))))


class Channel:
    """Webhook + cola + trabajador. Las dependencias (agente, envío, secreto) se inyectan para poder probarlo."""

    def __init__(self, graph_factory: Callable = default_graph_factory, sender: Optional[whatsapp.WhatsAppSender] = None,
                 db_path: Optional[Path] = None, app_secret: Optional[str] = None, verify_token: Optional[str] = None):
        self.graph_factory = graph_factory
        self._graph = None
        self.sender = sender or whatsapp.WhatsAppSender()
        self.store = Store(Path(db_path or os.getenv("CHANNEL_DB", ROOT / "data" / "channel.db")))
        self.secret = app_secret or os.getenv("WHATSAPP_APP_SECRET", "dev-only-app-secret")
        self.verify_token = verify_token or os.getenv("WHATSAPP_VERIFY_TOKEN", "dev-only-verify-token")
        self.queue: "queue.Queue[tuple[str, float]]" = queue.Queue()
        self.worker: Optional[threading.Thread] = None

    # ---------------------------------------------------------------------------------- webhook --
    def receive(self, body: bytes, signature: Optional[str]) -> dict:
        t0 = time.perf_counter()
        if not whatsapp.verify_signature(self.secret, body, signature):
            raise HTTPException(401, "Firma HMAC inválida.")
        try:
            msgs = whatsapp.parse_messages(json.loads(body))
        except (ValueError, KeyError, TypeError) as e:
            raise HTTPException(400, f"Cuerpo inválido: {e}")
        now = time.time()
        for m in msgs:
            if now - m.timestamp > MAX_EVENT_AGE_S:
                raise HTTPException(401, f"Evento vencido: tiene {int(now - m.timestamp)} s (máximo {MAX_EVENT_AGE_S}).")
            if m.timestamp - now > MAX_CLOCK_SKEW_S:
                raise HTTPException(401, "Evento con fecha futura.")
        queued, duplicates = [], []
        for m in msgs:
            ack_ms = (time.perf_counter() - t0) * 1000
            if self.store.add_event(m, ack_ms):
                self.queue.put((m.id, time.perf_counter()))
                queued.append(m.id)
            else:
                duplicates.append(m.id)
        return {"status": "accepted", "queued": queued, "duplicates": duplicates,
                "ack_ms": round((time.perf_counter() - t0) * 1000, 2)}

    # --------------------------------------------------------------------------------- worker --
    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        for event_id in self.store.unfinished():   # recupera lo que quedó en la cola si el proceso se cayó
            self.queue.put((event_id, time.perf_counter()))
        self.worker = threading.Thread(target=self._loop, name="channel-worker", daemon=True)
        self.worker.start()

    def stop(self) -> None:
        self.queue.put(("__stop__", 0.0))

    def _loop(self) -> None:
        while True:
            event_id, enq = self.queue.get()
            try:
                if event_id == "__stop__":
                    return
                self.process(event_id, (time.perf_counter() - enq) * 1000)
            finally:
                self.queue.task_done()

    @property
    def graph(self):
        if self._graph is None:
            self._graph = self.graph_factory()
        return self._graph

    def process(self, event_id: str, queue_wait_ms: float = 0.0) -> None:
        import agent
        row = self.store.event(event_id)
        if row is None or row["status"] in ("done", "failed"):
            return
        msg = whatsapp.IncomingMessage.model_validate_json(row["payload"])
        self.store.update_event(event_id, status="processing", queue_wait_ms=round(queue_wait_ms, 1))
        t0 = time.perf_counter()
        users = load_users()
        user = next((u for u in users if u.get("phone") == msg.sender), None)
        try:
            if user is None:
                kind, metrics = "unknown_sender", {}
                reply = self._send(msg.sender, "Este número no está autorizado para usar el asistente del kiosco.")
            elif msg.type != "text" or not msg.text:
                kind, metrics = "unsupported", {}
                reply = self._send(msg.sender, "Por ahora solo entiendo mensajes de texto.")
            elif user["role"] == "owner" and (d := DECISION.match(msg.text)):
                kind = "decision"
                reply, metrics = self._decision(user, d.group(2).upper(), d.group(1).lower() != "no",
                                                d.group(3).strip(), users)
            else:
                kind = "chat"
                thread = f"wa-{event_id}"
                res = agent.start_turn(self.graph, thread, user["id"], msg.text)
                reply, metrics = self._handle_result(res, thread, user, msg.sender, users)
            self.store.update_event(event_id, status="done", kind=kind, user_id=user["id"] if user else None,
                                    reply=reply, metrics=json.dumps(metrics), finished_at=_now(),
                                    process_ms=round((time.perf_counter() - t0) * 1000, 1))
        except Exception as e:   # el canal nunca se cae por un mensaje: avisa y registra
            log.exception("error procesando %s", event_id)
            try:
                self._send(msg.sender, "No pude procesar tu mensaje por un error interno. Probá de nuevo en unos minutos.")
            except Exception:
                log.exception("tampoco pude avisar al usuario")
            self.store.update_event(event_id, status="failed", error=f"{type(e).__name__}: {e}", finished_at=_now(),
                                    process_ms=round((time.perf_counter() - t0) * 1000, 1))

    def _send(self, to: str, body: str) -> str:
        self.sender.send(to, body)
        return body

    @staticmethod
    def _metrics(res: dict) -> dict:
        return {k: res.get(k) for k in ("status", "steps", "input_tokens", "output_tokens", "cost_usd", "llm_ms")} | {
            "tools": [t["detail"].split(" ")[1] for t in res.get("trace", [])
                      if t["node"] == "decide" and t["detail"].startswith("->") and t["detail"] != "-> responder"],
            "actions": [f"{a['tool']}={a['status']}" for a in res.get("actions", [])]}

    def _handle_result(self, res: dict, thread: str, requester: dict, phone: str, users: list[dict]) -> tuple[str, dict]:
        import agent
        metrics = self._metrics(res)
        pending = agent.pending_interrupt(res)
        if pending is None:
            return self._send(phone, res["final_answer"]), metrics
        code = self.store.new_approval(thread, requester, phone, pending)
        metrics["approval_code"] = code
        ask = f"Respondé *SI {code}* para aprobar o *NO {code} <motivo>* para rechazar."
        if requester["role"] == "owner":
            return self._send(phone, f"Para hacer esto necesito tu aprobación ({code}):\n{pending['summary']}\n{ask}"), metrics
        for owner in (u for u in users if u["role"] == "owner"):
            self._send(owner["phone"], f"{requester['name']} pide ({code}):\n{pending['summary']}\n{ask}")
        return self._send(phone, f"Le pedí a la dueña que apruebe esto ({code}): {pending['summary_public']}. "
                                 "Te aviso cuando responda."), metrics

    def _decision(self, owner: dict, code: str, approved: bool, comment: str, users: list[dict]) -> tuple[str, dict]:
        import agent
        ap = self.store.approval(code)
        if ap is None or ap["status"] != "pending":
            return self._send(owner["phone"], f"No encuentro una aprobación pendiente con el código {code}."), {}
        if not self.store.decide(code, approved, owner["id"], comment):
            return self._send(owner["phone"], f"La aprobación {code} ya estaba decidida."), {}
        res = agent.resume(self.graph, ap["thread_id"], approved, owner["id"], comment)
        requester = next(u for u in users if u["id"] == ap["requester_id"])
        if requester["id"] != owner["id"]:
            self._send(owner["phone"], f"Listo, registré tu decisión sobre {code}: "
                                       f"{'APROBADA' if approved else 'RECHAZADA'}. Ya le aviso a {requester['name']}.")
        reply, metrics = self._handle_result(res, ap["thread_id"], requester, ap["requester_phone"], users)
        return reply, metrics | {"decision": "approved" if approved else "rejected", "approval_code": code}


def create_app(channel: Optional[Channel] = None) -> FastAPI:
    ch_holder: dict = {"ch": channel}

    def ch() -> Channel:
        if ch_holder["ch"] is None:
            ch_holder["ch"] = Channel()
        return ch_holder["ch"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ch().start()
        yield
        ch().stop()

    app = FastAPI(title="Canal WhatsApp del kiosco", lifespan=lifespan)
    app.state.channel = ch

    @app.get("/webhook", response_class=PlainTextResponse)
    def verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
               challenge: str = Query("", alias="hub.challenge")):
        if mode == "subscribe" and token == ch().verify_token:
            return challenge
        raise HTTPException(403, "Token de verificación inválido.")

    @app.post("/webhook")
    async def webhook(request: Request):
        body = await request.body()   # bytes crudos: la firma se valida antes de parsear el JSON
        return ch().receive(body, request.headers.get("X-Hub-Signature-256"))

    @app.get("/health")
    def health():
        return {"status": "ok", "queue_size": ch().queue.qsize()}

    return app


app = create_app()
