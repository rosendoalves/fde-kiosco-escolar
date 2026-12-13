"""Pruebas offline del agente (PE4): un cliente falso hace de modelo, el servidor MCP corre en memoria y la base
SQLite y el checkpointer van a una carpeta temporal. Desde la PE5 el servidor MCP pasa por la API legacy (FastAPI en
memoria) y el adaptador. No hace falta API key.

    python -m unittest tests.test_agent -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import agent  # noqa: E402
import kiosk_db  # noqa: E402
import legacy_adapter  # noqa: E402
import legacy_api  # noqa: E402
import mcp_server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class Block(dict):
    def to_dict(self):
        return dict(self)


def tool_call(name: str, args: dict, i: int = 1):
    return SimpleNamespace(stop_reason="tool_use", content=[Block(type="tool_use", id=f"toolu_{i}", name=name, input=args)],
                           usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_creation_input_tokens=0,
                                                 cache_read_input_tokens=0))


def answer(text: str):
    return SimpleNamespace(stop_reason="end_turn", content=[Block(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=100, output_tokens=30, cache_creation_input_tokens=0,
                                                 cache_read_input_tokens=0))


class FakeClient:
    """Devuelve las respuestas en orden y guarda lo que recibió el modelo en cada llamada."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if not self.replies:
            raise AssertionError("el agente llamó al modelo más veces de lo esperado")
        r = self.replies.pop(0)
        return r(kw) if callable(r) else r


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        kiosk_db.DB_PATH = Path(self.tmp.name) / "kiosk.db"
        kiosk_db.reset(kiosk_db.DB_PATH)
        # PE5: el servidor MCP llega a la base por la API legacy (en memoria, con OAuth2 y datos sucios)
        legacy_adapter.set_adapter(legacy_adapter.LegacyAdapter(http=TestClient(legacy_api.app), backoff_s=0))
        self.ckpt = agent.open_checkpointer(Path(self.tmp.name) / "ckpt.sqlite")

    def tearDown(self):
        legacy_adapter.set_adapter(None)
        self.ckpt.conn.close()
        self.tmp.cleanup()

    def make(self, replies, search=None):
        client = FakeClient(replies)
        rt = agent.Runtime(client=client, bridge=agent.McpBridge(mcp_server.server),
                           search=search or (lambda q, u, s="": [{"document": "pricing_policy", "text": "markup 45 %"}]))
        return agent.build_graph(rt, self.ckpt), client

    # ---------------------------------------------------------------------------------------------
    def test_tools_hide_agent_params_and_mark_writes(self):
        rt = agent.Runtime(client=FakeClient([]), bridge=agent.McpBridge(mcp_server.server))
        names = {t["name"] for t in rt.tools}
        self.assertEqual(names, {"search_documents", "get_products", "get_restock_suggestion",
                                 "update_sale_price", "create_purchase_order"})
        self.assertEqual(rt.write_tools, {"update_sale_price", "create_purchase_order"})
        for t in rt.tools:
            self.assertNotIn("user_id", t["input_schema"].get("properties", {}))
            self.assertNotIn("approved_by", t["input_schema"].get("properties", {}))

    def test_read_only_query_for_seller_hides_costs(self):
        graph, client = self.make([tool_call("get_products", {"query": "coca"}), answer("Quedan 20 Coca a $ 1.890.")])
        res = agent.start_turn(graph, "t-read", "ignacio", "¿Cuántas Coca quedan?")
        self.assertEqual(res["status"], "answered")
        self.assertEqual(res["steps"], 2)
        self.assertIsNone(agent.pending_interrupt(res))
        tool_result = client.calls[1]["messages"][-1]["content"][0]["content"]
        self.assertIn("Coca-Cola", tool_result)
        self.assertNotIn('"cost"', tool_result)
        self.assertNotIn('"margin_pct"', tool_result)

    def test_write_pauses_and_executes_when_owner_approves(self):
        order = {"supplier": "bebidas_sur", "items": [{"product_id": "P015", "bulks": 9}, {"product_id": "P020", "bulks": 4}]}
        graph, _ = self.make([tool_call("create_purchase_order", order), answer("Listo, orden creada.")])
        res = agent.start_turn(graph, "t-ok", "ignacio", "Armá el pedido de Bebidas del Sur")
        p = agent.pending_interrupt(res)
        self.assertEqual(p["action"], "create_purchase_order")
        self.assertIn("Coca-Cola 500 ml x 9 bultos", p["summary"])
        with kiosk_db.session() as conn:   # todavía no se escribió nada
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0], 0)
        res = agent.resume(graph, "t-ok", True, "mabel", "ok")
        self.assertEqual(res["actions"][0]["status"], "executed")
        self.assertIn("EJECUTADA: create_purchase_order", res["final_answer"])
        with kiosk_db.session() as conn:
            row = conn.execute("SELECT * FROM purchase_orders").fetchone()
            self.assertEqual((row["requested_by"], row["approved_by"], row["bulks"]), ("ignacio", "mabel", 13))

    def test_rejected_write_is_not_executed_and_user_is_told(self):
        graph, client = self.make([tool_call("update_sale_price", {"product_id": "P003", "new_price": 1000,
                                                                     "reason": "los chicos igual lo compran"}),
                                   answer("Mabel rechazó el cambio, el precio sigue en $ 870.")])
        agent.start_turn(graph, "t-no", "ignacio", "Subí el Jorgito a 1000")
        res = agent.resume(graph, "t-no", False, "mabel", "el markup es 45 %")
        self.assertEqual(res["actions"][0]["status"], "rejected")
        self.assertIn("NO EJECUTADA", res["final_answer"])
        last = client.calls[-1]["messages"][-1]["content"][0]
        self.assertTrue(last["is_error"])
        self.assertIn("NO se ejecutó", last["content"])
        with kiosk_db.session() as conn:
            self.assertEqual(conn.execute("SELECT price FROM products WHERE product_id='P003'").fetchone()[0], 870)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM price_changes").fetchone()[0], 0)

    def test_seller_cannot_approve(self):
        graph, _ = self.make([tool_call("update_sale_price", {"product_id": "P003", "new_price": 950, "reason": "lista nueva"}),
                              answer("No se aplicó.")])
        agent.start_turn(graph, "t-self", "ignacio", "Poné el Jorgito a 950")
        res = agent.resume(graph, "t-self", True, "ignacio")
        self.assertEqual(res["actions"][0]["status"], "rejected")
        with kiosk_db.session() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM price_changes").fetchone()[0], 0)

    def test_step_limit_ends_with_clear_message(self):
        replies = [tool_call("get_restock_suggestion", {"supplier": "golosinas_norte"}, i) for i in range(1, 4)]
        graph, client = self.make(replies)
        res = agent.start_turn(graph, "t-limit", "mabel", "Revisá todo", max_steps=3)
        self.assertEqual(res["status"], "step_limit")
        self.assertEqual(len(client.calls), 3)
        self.assertIn("límite de 3 pasos", res["final_answer"])

    def test_paused_conversation_resumes_from_new_graph_with_same_thread_id(self):
        graph, _ = self.make([tool_call("update_sale_price", {"product_id": "P015", "new_price": 2040, "reason": "lista nov"})])
        agent.start_turn(graph, "t-persist", "mabel", "Actualizá la Coca a 2040")
        # "otro proceso": runtime y grafo nuevos, mismo archivo de checkpoints y mismo thread_id
        graph2, _ = self.make([answer("Precio actualizado a $ 2.040.")])
        st = graph2.get_state({"configurable": {"thread_id": "t-persist"}})
        self.assertEqual(st.next, ("request_approval",))
        self.assertEqual(st.values["pending_approval"]["tool"], "update_sale_price")
        res = agent.resume(graph2, "t-persist", True, "mabel")
        self.assertEqual(res["actions"][0]["status"], "executed")
        with kiosk_db.session() as conn:
            self.assertEqual(conn.execute("SELECT price FROM products WHERE product_id='P015'").fetchone()[0], 2040)

    def test_server_rejects_write_without_approval(self):
        bridge = agent.McpBridge(mcp_server.server)
        ok, payload = bridge.call("update_sale_price", {"user_id": "mabel", "product_id": "P015", "new_price": 2000,
                                                        "reason": "sin aprobación"})
        self.assertFalse(ok)
        self.assertIn("aprobación", payload)
        ok, payload = bridge.call("update_sale_price", {"user_id": "mabel", "product_id": "P015", "new_price": 2000,
                                                        "reason": "aprobada por el vendedor", "approved_by": "ignacio"})
        self.assertFalse(ok)

    def test_mermaid_has_the_four_nodes(self):
        graph, _ = self.make([])
        m = agent.mermaid(graph)
        for node in ("decide", "execute_tool", "request_approval", "respond"):
            self.assertIn(node, m)


if __name__ == "__main__":
    unittest.main()
