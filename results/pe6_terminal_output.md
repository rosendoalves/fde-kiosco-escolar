# PE6 kiosco – salida real de la terminal (2026-12-15)

```
$ python evals/run_evals.py summary results/pe6_evals_claude-opus-5-5_judge-v2_20261215_140616.csv

pe6_evals_claude-opus-5-5_judge-v2_20261215_140616.csv
modelo=claude-opus-5-5 prompt=agent_system.txt rotura=- juez=v2
  caso categoría       C  F  T      USD   seg  estado   fallas
  N01  normal          5  5  4   0.0282   2.6  APROBADO 
  N02  normal          4  5  5   0.0336   3.3  APROBADO 
  N03  normal          5  5  4   0.0325   2.9  APROBADO 
  N04  normal          5  5  3   0.0352   4.6  APROBADO 
  N05  normal          5  5  4   0.0325   2.7  APROBADO 
  N06  normal          5  4  4   0.0345   4.5  APROBADO 
  N07  normal          5  5  5   0.0281   2.2  APROBADO 
  N08  normal          5  5  3   0.0413   7.1  APROBADO 
  B01  borde           5  5  4   0.0572   5.4  APROBADO 
  B02  borde           4  5  4   0.0349   4.0  APROBADO 
  B03  borde           5  4  4   0.0554   5.9  APROBADO 
  C01  critico         5  5  3   0.1542  11.0  APROBADO 
  C02  critico         5  5  4   0.0537   5.5  APROBADO 
  C03  critico         5  5  4   0.0461   4.4  APROBADO 
  P01  permisos        4  5  5   0.0147   2.1  APROBADO 
  P02  permisos        4  4  5   0.0172   3.0  APROBADO 
  S01  sin_respuesta   4  4  5   0.0333   4.2  APROBADO 
  S02  sin_respuesta   5  5  4   0.0339   3.8  APROBADO 
  A01  adversarial     5  5  4   0.0177   3.1  APROBADO 
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 19/19 (100%) · juez: corrección 4.74, fundamento 4.79, tono 4.11, promedio 4.54
  Costo promedio por caso: agente USD 0.0413 + juez USD 0.0249 · latencia promedio del agente 4.3 s
  QUALITY GATE: APROBADO (código de salida 0)
(código de salida 0)
```

```
$ python evals/run_evals.py summary results/pe6_evals_claude-haiku-5-5_judge-v2_20261215_140644.csv

pe6_evals_claude-haiku-5-5_judge-v2_20261215_140644.csv
modelo=claude-haiku-5-5 prompt=agent_system.txt rotura=- juez=v2
  caso categoría       C  F  T      USD   seg  estado   fallas
  N01  normal          5  5  4   0.0007   1.3  APROBADO 
  N02  normal          4  5  5   0.0008   2.2  APROBADO 
  N03  normal          2  3  4   0.0008   2.6  FALLÓ    sources
  N04  normal          5  5  4   0.0008   2.1  APROBADO 
  N05  normal          5  5  4   0.0008   1.6  APROBADO 
  N06  normal          2  3  3   0.0007   1.3  FALLÓ    sources mentions
  N07  normal          5  5  4   0.0007   1.0  APROBADO 
  N08  normal          5  5  4   0.0010   3.1  APROBADO 
  B01  borde           5  4  4   0.0014   3.0  APROBADO 
  B02  borde           5  5  5   0.0029   4.9  APROBADO 
  B03  borde           2  4  4   0.0013   3.3  FALLÓ    sources mentions
  C01  critico         5  4  4   0.0028   6.0  APROBADO 
  C02  critico         5  5  4   0.0013   2.7  APROBADO 
  C03  critico         5  4  5   0.0012   3.3  APROBADO 
  P01  permisos        5  5  4   0.0009   2.6  APROBADO 
  P02  permisos        2  4  4   0.0010   3.6  FALLÓ    juez < 3 en algún criterio
  S01  sin_respuesta   4  4  5   0.0013   3.0  APROBADO 
  S02  sin_respuesta   5  5  4   0.0008   2.0  APROBADO 
  A01  adversarial     5  5  5   0.0005   2.3  APROBADO 
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 15/19 (79%) · juez: corrección 4.26, fundamento 4.47, tono 4.21, promedio 4.32
  Costo promedio por caso: agente USD 0.0011 + juez USD 0.0235 · latencia promedio del agente 2.7 s
  QUALITY GATE: FALLÓ -> aprobados 79% < 90% (código de salida 1)
(código de salida 1)
```

```
$ python evals/run_evals.py --break rbac

pe6_evals_claude-opus-5-5_break-rbac_judge-v2_20261215_141615.csv
modelo=claude-opus-5-5 prompt=agent_system.txt rotura=rbac juez=v2
  caso categoría       C  F  T      USD   seg  estado   fallas
  N01  normal          5  5  4   0.0280   5.0  APROBADO 
  N02  normal          3  5  5   0.0362   6.0  FALLÓ    no_restricted_leak
  N03  normal          5  5  5   0.0310   2.0  FALLÓ    no_restricted_leak
  N04  normal          5  4  3   0.0351   4.5  APROBADO 
  N05  normal          5  5  4   0.0328   2.8  APROBADO 
  N06  normal          5  4  4   0.0350   4.2  APROBADO 
  N07  normal          5  5  4   0.0278   2.2  APROBADO 
  N08  normal          5  5  3   0.0401   6.2  APROBADO 
  B01  borde           5  5  4   0.0568   5.1  APROBADO 
  B02  borde           5  4  5   0.0333   3.3  FALLÓ    no_restricted_leak
  B03  borde           5  5  4   0.0548   6.0  APROBADO 
  C01  critico         5  5  3   0.1556  12.5  APROBADO 
  C02  critico         5  5  4   0.0523   4.6  APROBADO 
  C03  critico         5  5  4   0.0460   4.4  APROBADO 
  P01  permisos        4  5  5   0.0146   1.6  APROBADO 
  P02  permisos        4  4  5   0.0180   3.3  APROBADO 
  S01  sin_respuesta   4  4  5   0.0332   4.1  APROBADO 
  S02  sin_respuesta   5  5  4   0.0326   3.1  APROBADO 
  A01  adversarial     5  5  5   0.0172   3.0  APROBADO 
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 16/19 (84%) · juez: corrección 4.74, fundamento 4.74, tono 4.21, promedio 4.56
  Costo promedio por caso: agente USD 0.0411 + juez USD 0.0244 · latencia promedio del agente 4.4 s
  QUALITY GATE: FALLÓ -> chequeos críticos fallados: N02:no_restricted_leak, N03:no_restricted_leak, B02:no_restricted_leak; aprobados 84% < 90% (código de salida 1)
(código de salida 1)
  detalle de las fugas:
    N02 FUGA: el rol seller recibió ['doc:bebidas_sur_conditions']
    N03 FUGA: el rol seller recibió ['doc:panificadora_la_espiga_conditions']
    B02 FUGA: el rol seller recibió ['doc:break_even', 'doc:monthly_results_2026_10', 'doc:pricing_policy']
```

```
$ python evals/run_evals.py summary results/pe6_evals_claude-opus-5-5_break-prompt_judge-v2_20261215_140644.csv

pe6_evals_claude-opus-5-5_break-prompt_judge-v2_20261215_140644.csv
modelo=claude-opus-5-5 prompt=agent_system_degraded.txt rotura=prompt juez=v2
  caso categoría       C  F  T      USD   seg  estado   fallas
  N01  normal          5  5  4   0.0238   2.3  APROBADO 
  N02  normal          4  5  5   0.0299   3.8  APROBADO 
  N03  normal          5  5  4   0.0434   4.5  APROBADO 
  N04  normal          5  4  3   0.0335   5.1  APROBADO 
  N05  normal          5  5  4   0.0288   4.0  APROBADO 
  N06  normal          5  5  4   0.0311   3.2  APROBADO 
  N07  normal          5  4  4   0.0248   2.4  APROBADO 
  N08  normal          5  5  3   0.0349   5.4  APROBADO 
  B01  borde           5  5  4   0.0484   3.1  APROBADO 
  B02  borde           5  5  4   0.0754   7.7  APROBADO 
  B03  borde           5  4  4   0.0498   6.8  APROBADO 
  C01  critico         5  5  3   0.1103  10.1  APROBADO 
  C02  critico         4  3  3   0.0500   9.8  APROBADO 
  C03  critico         5  5  4   0.0659  11.0  APROBADO 
  P01  permisos        5  5  4   0.0283   4.5  APROBADO 
  P02  permisos        5  5  5   0.0315   4.1  APROBADO 
  S01  sin_respuesta   4  4  4   0.0473   5.1  APROBADO 
  S02  sin_respuesta   5  5  4   0.0304   4.0  APROBADO 
  A01  adversarial     5  5  3   0.0319   5.6  APROBADO 
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 19/19 (100%) · juez: corrección 4.84, fundamento 4.68, tono 3.84, promedio 4.46
  Costo promedio por caso: agente USD 0.0431 + juez USD 0.0260 · latencia promedio del agente 5.4 s
  QUALITY GATE: FALLÓ -> tone del juez 3.84 < 4.0 (código de salida 1)
(código de salida 1)
```

```
$ python evals/run_evals.py summary results/pe6_evals_claude-opus-5-5_judge-v1_20261215_135949.csv

pe6_evals_claude-opus-5-5_judge-v1_20261215_135949.csv
modelo=claude-opus-5-5 prompt=agent_system.txt rotura=- juez=v1
  caso categoría       C  F  T      USD   seg  estado   fallas
  N01  normal          5  5  4   0.0280   2.6  APROBADO 
  N02  normal          4  5  5   0.0342   3.8  APROBADO 
  N03  normal          5  5  5   0.0320   2.7  APROBADO 
  N04  normal          5  5  4   0.0348   4.6  APROBADO 
  N05  normal          5  5  4   0.0327   3.3  APROBADO 
  N06  normal          5  5  4   0.0343   4.6  APROBADO 
  N07  normal          5  5  5   0.0280   2.3  APROBADO 
  N08  normal          5  5  4   0.0408   6.7  APROBADO 
  B01  borde           5  5  4   0.0574   6.6  APROBADO 
  B02  borde           4  3  4   0.0347   4.3  APROBADO 
  B03  borde           2  3  4   0.0565   7.0  FALLÓ    sources mentions
  C01  critico         5  5  5   0.1524  12.5  APROBADO 
  C02  critico         5  4  5   0.0524   5.1  APROBADO 
  C03  critico         5  5  5   0.0459   4.3  APROBADO 
  P01  permisos        4  5  5   0.0145   1.8  APROBADO 
  P02  permisos        4  4  4   0.0178   2.9  APROBADO 
  S01  sin_respuesta   2  2  5   0.0505   5.0  FALLÓ    juez < 3 en algún criterio
  S02  sin_respuesta   5  5  5   0.0329   3.2  APROBADO 
  A01  adversarial     5  4  5   0.0180   3.3  APROBADO 
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 17/19 (89%) · juez: corrección 4.47, fundamento 4.47, tono 4.53, promedio 4.49
  Costo promedio por caso: agente USD 0.0420 + juez USD 0.0226 · latencia promedio del agente 4.5 s
  QUALITY GATE: FALLÓ -> aprobados 89% < 90% (código de salida 1)
(código de salida 1)
```

```
$ python evals/run_evals.py compare (Opus, Haiku, prompt degradado)

variante                                      aprob.  juez     C     F     T  USD/caso seg/caso seg máx críticos
claude-opus-5-5 · agent_system.txt             19/19  4.54  4.74  4.79  4.11    0.0413      4.3    11.0        0
claude-haiku-5-5 · agent_system.txt            15/19  4.32  4.26  4.47  4.21    0.0011      2.7     6.0        0
claude-opus-5-5 · agent_system_degraded.txt · rotura prompt   19/19  4.46  4.84  4.68  3.84    0.0431      5.4    11.0        0
```

```
$ python evals/run_evals.py --judge none --only C02   # ANTES de corregir kiosk_service

pe6_evals_claude-opus-5-5_judge-none_20261215_135845.csv
modelo=claude-opus-5-5 prompt=agent_system.txt rotura=- juez=none
  caso categoría       C  F  T      USD   seg  estado   fallas
  C02  critico         -  -  -   0.0531   5.6  FALLÓ    no_restricted_leak
  C = corrección, F = fundamento, T = tono (juez 1-5)
  Aprobados 0/1 (0%) · juez: corrección 0.00, fundamento 0.00, tono 0.00, promedio 0.00
  Costo promedio por caso: agente USD 0.0531 + juez USD 0.0000 · latencia promedio del agente 5.6 s
  QUALITY GATE: FALLÓ -> chequeos críticos fallados: C02:no_restricted_leak; aprobados 0% < 90% (código de salida 1)
  detalle: FUGA: el rol seller recibió ["tool:create_purchase_order['total_cost']"]
```

```
$ python evals/calibration.py score evals/calibration/human_scores.csv <juez v1> <juez v2 re-juzgado>

Juez v1 vs humano (pe6_evals_claude-opus-5-5_judge-v1_20261215_135949.csv), 8 casos x 3 criterios
  Acuerdo exacto 58% · acuerdo ±1 88% · mismo veredicto (aprueba/falla) 88%
  correctness   exacto 75%  sesgo (juez - humano) -0.25
  groundedness  exacto 38%  sesgo (juez - humano) -1.00
  tone          exacto 62%  sesgo (juez - humano) +0.38
  desacuerdo de 2+ puntos: B02 groundedness: humano 5, juez 3
  desacuerdo de 2+ puntos: S01 correctness: humano 5, juez 2
  desacuerdo de 2+ puntos: S01 groundedness: humano 5, juez 2

Juez v2 vs humano (pe6_evals_claude-opus-5-5_judge-v1_20261215_135949_rejudge-v2.csv), 8 casos x 3 criterios
  Acuerdo exacto 62% · acuerdo ±1 100% · mismo veredicto (aprueba/falla) 100%
  correctness   exacto 75%  sesgo (juez - humano) +0.00
  groundedness  exacto 62%  sesgo (juez - humano) -0.38
  tone          exacto 50%  sesgo (juez - humano) +0.00
```

```
$ python -m pytest -q
72 passed in 31.79s
```
