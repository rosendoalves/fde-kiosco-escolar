"""Pruebas sin API key: un cliente falso simula las respuestas del modelo.

    python -m unittest discover tests
"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import motor  # noqa: E402
from list_reader import list_content_blocks, load_catalog  # noqa: E402
from contract import EngineInput  # noqa: E402

CATALOG = load_catalog(ROOT / "data/sample/catalog.csv")
XLSX = ROOT / "data/sample/lists/golosinas_norte_2026-11.xlsx"


def fake_response(text: str):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=2000, output_tokens=300,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0),
        _request_id="req_fake",
    )


class FakeClient:
    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = 0
        create = self._create
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))

    def _create(self, **kwargs):
        self.calls += 1
        return fake_response(self.texts.pop(0))


def data(**overrides):
    d = {"query": "Llegó la lista nueva", "supplier": "Golosinas del Norte",
         "list_format": "xlsx", "list_path": XLSX, "catalog": CATALOG}
    return d | overrides


def output(lines):
    return json.dumps({"status": "ok", "supplier": "Golosinas del Norte", "lines": lines,
                       "explanation": "Leí la lista y emparejé los productos con el catálogo.",
                       "requires_owner_approval": True})


LINES = [
    {"line": 1, "supplier_description": "ALF GUAYMALLEN NEGRO", "bulk_price": 380, "units_per_bulk": 1, "product_id": "P001", "confidence": 0.95},
    {"line": 2, "supplier_description": "ALF GUAYMALLEN BCO", "bulk_price": 350, "units_per_bulk": 1, "product_id": "P002", "confidence": 0.95},
    {"line": 3, "supplier_description": "ALFAJOR JORGITO CHOC", "bulk_price": 3900, "units_per_bulk": 6, "product_id": "P003", "confidence": 0.9},
    {"line": 10, "supplier_description": "MANTECOL 40G", "bulk_price": 900, "units_per_bulk": 1, "product_id": None, "confidence": 0.9},
]


class TestEngine(unittest.TestCase):
    def test_xlsx_is_sent_as_text(self):
        blocks = list_content_blocks(EngineInput.model_validate(data()))
        self.assertIn("ALF GUAYMALLEN NEGRO", blocks[0]["text"])

    def test_proposals_review_and_seller_view(self):
        r = motor.run(data(), client=FakeClient([output(LINES)]))
        self.assertTrue(r.ok)
        # P001 sube de 350 a 380 -> 380 x 1,45 = 551 -> 560; P002 no cambia; P003: 3900/6 = 650 -> 942,5 -> 950
        self.assertEqual({p.product_id: p.proposed_price for p in r.proposals}, {"P001": 560.0, "P003": 950.0})
        self.assertEqual([ln.line for ln in r.review], [10])
        self.assertNotIn("cost", json.dumps([s.model_dump() for s in r.seller_view]))

    def test_unknown_product_id_triggers_retry(self):
        bad = [dict(LINES[0], product_id="P999")]
        r = motor.run(data(), client=FakeClient([output(bad), output(LINES)]))
        self.assertTrue(r.ok)
        self.assertEqual(r.metrics.attempts, 2)

    def test_structured_error_after_two_failures(self):
        dup = [LINES[0], dict(LINES[1], product_id="P001")]
        client = FakeClient(["no es json", output(dup)])
        r = motor.run(data(), client=client)
        self.assertFalse(r.ok)
        self.assertEqual(r.error.kind, "output_validation")
        self.assertEqual(client.calls, 2)

    def test_invalid_input_skips_api(self):
        client = FakeClient([])
        r = motor.run(data(list_format="pdf"), client=client)  # extensión .xlsx con formato pdf
        self.assertEqual(r.error.kind, "input_validation")
        self.assertEqual(client.calls, 0)


if __name__ == "__main__":
    unittest.main()
