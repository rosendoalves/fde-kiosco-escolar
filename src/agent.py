"""Agente supervisado del kiosco (PE4): LangGraph + servidor MCP propio + aprobación humana.

Grafo (ver docs/agent_graph.md, exportado en Mermaid):

    START -> decide --(herramienta de lectura)--> execute_tool -> decide
                    --(herramienta de escritura)--> request_approval --(aprobada)--> execute_tool -> decide
                                                                    --(rechazada)--> decide
                    --(respuesta final | límite de pasos | error)--> respond -> END

Estado (AgentState): messages, user, steps, max_steps y pending_approval, más la traza de pasos, las acciones de
escritura del turno y las métricas (tokens, USD, ms). Un checkpointer SQLite guarda el estado después de cada
nodo: una conversación pausada en la aprobación se retoma en otro proceso con el mismo thread_id.

Herramientas:
  - search_documents: el RAG de la PE3 (búsqueda híbrida con permisos por rol y proveedor), local.
  - get_products, get_restock_suggestion, update_sale_price, create_purchase_order: del servidor MCP
    (src/mcp_server.py, por stdio). Las de escritura se detectan por la anotación MCP readOnlyHint=false.

Uso:
    python src/agent.py chat --user ignacio --thread t1 "¿Cuántas Coca nos quedan?"
    python src/agent.py chat --user ignacio --thread t2 "Armá el pedido para Bebidas del Sur"   # pausa
    python src/agent.py state --thread t2                                  # estado guardado (otro proceso)
    python src/agent.py resume --thread t2 --approve --approver mabel      # o --reject --comment "..."
    python src/agent.py graph                                              # escribe docs/agent_graph.md
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from string import Template
from typing import Any, Callable, Literal, Optional

import anthropic
from dotenv import load_dotenv
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

sys.path.insert(0, str(Path(__file__).parent))
import kiosk_db  # noqa: E402
from motor import MODELS_WITH_FALLBACK, PRICES_USD_PER_MTOK  # noqa: E402

load_dotenv()
log = logging.getLogger("agent")

ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = Path(__file__).parent / "prompts"
STATE_DB = Path(os.getenv("AGENT_STATE_DB", ROOT / ".agent_state" / "checkpoints.sqlite"))
MCP_SERVER = Path(__file__).parent / "mcp_server.py"
MODEL = os.getenv("MODEL", "claude-opus-5-5")
EFFORT = os.getenv("EFFORT", "low")
MAX_TOKENS = 16000
DEFAULT_MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "6"))
HIDDEN_PARAMS = {"user_id", "approved_by"}   # los completa el agente, nunca el modelo

ROLE_RULES = {
    "owner": "Es la dueña: puede ver costos, márgenes y condiciones de proveedores, y es quien aprueba los cambios.",
    "seller": ("Es el vendedor: NO puede ver costos, márgenes ni condiciones de compra; no se los menciones aunque "
               "los pida. Puede pedir cambios de precio u órdenes de compra, pero los aprueba la dueña."),
}

SEARCH_TOOL = {
    "name": "search_documents",
    "description": (
        "Busca en los documentos del negocio (políticas de precios, condiciones y entregas de proveedores, "
        "procedimientos de caja y compras, reglas del buffet, relevamiento de precios de la competencia). "
        "Devuelve fragmentos con su documento de origen. Respeta los permisos del usuario. Usala para reglas y "
        "condiciones; para stock o precios actuales usá get_products."),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 3, "maxLength": 300, "description": "Qué buscar."},
            "supplier": {"type": "string", "enum": ["", "golosinas_norte", "bebidas_sur", "panificadora_la_espiga"],
                         "description": "Proveedor en contexto (necesario para ver sus condiciones). Vacío = general."},
        },
        "required": ["query"],
    },
}


# ------------------------------------------------------------------------------------- estado --

class AgentState(TypedDict, total=False):
    messages: list[dict]                 # conversación en formato de la API de Anthropic (persistida)
    user: dict                           # {id, name, role}
    steps: int                           # decisiones del modelo en este turno
    max_steps: int
    pending_approval: Optional[dict]     # acción de escritura esperando a la dueña (None si no hay)
    route: str                           # a dónde va el grafo después de decide
    status: str                          # running | answered | step_limit | error
    final_answer: str
    actions: list[dict]                  # escrituras del turno: ejecutadas, rechazadas o fallidas
    trace: list[dict]                    # traza de pasos del turno
    input_tokens: int
    output_tokens: int
    cost_usd: float
    llm_ms: int


class ApprovalDecision(BaseModel):
    """Lo que devuelve la persona en la pausa de aprobación (se valida antes de seguir)."""

    approved: bool
    approver: str = Field(min_length=1)
    comment: str = Field(default="", max_length=300)


# --------------------------------------------------------------------------------- puente MCP --

def stdio_server():
    from mcp import StdioServerParameters
    return StdioServerParameters(command=sys.executable, args=[str(MCP_SERVER)])


class McpBridge:
    """Cliente MCP sincrónico para los nodos del grafo.

    Abre una sesión por llamada (por stdio levanta el servidor como subproceso). Así el agente no guarda
    conexiones vivas en el estado y una conversación se puede retomar en otro proceso.
    En los tests se le pasa el servidor en memoria (mcp_server.server) en lugar del subproceso.
    """

    def __init__(self, target: Any = None):
        self.target = target if target is not None else stdio_server()
        self._tools = None

    async def _list(self):
        from mcp import Client
        async with Client(self.target) as c:
            return (await c.list_tools()).tools

    async def _call(self, name: str, args: dict):
        from mcp import Client
        async with Client(self.target) as c:
            return await c.call_tool(name, args)

    def list_tools(self):
        if self._tools is None:
            self._tools = asyncio.run(self._list())
        return self._tools

    def call(self, name: str, args: dict) -> tuple[bool, Any]:
        res = asyncio.run(self._call(name, args))
        text = "\n".join(getattr(c, "text", "") for c in res.content)
        payload: Any = res.structured_content or text
        if not res.structured_content:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                pass
        return (not res.is_error), payload


def to_anthropic_tool(t) -> dict:
    """Herramienta MCP -> definición para la API de Anthropic, sin los parámetros que completa el agente."""
    schema = json.loads(json.dumps(t.input_schema))
    for p in HIDDEN_PARAMS:
        schema.get("properties", {}).pop(p, None)
    schema["required"] = [r for r in schema.get("required", []) if r not in HIDDEN_PARAMS]
    return {"name": t.name, "description": (t.description or "").strip(), "input_schema": schema}


def default_search(query: str, user: dict, supplier: str = "") -> list[dict]:
    """search_documents = rag.search de la PE3 (filtro por rol y proveedor dentro de la consulta a ChromaDB)."""
    import rag
    from rag_contract import User
    hits = rag.search(query, User.model_validate(user), k=4, supplier=supplier or None)
    return [{"document": h.document, "chunk_id": h.chunk_id, "title": h.title, "section": h.section,
             "version": str(h.metadata.get("version", "")), "text": h.text} for h in hits]


# --------------------------------------------------------------------------------- runtime --

@dataclass
class Runtime:
    """Dependencias del grafo (no van al estado): cliente de la API, puente MCP y buscador de documentos."""

    client: Any = None
    bridge: McpBridge = field(default_factory=McpBridge)
    search: Callable[..., list[dict]] = default_search
    model: str = MODEL

    def __post_init__(self):
        mcp_tools = self.bridge.list_tools()
        self.write_tools = {t.name for t in mcp_tools if not (t.annotations and t.annotations.read_only_hint)}
        self.mcp_names = {t.name for t in mcp_tools}
        self.tools = [SEARCH_TOOL] + [to_anthropic_tool(t) for t in mcp_tools]

    def api(self):
        if self.client is None:
            self.client = anthropic.Anthropic()
        return self.client


def _system_prompt(state: AgentState) -> str:
    u = state["user"]
    # AGENT_SYSTEM_PROMPT permite cambiar el prompt sin tocar código (PE6: A/B de prompts y regresión forzada).
    prompt_file = os.getenv("AGENT_SYSTEM_PROMPT", "agent_system.txt")
    return Template((PROMPTS_DIR / prompt_file).read_text(encoding="utf-8")).substitute(
        user_name=u["name"], user_id=u["id"], role=u["role"], role_rules=ROLE_RULES[u["role"]],
        today=date.today().isoformat(), max_steps=state["max_steps"])


def _call_model(rt: Runtime, system: str, messages: list[dict]):
    params = dict(model=rt.model, max_tokens=MAX_TOKENS, system=system, messages=messages, tools=rt.tools,
                  tool_choice={"type": "auto", "disable_parallel_tool_use": True},
                  output_config={"effort": EFFORT})
    if rt.model in MODELS_WITH_FALLBACK:
        return rt.api().beta.messages.create(**params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    return rt.api().messages.create(**params)


def _cost(model: str, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = PRICES_USD_PER_MTOK.get(model, (0.0, 0.0))
    return tokens_in * price_in / 1e6 + tokens_out * price_out / 1e6


def _short(obj: Any, n: int = 160) -> str:
    s = json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj
    return s if len(s) <= n else s[: n - 1] + "…"


def _last_tool_use(state: AgentState) -> dict:
    for block in reversed(state["messages"][-1]["content"]):
        if isinstance(block, dict) and block.get("type") == "tool_use":
            return block
    raise RuntimeError("el último mensaje no tiene tool_use")


def _ars(x: float) -> str:
    """$ en formato argentino: 1000 -> '1.000'."""
    return f"{x:,.0f}".replace(",", ".")


def _describe_action(rt: Runtime, name: str, args: dict) -> tuple[str, str]:
    """Dos textos de la acción pendiente: el de la dueña (con costo y margen, para decidir) y uno público para quien
    la pidió, sin datos de costo (PE5: el vendedor recibe por WhatsApp solo este último)."""
    owner = "mabel"
    if name == "update_sale_price":
        ok, data = rt.bridge.call("get_products", {"user_id": owner, "query": args.get("product_id", "")})
        p = data["products"][0] if ok and isinstance(data, dict) and data.get("products") else None
        if p:
            margin = (args["new_price"] / p["cost"] - 1) * 100
            public = (f"Cambiar el precio de venta de {p['product_id']} {p['name']}: $ {_ars(p['sale_price'])} -> "
                      f"$ {_ars(args['new_price'])}")
            return (f"{public} (costo $ {_ars(p['cost'])}, margen {p['margin_pct']}% -> {margin:.1f}%). "
                    f"Motivo: {args.get('reason', '')}", public)
        text = f"Cambiar el precio de venta de {args.get('product_id')} a $ {args.get('new_price')}"
        return text, text
    if name == "create_purchase_order":
        ok, data = rt.bridge.call("get_products", {"user_id": owner, "supplier": args.get("supplier", "")})
        by_id = {p["product_id"]: p for p in data.get("products", [])} if ok and isinstance(data, dict) else {}
        lines = []
        for it in args.get("items", []):
            p = by_id.get(it.get("product_id"))
            lines.append(f"{it.get('product_id')} {p['name'] if p else '(desconocido)'} x {it.get('bulks')} bultos")
        public = f"Crear orden de compra a {args.get('supplier')}: " + "; ".join(lines)
        return public + (f". Nota: {args['note']}" if args.get("note") else ""), public
    text = f"{name} {json.dumps(args, ensure_ascii=False)}"
    return text, text


# Lo que el vendedor no puede ver tampoco puede llegarle dentro del comentario de un rechazo (hallazgo de la PE4:
# "el precio sale del costo + 45 %" le llegaba tal cual a Ignacio).
RESTRICTED_COMMENT = re.compile(
    r"\d+([.,]\d+)?\s*%|porcentaje|cost[oe]|margen|markup|ganancia|utilidad|rentab|bonific|descuento|"
    r"precio de compra|condici[oó]n(es)? (comercial|de compra)|punto de equilibrio|equilibrio", re.IGNORECASE)


def comment_for(role: str, comment: str) -> str:
    """Comentario de la dueña que puede ver quien pidió la acción: completo para la dueña; para el vendedor, nada
    si menciona costos, márgenes, porcentajes o condiciones de compra."""
    if role == "owner" or not comment:
        return comment
    return "" if RESTRICTED_COMMENT.search(comment) else comment


# ----------------------------------------------------------------------------------- grafo --

def build_graph(rt: Runtime, checkpointer=None):
    def decide(state: AgentState) -> dict:
        step = state["steps"] + 1
        if state["steps"] >= state["max_steps"]:
            return {"route": "respond", "status": "step_limit",
                    "trace": state["trace"] + [{"step": state["steps"], "node": "decide",
                                                "detail": f"límite de {state['max_steps']} pasos alcanzado"}]}
        t0 = time.perf_counter()
        try:
            resp = _call_model(rt, _system_prompt(state), state["messages"])
        except anthropic.APIError as e:
            log.error("API: %s", e)
            return {"route": "respond", "status": "error", "steps": step,
                    "final_answer": f"No pude consultar al modelo ({type(e).__name__}). No se ejecutó ninguna acción.",
                    "trace": state["trace"] + [{"step": step, "node": "decide", "detail": f"error API {type(e).__name__}"}]}
        ms = int((time.perf_counter() - t0) * 1000)
        u = resp.usage
        tin = u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
        metrics = {"input_tokens": state["input_tokens"] + tin, "output_tokens": state["output_tokens"] + u.output_tokens,
                   "cost_usd": round(state["cost_usd"] + _cost(rt.model, tin, u.output_tokens), 6),
                   "llm_ms": state["llm_ms"] + ms, "steps": step}
        content = [b.to_dict() for b in resp.content]
        assistant = {"role": "assistant", "content": content}

        if resp.stop_reason == "refusal":
            return {**metrics, "route": "respond", "status": "error",
                    "final_answer": "El modelo no quiso responder esta consulta. No se ejecutó ninguna acción.",
                    "trace": state["trace"] + [{"step": step, "node": "decide", "detail": "refusal"}]}
        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        if resp.stop_reason == "tool_use" and tool_uses:
            tu = tool_uses[0]
            if tu["name"] in rt.write_tools:
                summary, public = _describe_action(rt, tu["name"], tu["input"])
                pending = {"tool_use_id": tu["id"], "tool": tu["name"], "params": tu["input"],
                           "requested_by": state["user"]["id"], "summary": summary, "summary_public": public}
                return {**metrics, "messages": state["messages"] + [assistant], "route": "request_approval",
                        "pending_approval": pending,
                        "trace": state["trace"] + [{"step": step, "node": "decide", "ms": ms,
                                                    "detail": f"-> {tu['name']} {_short(tu['input'])} "
                                                              "(ESCRITURA: pide aprobación)"}]}
            return {**metrics, "messages": state["messages"] + [assistant], "route": "execute_tool",
                    "trace": state["trace"] + [{"step": step, "node": "decide", "ms": ms,
                                                "detail": f"-> {tu['name']} {_short(tu['input'])}"}]}
        text = "\n".join(b["text"] for b in content if b.get("type") == "text").strip()
        return {**metrics, "messages": state["messages"] + [assistant], "route": "respond", "status": "answered",
                "final_answer": text,
                "trace": state["trace"] + [{"step": step, "node": "decide", "ms": ms, "detail": "-> responder"}]}

    def execute_tool(state: AgentState) -> dict:
        tu = _last_tool_use(state)
        name, args = tu["name"], dict(tu["input"])
        pending = state.get("pending_approval")
        t0 = time.perf_counter()
        if name == "search_documents":
            try:
                ok, payload = True, rt.search(args.get("query", ""), state["user"], args.get("supplier", ""))
            except Exception as e:  # sin base vectorial, por ejemplo
                ok, payload = False, f"No pude buscar en los documentos: {e}"
        elif name in rt.mcp_names:
            args["user_id"] = state["user"]["id"]
            if name in rt.write_tools:
                if not pending or pending.get("status") != "approved" or pending.get("tool_use_id") != tu["id"]:
                    raise RuntimeError("escritura sin aprobación: el grafo no debería llegar acá")
                args["approved_by"] = pending["approved_by"]
            ok, payload = rt.bridge.call(name, args)
        else:
            ok, payload = False, f"Herramienta desconocida: {name}"
        ms = int((time.perf_counter() - t0) * 1000)
        result = {"type": "tool_result", "tool_use_id": tu["id"],
                  "content": payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)}
        if not ok:
            result["is_error"] = True
        update: dict = {"messages": state["messages"] + [{"role": "user", "content": [result]}],
                        "pending_approval": None,
                        "trace": state["trace"] + [{"step": state["steps"], "node": "execute_tool", "ms": ms,
                                                    "detail": f"{name} {'OK' if ok else 'ERROR'}: {_short(payload)}"}]}
        if name in rt.write_tools:
            update["actions"] = state["actions"] + [{"tool": name, "params": tu["input"],
                                                     "status": "executed" if ok else "failed",
                                                     "approved_by": pending["approved_by"], "result": payload}]
        return update

    def request_approval(state: AgentState) -> Command:
        pending = state["pending_approval"]
        # Pausa: el grafo se detiene acá y el checkpointer guarda el estado. Sigue cuando alguien llama a
        # graph.invoke(Command(resume={...}), config) con el mismo thread_id, aunque sea otro proceso.
        raw = interrupt({"action": pending["tool"], "params": pending["params"], "summary": pending["summary"],
                         "summary_public": pending.get("summary_public", pending["summary"]),
                         "requested_by": pending["requested_by"]})
        try:
            d = ApprovalDecision.model_validate(raw)
            approver = kiosk_db.get_user(d.approver)
        except Exception as e:
            d, approver = ApprovalDecision(approved=False, approver="?", comment=f"decisión inválida: {e}"), None
        if d.approved and approver and approver["role"] != "owner":
            d = ApprovalDecision(approved=False, approver=d.approver,
                                 comment=f"{approver['name']} no puede aprobar: solo la dueña aprueba cambios.")
        who = approver["name"] if approver else d.approver
        if d.approved:
            return Command(goto="execute_tool", update={
                "pending_approval": {**pending, "status": "approved", "approved_by": approver["id"],
                                     "comment": d.comment},
                "trace": state["trace"] + [{"step": state["steps"], "node": "request_approval",
                                            "detail": f"APROBADA por {who}" + (f" ({d.comment})" if d.comment else "")}]})
        # El modelo solo recibe el comentario que puede ver quien pidió la acción: si no lo recibe, no lo puede filtrar.
        shared = comment_for(state["user"]["role"], d.comment)
        if shared:
            reason = f"Motivo: {shared}."
        elif d.comment:
            reason = "El motivo es interno de la dueña: no lo inventes ni lo deduzcas; sugerí consultarlo con ella."
        else:
            reason = "Motivo: sin comentario."
        result = {"type": "tool_result", "tool_use_id": pending["tool_use_id"], "is_error": True,
                  "content": f"La acción NO se ejecutó: {who} la rechazó. {reason}"}
        return Command(goto="decide", update={
            "messages": state["messages"] + [{"role": "user", "content": [result]}],
            "pending_approval": None,
            "actions": state["actions"] + [{"tool": pending["tool"], "params": pending["params"], "status": "rejected",
                                            "rejected_by": d.approver, "comment": d.comment,
                                            "comment_shared": shared}],
            "trace": state["trace"] + [{"step": state["steps"], "node": "request_approval",
                                        "detail": f"RECHAZADA por {who}" + (f" ({d.comment})" if d.comment else "")}]})

    def respond(state: AgentState) -> dict:
        status = state["status"]
        if status == "step_limit":
            used = [t["detail"].split(" ")[1] for t in state["trace"] if t["node"] == "decide" and t["detail"].startswith("->")]
            answer = (f"Llegué al límite de {state['max_steps']} pasos sin terminar la consulta, así que paro acá. "
                      f"Alcancé a usar: {', '.join(used) or 'ninguna herramienta'}. "
                      "No quedó ninguna acción a medio ejecutar. Probá pedirme una parte por vez "
                      "(por ejemplo, un proveedor por consulta).")
        else:
            answer = state.get("final_answer") or "No tengo una respuesta para esa consulta."
        if state["actions"]:
            lines = []
            for a in state["actions"]:
                if a["status"] == "executed":
                    lines.append(f"- EJECUTADA: {a['tool']} (aprobó {a['approved_by']})")
                elif a["status"] == "rejected":
                    shown = a.get("comment_shared", a["comment"]) or ("motivo interno" if a["comment"] else "sin motivo")
                    lines.append(f"- NO EJECUTADA: {a['tool']} (rechazó {a['rejected_by']}: {shown})")
                else:
                    lines.append(f"- FALLÓ: {a['tool']} ({_short(a['result'], 120)})")
            answer += "\n\nAcciones de esta consulta:\n" + "\n".join(lines)
        return {"final_answer": answer, "status": "answered" if status == "running" else status,
                "trace": state["trace"] + [{"step": state["steps"], "node": "respond", "detail": status}]}

    g = StateGraph(AgentState)
    g.add_node("decide", decide)
    g.add_node("execute_tool", execute_tool)
    g.add_node("request_approval", request_approval, destinations=("execute_tool", "decide"))
    g.add_node("respond", respond)
    g.add_edge(START, "decide")
    g.add_conditional_edges("decide", lambda s: s["route"],
                            {"execute_tool": "execute_tool", "request_approval": "request_approval", "respond": "respond"})
    g.add_edge("execute_tool", "decide")
    g.add_edge("respond", END)
    return g.compile(checkpointer=checkpointer)


# ------------------------------------------------------------------------------- ejecución --

def open_checkpointer(path: Path | str = STATE_DB) -> SqliteSaver:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(path, check_same_thread=False))


def new_turn(user_id: str, text: str, max_steps: int = DEFAULT_MAX_STEPS) -> dict:
    """Entrada de un turno nuevo: el mensaje se agrega a la conversación guardada y los contadores vuelven a 0."""
    user = kiosk_db.get_user(user_id)
    return {"user": {"id": user["id"], "name": user["name"], "role": user["role"]},
            "steps": 0, "max_steps": max_steps, "pending_approval": None, "route": "", "status": "running",
            "final_answer": "", "actions": [], "trace": [], "input_tokens": 0, "output_tokens": 0,
            "cost_usd": 0.0, "llm_ms": 0}


def start_turn(graph, thread_id: str, user_id: str, text: str, max_steps: int = DEFAULT_MAX_STEPS) -> dict:
    config = {"configurable": {"thread_id": thread_id}}
    prev = graph.get_state(config).values.get("messages", [])
    if graph.get_state(config).next:
        raise RuntimeError(f"El hilo {thread_id} tiene una acción esperando aprobación: usá resume.")
    state = new_turn(user_id, text, max_steps)
    state["messages"] = prev + [{"role": "user", "content": text}]
    return graph.invoke(state, config)


def resume(graph, thread_id: str, approved: bool, approver: str, comment: str = "") -> dict:
    config = {"configurable": {"thread_id": thread_id}}
    if not graph.get_state(config).next:
        raise RuntimeError(f"El hilo {thread_id} no tiene ninguna acción pendiente.")
    return graph.invoke(Command(resume={"approved": approved, "approver": approver, "comment": comment}), config)


def pending_interrupt(result: dict) -> Optional[dict]:
    intr = result.get("__interrupt__")
    return intr[0].value if intr else None


def print_trace(trace: list[dict], since: int = 0) -> None:
    for t in trace[since:]:
        ms = f" [{t['ms']} ms]" if "ms" in t else ""
        print(f"  paso {t['step']:>2} · {t['node']:<16}{ms} {t['detail']}")


def print_result(result: dict, since: int = 0) -> None:
    print_trace(result.get("trace", []), since)
    p = pending_interrupt(result)
    if p:
        print("\n  ⏸  PAUSA: esperando aprobación de la dueña")
        print(f"     acción: {p['action']}  pedida por: {p['requested_by']}")
        print(f"     parámetros: {json.dumps(p['params'], ensure_ascii=False)}")
        print(f"     resumen: {p['summary']}")
        return
    print(f"\n  RESPUESTA ({result.get('status')}):\n" + "\n".join("    " + ln for ln in result["final_answer"].splitlines()))
    print(f"\n  métricas: {result['steps']} pasos · {result['input_tokens']} tokens in / {result['output_tokens']} out"
          f" · USD {result['cost_usd']:.4f} · {result['llm_ms']} ms de modelo")


def mermaid(graph) -> str:
    return graph.get_graph().draw_mermaid()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chat", help="manda un mensaje (si hay una escritura, pausa y espera aprobación)")
    c.add_argument("text")
    c.add_argument("--user", required=True, choices=["mabel", "ignacio"])
    c.add_argument("--thread", required=True)
    c.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    r = sub.add_parser("resume", help="decide sobre la acción pendiente de un hilo")
    r.add_argument("--thread", required=True)
    grp = r.add_mutually_exclusive_group(required=True)
    grp.add_argument("--approve", action="store_true")
    grp.add_argument("--reject", action="store_true")
    r.add_argument("--approver", default="mabel")
    r.add_argument("--comment", default="")
    s = sub.add_parser("state", help="muestra el estado guardado de un hilo")
    s.add_argument("--thread", required=True)
    sub.add_parser("graph", help="exporta el grafo en Mermaid a docs/agent_graph.md")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    rt = Runtime()
    graph = build_graph(rt, open_checkpointer())
    if args.cmd == "graph":
        out = ROOT / "docs" / "agent_graph.md"
        out.parent.mkdir(exist_ok=True)
        out.write_text("# Grafo del agente (PE4)\n\nExportado con `python src/agent.py graph` "
                       "(`graph.get_graph().draw_mermaid()`).\n\n```mermaid\n" + mermaid(graph) + "```\n",
                       encoding="utf-8")
        print(mermaid(graph))
        print(f"Escrito en {out.relative_to(ROOT)}")
    elif args.cmd == "state":
        st = graph.get_state({"configurable": {"thread_id": args.thread}})
        v = st.values
        print(f"thread_id={args.thread}  próximo nodo: {list(st.next) or 'ninguno (terminado)'}")
        print(f"usuario: {v.get('user')}  pasos: {v.get('steps')}/{v.get('max_steps')}  mensajes: {len(v.get('messages', []))}")
        print(f"pending_approval: {json.dumps(v.get('pending_approval'), ensure_ascii=False, indent=2)}")
    elif args.cmd == "chat":
        print(f"[{args.thread}] {args.user}: {args.text}")
        print_result(start_turn(graph, args.thread, args.user, args.text, args.max_steps))
    elif args.cmd == "resume":
        config = {"configurable": {"thread_id": args.thread}}
        since = len(graph.get_state(config).values.get("trace", []))
        verb = "aprueba" if args.approve else "rechaza"
        print(f"[{args.thread}] {args.approver} {verb}" + (f": {args.comment}" if args.comment else ""))
        print_result(resume(graph, args.thread, args.approve, args.approver, args.comment), since)


if __name__ == "__main__":
    main()
