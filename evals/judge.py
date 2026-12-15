"""Juez LLM de la PE6: rúbrica versionada (evals/prompts/judge_vN.txt) con salida estructurada.

El juez devuelve, para cada criterio (correctness, groundedness, tone), una justificación y un puntaje
de 1 a 5. La API lo obliga a respetar el esquema JSON (output_config.format) y además se valida con
Pydantic: si un puntaje queda fuera de 1..5 o falta un campo, el caso se marca como error del juez.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from motor import MODELS_WITH_FALLBACK, PRICES_USD_PER_MTOK  # noqa: E402

PROMPTS_DIR = Path(__file__).parent / "prompts"
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "claude-opus-5-5")
JUDGE_EFFORT = os.getenv("JUDGE_EFFORT", "medium")
CRITERIA = ("correctness", "groundedness", "tone")
EVIDENCE_CHARS = 9000   # tope de evidencia que ve el juez (las salidas de herramientas pueden ser largas)


class CriterionScore(BaseModel):
    justification: str = Field(min_length=5, max_length=800)
    score: int = Field(ge=1, le=5)


class JudgeVerdict(BaseModel):
    correctness: CriterionScore
    groundedness: CriterionScore
    tone: CriterionScore

    def scores(self) -> dict[str, int]:
        return {c: getattr(self, c).score for c in CRITERIA}

    def mean(self) -> float:
        return sum(self.scores().values()) / len(CRITERIA)


_CRITERION_SCHEMA = {
    "type": "object",
    "properties": {"justification": {"type": "string"}, "score": {"type": "integer", "enum": [1, 2, 3, 4, 5]}},
    "required": ["justification", "score"],
    "additionalProperties": False,
}
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {c: _CRITERION_SCHEMA for c in CRITERIA},
    "required": list(CRITERIA),
    "additionalProperties": False,
}


def load_rubric(version: str) -> str:
    return (PROMPTS_DIR / f"judge_{version}.txt").read_text(encoding="utf-8")


def build_user_message(case: dict, answer: str, evidence: str) -> str:
    e = case["entrada"]
    evidence = evidence.strip() or "(el agente no usó herramientas o no devolvieron nada)"
    if len(evidence) > EVIDENCE_CHARS:
        evidence = evidence[:EVIDENCE_CHARS] + "\n[...evidencia recortada...]"
    role = {"owner": "dueña", "seller": "vendedor"}[e["rol"]]
    return (
        f"<consulta usuario=\"{e['usuario']}\" rol=\"{role}\">\n{e['mensaje']}\n</consulta>\n\n"
        f"<referencia>\n{case['esperado']['reference']}\n</referencia>\n\n"
        f"<evidencia>\n{evidence}\n</evidencia>\n\n"
        f"<respuesta_del_agente>\n{answer or '(vacía)'}\n</respuesta_del_agente>"
    )


def judge(case: dict, answer: str, evidence: str, version: str = "v1", client=None,
          model: str = JUDGE_MODEL) -> dict:
    """Devuelve {"verdict": JudgeVerdict | None, "error": str, "cost_usd", "latency_ms", tokens}."""
    import anthropic
    client = client or anthropic.Anthropic()
    params = dict(
        model=model, max_tokens=4000, system=load_rubric(version),
        messages=[{"role": "user", "content": build_user_message(case, answer, evidence)}],
        output_config={"effort": JUDGE_EFFORT, "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}},
    )
    start = time.perf_counter()
    try:
        if model in MODELS_WITH_FALLBACK:
            response = client.beta.messages.create(**params, betas=["server-side-fallback-2026-07-01"],
                                                   fallbacks="default")
        else:
            response = client.messages.create(**params)
    except anthropic.APIError as err:
        return {"verdict": None, "error": f"API: {err}", "cost_usd": 0.0, "latency_ms": 0,
                "input_tokens": 0, "output_tokens": 0}
    latency = round((time.perf_counter() - start) * 1000)
    price_in, price_out = PRICES_USD_PER_MTOK.get(model, (0.0, 0.0))
    tin, tout = response.usage.input_tokens, response.usage.output_tokens
    out = {"verdict": None, "error": "", "latency_ms": latency, "input_tokens": tin, "output_tokens": tout,
           "cost_usd": round((tin * price_in + tout * price_out) / 1e6, 6)}
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        out["verdict"] = JudgeVerdict.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as err:
        out["error"] = f"salida del juez inválida ({response.stop_reason}): {err}"
    return out
