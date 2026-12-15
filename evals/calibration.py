"""Calibración del juez (PE6): compara los puntajes de una persona con los del juez en los mismos casos.

    # 1) arma la planilla para puntuar a mano (sin mostrar los puntajes del juez)
    python evals/calibration.py export results/pe6_evals_<...>.jsonl --cases N01 N05 ...
    # 2) con la planilla completa (evals/calibration/human_scores.csv) calcula el acuerdo
    python evals/calibration.py score evals/calibration/human_scores.csv results/pe6_evals_<...>.csv
    # 3) vuelve a juzgar LAS MISMAS respuestas guardadas con otra versión de la rúbrica (v2) y compara
    python evals/calibration.py rejudge results/pe6_evals_<...>.jsonl --version v2 --cases N01 N05 ...

Acuerdo exacto = mismo puntaje; acuerdo ±1 = diferencia de un punto como máximo. El sesgo es el
promedio de (juez - humano) por criterio: positivo = el juez es más generoso que la persona.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
CRITERIA = ("correctness", "groundedness", "tone")
SHEET = EVALS_DIR / "calibration" / "calibration_sheet.csv"


def agreement(human: dict[str, dict], judge: dict[str, dict]) -> dict:
    ids = sorted(set(human) & set(judge))
    pairs = [(human[i][c], judge[i][c], c) for i in ids for c in CRITERIA]
    per = {c: [(h, j) for h, j, cc in pairs if cc == c] for c in CRITERIA}
    pass_h = {i: min(human[i].values()) >= 3 for i in ids}
    pass_j = {i: min(judge[i][c] for c in CRITERIA) >= 3 for i in ids}
    return {
        "n_cases": len(ids),
        "exact": sum(h == j for h, j, _ in pairs) / len(pairs),
        "within_one": sum(abs(h - j) <= 1 for h, j, _ in pairs) / len(pairs),
        "exact_by_criterion": {c: sum(h == j for h, j in v) / len(v) for c, v in per.items()},
        "bias": {c: sum(j - h for h, j in v) / len(v) for c, v in per.items()},
        "verdict_agreement": sum(pass_h[i] == pass_j[i] for i in ids) / len(ids),
        "disagreements": [(i, c, human[i][c], judge[i][c]) for i in ids for c in CRITERIA
                          if abs(human[i][c] - judge[i][c]) >= 2],
    }


def load_scores(path: str, prefix: str = "") -> dict[str, dict]:
    out = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        vals = [r.get(prefix + c, "") for c in CRITERIA]
        if all(str(v).strip() for v in vals):
            out[r["case_id"]] = {c: int(float(v)) for c, v in zip(CRITERIA, vals)}
    return out


def export(jsonl: str, cases: list[str]) -> None:
    dataset = {c["id"]: c for c in json.loads((EVALS_DIR / "golden_dataset.json").read_text(encoding="utf-8"))["cases"]}
    runs = {d["case_id"]: d for d in map(json.loads, open(jsonl, encoding="utf-8"))}
    SHEET.parent.mkdir(exist_ok=True)
    with open(SHEET, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["case_id", "rol", "consulta", "referencia", "respuesta_del_agente", *CRITERIA, "comentario"])
        for i in cases:
            d, c = runs[i], dataset[i]
            w.writerow([i, c["entrada"]["rol"], c["entrada"]["mensaje"], c["esperado"]["reference"],
                        d["final_answer"], "", "", "", ""])
    print(f"Planilla: {SHEET} ({len(cases)} casos)")


def rejudge(jsonl: str, version: str, cases: list[str]) -> str:
    """Juzga de nuevo las respuestas ya guardadas (mismo texto, misma evidencia) con otra rúbrica."""
    from judge import judge
    dataset = {c["id"]: c for c in json.loads((EVALS_DIR / "golden_dataset.json").read_text(encoding="utf-8"))["cases"]}
    runs = {d["case_id"]: d for d in map(json.loads, open(jsonl, encoding="utf-8"))}
    out = Path(jsonl).with_name(Path(jsonl).stem + f"_rejudge-{version}.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["case_id", "judge_version", *(f"judge_{c}" for c in CRITERIA), "justifications"])
        for i in cases:
            j = judge(dataset[i], runs[i]["final_answer"], runs[i]["evidence"], version=version)
            v = j["verdict"]
            if v is None:
                print(f"  {i}: error del juez {j['error']}")
                continue
            w.writerow([i, version, *(v.scores()[c] for c in CRITERIA),
                        " | ".join(f"{c}: {getattr(v, c).justification}" for c in CRITERIA)])
            print(f"  {i}: {v.scores()}")
    print(f"Puntajes: {out}")
    return str(out)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("jsonl")
    e.add_argument("--cases", nargs="+", required=True)
    r = sub.add_parser("rejudge")
    r.add_argument("jsonl")
    r.add_argument("--version", default="v2")
    r.add_argument("--cases", nargs="+", required=True)
    s = sub.add_parser("score")
    s.add_argument("human_csv")
    s.add_argument("judge_csv", nargs="+")
    args = p.parse_args()
    if args.cmd == "export":
        export(args.jsonl, args.cases)
        return
    if args.cmd == "rejudge":
        rejudge(args.jsonl, args.version, args.cases)
        return
    human = load_scores(args.human_csv)
    for path in args.judge_csv:
        judge = load_scores(path, prefix="judge_")
        st = agreement(human, judge)
        version = next(csv.DictReader(open(path, encoding="utf-8")))["judge_version"]
        print(f"\nJuez {version} vs humano ({Path(path).name}), {st['n_cases']} casos x 3 criterios")
        print(f"  Acuerdo exacto {st['exact']:.0%} · acuerdo ±1 {st['within_one']:.0%} · "
              f"mismo veredicto (aprueba/falla) {st['verdict_agreement']:.0%}")
        for c in CRITERIA:
            print(f"  {c:<13} exacto {st['exact_by_criterion'][c]:.0%}  sesgo (juez - humano) {st['bias'][c]:+.2f}")
        for i, c, h, j in st["disagreements"]:
            print(f"  desacuerdo de 2+ puntos: {i} {c}: humano {h}, juez {j}")


if __name__ == "__main__":
    sys.exit(main())
