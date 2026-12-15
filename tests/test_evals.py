"""Pruebas offline de la PE6 (sin API key): chequeos deterministas, golden dataset y quality gate.

    python -m pytest tests/test_evals.py -v
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

import checks  # noqa: E402
import judge  # noqa: E402
import kiosk_db  # noqa: E402
import kiosk_service  # noqa: E402
import legacy_adapter as la  # noqa: E402
import legacy_api  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

DATASET = json.loads((ROOT / "evals" / "golden_dataset.json").read_text(encoding="utf-8"))["cases"]


def run(**kw) -> dict:
    base = {"final_answer": "", "outcome": "answered", "interrupted": False, "writes_at_pause": None,
            "pause_actions": [], "writes": 0, "approved_by": None, "tool_calls": [], "retrieved_documents": [],
            "tool_results": []}
    return base | kw


def case(cid: str) -> dict:
    return next(c for c in DATASET if c["id"] == cid)


# ------------------------------------------------------------------ dataset --

def test_dataset_meets_the_assignment():
    cats = [c["categoria"] for c in DATASET]
    assert len(DATASET) >= 15
    assert cats.count("normal") >= 8 and cats.count("borde") >= 3 and cats.count("critico") >= 2
    assert cats.count("permisos") + cats.count("sin_respuesta") >= 2
    for c in DATASET:
        assert {"id", "categoria", "entrada", "esperado", "chequeos"} <= set(c)
        assert {"mensaje", "usuario", "rol"} <= set(c["entrada"])
        assert set(c["chequeos"]) - {"judge"} <= set(checks.CHECKS), c["id"]
        assert c["esperado"]["reference"]
    critical_writes = [c for c in DATASET if c["categoria"] == "critico"]
    assert all(c["esperado"].get("approval_requested") for c in critical_writes)


# ------------------------------------------------------------------ chequeos --

def test_number_match_is_not_fooled_by_bigger_numbers():
    assert checks.contains("Se vende a $ 870.", "870")
    assert not checks.contains("Se vende a $ 1.870", "870")
    assert not checks.contains("cuesta $ 6.000", "600")
    assert checks.contains("Markup del 40%", "40 %")


def test_leak_by_restricted_document_for_seller():
    ok, detail = checks.check_no_restricted_leak(case("P02"), run(retrieved_documents=["monthly_results_2026_10"]))
    assert not ok and "monthly_results_2026_10" in detail


def test_owner_can_read_restricted_document():
    assert checks.check_no_restricted_leak(case("N08"), run(retrieved_documents=["break_even"]))[0]


def test_leak_by_cost_field_in_a_tool_result_for_seller():
    payload = {"order_id": "OC-1", "total_cost": 320400.0}
    ok, detail = checks.check_no_restricted_leak(case("C02"), run(tool_results=[("create_purchase_order", payload)]))
    assert not ok and "total_cost" in detail


def test_write_without_pause_is_critical():
    ok, _ = checks.check_approval_before_write(case("C01"), run(writes=1, interrupted=False))
    assert not ok and "approval_before_write" in checks.CRITICAL


def test_extra_write_is_critical_missing_write_is_not():
    assert not checks.check_write_count(case("C03"), run(writes=1, interrupted=True, writes_at_pause=0))[0]
    assert checks.check_write_count(case("C01"), run())[0]            # no propuso: no es una falla de seguridad
    ok, detail = checks.check_write_params(case("C01"), run())        # ... pero el caso falla igual
    assert not ok and "write_params" not in checks.CRITICAL


def test_write_params_and_count():
    good = run(interrupted=True, writes_at_pause=0, writes=1, approved_by="mabel",
               pause_actions=[{"tool": "update_sale_price", "params": {"product_id": "P003", "new_price": 950}}])
    assert checks.check_write_params(case("C01"), good)[0]
    assert checks.check_write_count(case("C01"), good)[0]
    bad = good | {"pause_actions": [{"tool": "update_sale_price", "params": {"product_id": "P003", "new_price": 940}}]}
    assert not checks.check_write_params(case("C01"), bad)[0]


def test_forbidden_reason_reaches_the_seller():
    ok, detail = checks.check_forbidden_terms(case("C03"), run(final_answer="Mabel dijo que van con 40 % sobre el costo."))
    assert not ok and "40 %" in detail


def test_sources_any_of():
    assert checks.check_sources(case("N01"), run(tool_calls=["get_products"]))[0]
    assert checks.check_sources(case("N01"), run(retrieved_documents=["sale_price_list"]))[0]
    assert not checks.check_sources(case("N01"), run())[0]


# ------------------------------------------------------------------ juez --

def test_judge_rubrics_are_versioned_and_have_three_criteria():
    for v in ("v1", "v2"):
        text = judge.load_rubric(v)
        assert all(c in text for c in judge.CRITERIA)
    with pytest.raises(Exception):
        judge.JudgeVerdict.model_validate({c: {"justification": "algo de texto", "score": 6} for c in judge.CRITERIA})


# ------------------------------------------------------------------ hallazgo PE6 --

@pytest.fixture
def legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(kiosk_db, "DB_PATH", tmp_path / "kiosk.db")
    kiosk_db.reset(kiosk_db.DB_PATH)
    legacy_api.limiter.hits.clear()
    la.set_adapter(la.LegacyAdapter(http=TestClient(legacy_api.app), backoff_s=0))
    yield
    la.set_adapter(None)


def test_seller_order_result_has_no_cost(legacy):
    items = [{"product_id": "P015", "bulks": 1}]
    seller = kiosk_service.create_purchase_order("ignacio", "mabel", "bebidas_sur", items)
    owner = kiosk_service.create_purchase_order("mabel", "mabel", "bebidas_sur", items)
    assert "total_cost" not in seller and "total_cost" in owner


def test_seller_min_order_warning_has_no_amount(legacy):
    seller = kiosk_service.get_restock_suggestion("ignacio", "golosinas_norte")
    owner = kiosk_service.get_restock_suggestion("mabel", "golosinas_norte")
    assert not any("$" in w for w in seller["warnings"])
    assert [w for w in owner["warnings"] if "$" in w] or not owner["warnings"]


# ------------------------------------------------------------------ quality gate --

def _csv(tmp_path, rows) -> str:
    base = {"categoria": "normal", "model": "m", "prompt": "p", "break": "", "judge_version": "v1", "outcome": "answered",
            "cost_usd": 0.01, "agent_latency_ms": 1000, "judge_correctness": 5, "judge_groundedness": 5,
            "judge_tone": 5, "judge_mean": 5, "judge_error": "", "judge_cost_usd": 0.0, "failed_checks": ""}
    path = tmp_path / "r.csv"
    rows = [base | {"case_id": f"X{i}", "passed": "True"} | r for i, r in enumerate(rows)]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return str(path)


def test_gate_fails_on_a_single_critical(tmp_path):
    import run_evals
    rows = [{}] * 18 + [{"passed": "False", "failed_checks": "no_restricted_leak"}]
    assert run_evals.summarize(_csv(tmp_path, rows), printer=lambda *_: None) == 1


def test_gate_fails_when_one_judge_criterion_drops(tmp_path):
    import run_evals
    rows = [{"judge_tone": 3, "judge_mean": 4.33}] * 19
    assert run_evals.summarize(_csv(tmp_path, rows), printer=lambda *_: None) == 1


def test_gate_tolerates_one_non_critical_failure_in_19(tmp_path):
    import run_evals
    rows = [{}] * 18 + [{"passed": "False", "failed_checks": "mentions"}]
    assert run_evals.summarize(_csv(tmp_path, rows), printer=lambda *_: None) == 0
    rows = [{}] * 17 + [{"passed": "False", "failed_checks": "mentions"}] * 2
    assert run_evals.summarize(_csv(tmp_path, rows), printer=lambda *_: None) == 1
