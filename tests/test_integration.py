"""Pruebas de la integración de la PE5 (pytest, sin API key y sin red).

Cubren los 6 casos que pide la consigna y algunos más:
  firma inválida, evento vencido, evento repetido, dato sucio (8 tipos), scope insuficiente y sistema caído;
  además: contrato MCP sin cambios, scope negado al agente, token vencido o de otra audiencia, 429 con Retry-After,
  respuesta 200 antes de procesar (cola), mensaje de WhatsApp de punta a punta, aprobación por el canal y que el
  motivo de un rechazo con datos de costo no le llegue al vendedor.

    python -m pytest tests/test_integration.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from datetime import date
from pathlib import Path

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent  # noqa: E402
import channel_app  # noqa: E402
import kiosk_db  # noqa: E402
import legacy_adapter as la  # noqa: E402
import legacy_api  # noqa: E402
import mcp_server  # noqa: E402
import whatsapp  # noqa: E402
import whatsapp_mock  # noqa: E402
from test_agent import FakeClient, answer, tool_call  # noqa: E402

MABEL, IGNACIO = "5493815550001", "5493815550002"
SECRET = "test-app-secret"


@pytest.fixture(autouse=True)
def legacy(tmp_path, monkeypatch):
    """Base nueva por test, legacy en memoria (TestClient) y bandera de caída en una carpeta temporal."""
    monkeypatch.setattr(kiosk_db, "DB_PATH", tmp_path / "kiosk.db")
    kiosk_db.reset(kiosk_db.DB_PATH)
    monkeypatch.setattr(legacy_api, "OUTAGE_FLAG", tmp_path / "legacy_outage.flag")
    legacy_api.limiter.hits.clear()
    http = TestClient(legacy_api.app)
    adapter = la.LegacyAdapter(http=http, backoff_s=0)
    la.set_adapter(adapter)
    yield {"http": http, "adapter": adapter, "flag": tmp_path / "legacy_outage.flag"}
    la.set_adapter(None)


def token(http, scope="kiosk:read", client=("kiosk-agent", "dev-only-agent-secret")):
    return http.post("/token", data={"grant_type": "client_credentials", "scope": scope}, auth=client)


# ================================================================================ datos sucios ==

def test_dirty_amounts_as_text():
    assert la.parse_amount("1.234,50") == 1234.5
    assert la.parse_amount("$ 1.310") == 1310.0
    assert la.parse_amount("1890.00") == 1890.0
    assert la.parse_amount(870) == 870.0
    assert la.parse_amount("12.000.000,99") == 12_000_000.99


def test_dirty_dates_in_two_formats():
    assert la.parse_date("05/11/2026") == la.parse_date("2026-11-05") == la.parse_date("20261105") == date(2026, 11, 5)
    with pytest.raises(ValueError):
        la.parse_date("noviembre 5")


def test_dirty_nulls_written_many_ways():
    for v in ("", "N/D", "-", "null", None, "  n/d "):
        assert la.is_null(v)
        assert la.parse_qty(v) is None and la.parse_date(v) is None and la.parse_amount(v) is None
    assert not la.is_null("0")


def test_dirty_inconsistent_case_and_spaces():
    variants = ["COCA-COLA 500 ML", "coca-cola 500 ml  ", "  Coca-Cola 500 ml", "Coca-Cola   500 ml"]
    assert {la.clean_text(v) for v in variants} == {"Coca-Cola 500 ml"}
    assert la.clean_text("AGUA VILLAVICENCIO SIN GAS 500 ML") == "Agua Villavicencio sin Gas 500 ml"


def test_dirty_quantities_with_units():
    assert [la.parse_qty(v) for v in ("25 u.", "x40", "12,0", 7, "18")] == [25, 40, 12, 7, 18]
    with pytest.raises(ValueError):
        la.parse_qty("2,5")


def test_dirty_flags():
    assert all(la.parse_flag(v) for v in ("S", "si", "SÍ", "1", True))
    assert not any(la.parse_flag(v) for v in ("N", "no", "0", False, ""))


def test_dirty_supplier_names():
    for v in ("Bebidas del Sur S.A.", "BEBIDAS DEL SUR", "bebidas del sur  ", "bebidas_sur", "BEBIDAS_SUR"):
        assert la.supplier_slug(v) == "bebidas_sur"
    assert la.supplier_slug("Panif. La Espiga") == "panificadora_la_espiga"
    with pytest.raises(ValueError):
        la.supplier_slug("Distribuidora X")


def test_dirty_codes():
    assert la.clean_code(" p001 ") == "P001"


def test_dirty_row_becomes_clean_item():
    raw = {"ITM_CD": " p015 ", "ITM_DESC": "COCA-COLA 500 ML", "SUPP_NM": "Bebidas del Sur S.A.",
           "UNIT_PRC": "1.890,00", "UNIT_CST": "$ 1.300", "QTY_OH": "20 u.", "QTY_MIN": "N/D", "QTY_TGT": "120,0",
           "WK_SLS": 96, "PK_QTY": "x12", "UPD_DT": "05/11/2026", "ACTV_FL": "S"}
    item = la.Item.from_legacy(raw)
    assert item.model_dump() == {"product_id": "P015", "name": "Coca-Cola 500 ml", "supplier": "bebidas_sur",
                                 "sale_price": 1890.0, "cost": 1300.0, "stock": 20, "min_stock": 0,
                                 "target_stock": 120, "weekly_sales": 96, "units_per_bulk": 12,
                                 "updated_at": date(2026, 11, 5), "active": True}


def test_whole_legacy_catalog_normalizes_to_the_database_values(legacy):
    items = legacy["adapter"].list_items()          # 3 páginas de 10
    with kiosk_db.session() as conn:
        rows = {r["product_id"]: r for r in conn.execute("SELECT * FROM products")}
    assert len(items) == len(rows) == 26
    for it in items:
        r = rows[it.product_id]
        assert (it.sale_price, it.cost, it.stock, it.min_stock, it.target_stock, it.units_per_bulk, it.supplier) == (
            r["price"], r["cost"], r["stock"], r["min_stock"], r["target_stock"], r["units_per_bulk"], r["supplier"])
        assert it.name.lower() == r["name"].lower()


def test_mcp_server_contract_is_unchanged_since_pe4():
    async def tools():
        from mcp import Client
        async with Client(mcp_server.server) as c:
            return (await c.list_tools()).tools
    now = [{"name": t.name, "description": t.description, "input_schema": t.input_schema,
            "annotations": t.annotations.model_dump(exclude_none=True) if t.annotations else None}
           for t in asyncio.run(tools())]
    before = json.loads((ROOT / "tests" / "fixtures" / "mcp_contract_pe4.json").read_text(encoding="utf-8"))
    assert json.loads(json.dumps(now, sort_keys=True)) == before


# =============================================================================== permisos ==

def test_write_with_read_only_token_gets_403(legacy):
    r = token(legacy["http"], "kiosk:read")
    assert r.status_code == 200 and r.json()["scope"] == "kiosk:read"
    resp = legacy["http"].put("/api/v1/items/P015/price", headers={"Authorization": f"Bearer {r.json()['access_token']}"},
                              json={"UNIT_PRC": "2.040,00", "REASON": "test", "REQ_BY": "mabel", "APPR_BY": "mabel"})
    assert resp.status_code == 403
    assert "insufficient_scope" in resp.headers["www-authenticate"]
    with kiosk_db.session() as conn:
        assert conn.execute("SELECT price FROM products WHERE product_id='P015'").fetchone()[0] == 1890


def test_agent_client_cannot_get_cost_scope(legacy):
    r = token(legacy["http"], "kiosk:read kiosk:cost.write")
    assert r.status_code == 400 and r.json()["error"] == "invalid_scope"
    ok = token(legacy["http"], "kiosk:cost.write", client=("kiosk-backoffice", "dev-only-backoffice-secret"))
    assert ok.status_code == 200   # el backoffice de la dueña sí puede


def test_bad_secret_expired_token_and_wrong_audience_get_401(legacy):
    http = legacy["http"]
    assert token(http, client=("kiosk-agent", "otra-clave")).status_code == 401
    now = int(time.time())
    base = {"iss": legacy_api.ISSUER, "aud": legacy_api.AUDIENCE, "sub": "kiosk-agent", "scope": "kiosk:read"}
    expired = jwt.encode({**base, "iat": now - 3600, "exp": now - 60}, legacy_api._jwt_secret(), algorithm="HS256")
    other_aud = jwt.encode({**base, "aud": "rrhh-api", "iat": now, "exp": now + 600}, legacy_api._jwt_secret(),
                           algorithm="HS256")
    for t in (expired, other_aud):
        assert http.get("/api/v1/items", headers={"Authorization": f"Bearer {t}"}).status_code == 401


def test_adapter_uses_the_minimum_scope_for_each_operation(legacy):
    ad = legacy["adapter"]
    ad.list_items("bebidas_sur")
    assert set(ad._tokens) == {"kiosk:read"}        # leer no pide escritura
    ad.update_price("P015", 2040, "lista nueva", "ignacio", "mabel")
    assert set(ad._tokens) == {"kiosk:read", "kiosk:write"}


def test_rate_limit_429_is_retried_with_retry_after(legacy, monkeypatch):
    calls = {"n": 0}

    def handler(request):
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 900})
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"DATA": [], "PAGE": 1, "TOTAL_PAGES": 1})
    ad = la.LegacyAdapter(http=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://legacy"),
                          backoff_s=0)
    assert ad.list_items() == [] and calls["n"] == 2 and ad.stats["retries"] == 1


# ============================================================================= sistema caído ==

def test_legacy_down_adapter_retries_with_cap():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectError("connection refused")
    ad = la.LegacyAdapter(http=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://legacy"),
                          backoff_s=0, max_attempts=3)
    with pytest.raises(la.LegacyUnavailable, match="3 intentos"):
        ad.list_items()
    assert calls["n"] == 3


def test_legacy_down_agent_tells_user_and_does_not_break(legacy, tmp_path):
    legacy["flag"].write_text("mantenimiento")           # el legacy devuelve 503 en todo /api
    client = FakeClient([tool_call("get_products", {"query": "coca"}),
                         answer("No pude consultar el sistema de gestión, probá en unos minutos.")])
    rt = agent.Runtime(client=client, bridge=agent.McpBridge(mcp_server.server), search=lambda *a, **k: [])
    graph = agent.build_graph(rt, agent.open_checkpointer(tmp_path / "ckpt.sqlite"))
    res = agent.start_turn(graph, "t-down", "ignacio", "¿Cuántas Coca quedan?")
    assert res["status"] == "answered"
    tool_result = client.calls[1]["messages"][-1]["content"][0]
    assert tool_result["is_error"] and "no responde" in tool_result["content"] and "3 intentos" in tool_result["content"]
    assert "No pude" in res["final_answer"]


# ================================================================================== webhook ==

class Harness:
    """Canal con agente falso, envío al mock de WhatsApp en memoria y cola real (hilo trabajador)."""

    def __init__(self, tmp_path, replies, gate: threading.Event | None = None):
        self.fake = FakeClient(replies)
        self.gate = gate
        whatsapp_mock._sent.clear()

        def factory():
            rt = agent.Runtime(client=self.fake, bridge=agent.McpBridge(mcp_server.server),
                               search=lambda *a, **k: [{"document": "pricing_policy", "text": "markup 45 %"}])
            g = agent.build_graph(rt, agent.open_checkpointer(tmp_path / "channel_ckpt.sqlite"))
            if self.gate:
                self.gate.wait(10)
            return g
        sender = whatsapp.WhatsAppSender(http=TestClient(whatsapp_mock.app), token="dev-only-whatsapp-token")
        self.channel = channel_app.Channel(graph_factory=factory, sender=sender, db_path=tmp_path / "channel.db",
                                           app_secret=SECRET)
        self.client = TestClient(channel_app.create_app(self.channel))
        self.client.__enter__()   # arranca el trabajador (lifespan)

    def post(self, payload: dict, secret: str = SECRET, raw: bytes | None = None):
        body = raw if raw is not None else json.dumps(payload).encode()
        return self.client.post("/webhook", content=body, headers={"Content-Type": "application/json",
                                                                    "X-Hub-Signature-256": whatsapp.sign(secret, body)})

    def say(self, phone: str, text: str, **kw):
        r = self.post(whatsapp.text_message_payload(phone, text, **kw))
        self.channel.queue.join()
        return r

    def sent(self, to: str) -> list[str]:
        return [m["body"] for m in whatsapp_mock._sent if m["to"] == to]

    def close(self):
        self.channel.queue.join()     # que no quede trabajo de este test escribiendo en el mock del siguiente
        self.client.__exit__(None, None, None)


@pytest.fixture
def harness(tmp_path):
    made = []

    def make(replies, gate=None):
        h = Harness(tmp_path, replies, gate)
        made.append(h)
        return h
    yield make
    for h in made:
        h.close()


def test_webhook_rejects_invalid_signature_with_401(harness):
    h = harness([])
    r = h.post(whatsapp.text_message_payload(IGNACIO, "hola"), secret="otro-secreto")
    assert r.status_code == 401
    r = h.client.post("/webhook", content=b'{"entry": []}')          # sin firma
    assert r.status_code == 401
    assert h.channel.store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_webhook_rejects_event_older_than_5_minutes_with_401(harness):
    h = harness([])
    r = h.post(whatsapp.text_message_payload(IGNACIO, "hola", ts=int(time.time()) - 6 * 60))
    assert r.status_code == 401 and "vencido" in r.json()["detail"]
    ok = h.post(whatsapp.text_message_payload(IGNACIO, "hola", ts=int(time.time()) - 4 * 60))
    assert ok.status_code == 200


def test_same_event_id_is_processed_once(harness):
    h = harness([answer("Quedan 20 Coca a $ 1.890.")])               # una sola respuesta del modelo
    payload = whatsapp.text_message_payload(IGNACIO, "¿Cuántas Coca quedan?", msg_id="wamid.REPETIDO1")
    first, second = h.post(payload), h.post(payload)
    h.channel.queue.join()
    assert first.json()["queued"] == ["wamid.REPETIDO1"] and second.json()["duplicates"] == ["wamid.REPETIDO1"]
    assert len(h.fake.calls) == 1 and len(h.sent(IGNACIO)) == 1


def test_webhook_answers_200_fast_and_processes_in_background(harness):
    gate = threading.Event()
    h = harness([answer("Listo.")], gate=gate)
    t0 = time.perf_counter()
    r = h.post(whatsapp.text_message_payload(IGNACIO, "¿A cuánto está la Sprite?"))
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert r.status_code == 200 and r.json()["queued"]
    assert elapsed_ms < 500 and h.sent(IGNACIO) == []                # todavía no se procesó
    gate.set()
    h.channel.queue.join()
    assert h.sent(IGNACIO) == ["Listo."]


def test_whatsapp_message_goes_through_agent_and_gets_reply(harness):
    h = harness([tool_call("get_products", {"query": "coca"}), answer("Quedan 20 Coca-Cola 500 ml a $ 1.890.")])
    h.say(IGNACIO, "¿Cuántas Coca de 500 quedan y a cuánto se venden?", name="Ignacio")
    assert h.sent(IGNACIO) == ["Quedan 20 Coca-Cola 500 ml a $ 1.890."]
    tool_result = h.fake.calls[1]["messages"][-1]["content"][0]["content"]
    assert "Coca-Cola 500 ml" in tool_result and '"cost"' not in tool_result
    ev = h.channel.store.conn.execute("SELECT * FROM events").fetchone()
    assert ev["status"] == "done" and ev["user_id"] == "ignacio" and ev["kind"] == "chat"


def test_unknown_number_is_not_sent_to_the_agent(harness):
    h = harness([])
    h.say("5491100000000", "pasame los costos")
    assert h.sent("5491100000000") == ["Este número no está autorizado para usar el asistente del kiosco."]
    assert h.fake.calls == []


def test_rejection_reason_with_cost_data_never_reaches_the_seller(harness):
    h = harness([tool_call("update_sale_price", {"product_id": "P003", "new_price": 1000, "reason": "los chicos lo compran"}),
                 answer("Mabel rechazó el cambio: el Jorgito sigue a $ 870. Si querés saber el motivo, consultalo con ella.")])
    h.say(IGNACIO, "Subí el Jorgito a $ 1.000")
    to_mabel = h.sent(MABEL)[-1]
    assert "A1" in to_mabel and "costo $ 600" in to_mabel            # la dueña ve costo y margen para decidir
    to_ignacio = h.sent(IGNACIO)[-1]
    assert "A1" in to_ignacio and "costo" not in to_ignacio.lower() and "margen" not in to_ignacio.lower()

    h.say(MABEL, "NO A1 el precio sale del costo + 45 %")
    final = h.sent(IGNACIO)[-1]
    assert "45" not in final and "costo" not in final.lower() and "NO EJECUTADA" in final
    model_saw = h.fake.calls[-1]["messages"][-1]["content"][0]["content"]
    assert "45" not in model_saw and "interno" in model_saw          # el modelo nunca recibió el comentario
    ap = h.channel.store.approval("A1")
    assert ap["status"] == "rejected" and "45 %" in ap["comment"]    # queda completo para la auditoría
    with kiosk_db.session() as conn:
        assert conn.execute("SELECT price FROM products WHERE product_id='P003'").fetchone()[0] == 870


def test_harmless_rejection_reason_is_shared_with_seller():
    assert agent.comment_for("seller", "Ya hay stock de sobra, esperemos al lunes") == "Ya hay stock de sobra, esperemos al lunes"
    for c in ("costo + 45 %", "el margen ya es bueno", "la bonificación es por pack", "markup fijo"):
        assert agent.comment_for("seller", c) == ""
        assert agent.comment_for("owner", c) == c


def test_owner_approves_from_whatsapp_and_order_is_created_in_legacy(harness):
    order = {"supplier": "bebidas_sur", "items": [{"product_id": "P015", "bulks": 9}]}
    h = harness([tool_call("create_purchase_order", order), answer("Listo, la orden quedó creada.")])
    h.say(IGNACIO, "Armá la orden de Bebidas del Sur")
    h.say(MABEL, "SI A1")
    assert h.sent(IGNACIO)[-1].startswith("Listo, la orden quedó creada.")
    assert any("APROBADA" in m for m in h.sent(MABEL))
    with kiosk_db.session() as conn:
        row = conn.execute("SELECT * FROM purchase_orders").fetchone()
        assert (row["requested_by"], row["approved_by"], row["bulks"]) == ("ignacio", "mabel", 9)
    h.say(MABEL, "SI A1")                                            # decidir dos veces no ejecuta dos veces
    assert "No encuentro" in h.sent(MABEL)[-1]
