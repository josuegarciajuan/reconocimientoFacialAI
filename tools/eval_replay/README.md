# Harness de replay (F0)

Reproduce, de forma determinista y sin tocar producción, los escenarios del
estudio del clasificador sobre un snapshot inmutable.

## Snapshot

El snapshot de referencia vive fuera del repo (git = código, no datos):

```
/tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl
/tmp/opencode/rf-eval/2026-12-10/SHA256SUMS
```

`rows_sim.pkl` es una lista de dicts con:

| campo | significado |
|---|---|
| `persona` | clave ground-truth de la pista/individuo |
| `label` | etiqueta del estudio (persona real) |
| `ts` | timestamp del pase |
| `e` | embedding facial L2-normalizado |
| `pose` | etiqueta de pose |
| `sharp` | nitidez |
| `torso`, `sil` | descriptores de apariencia (pueden faltar) |

Las filas con copias exactas entre fichas distintas (>0.999) se excluyen:
no se pueden medir duplicados sobre datos contaminados.

## Uso

```bash
python tools/eval_replay/replay.py \
    --snapshot /tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl \
    --policy production_actual \
    --out /tmp/opencode/rf-eval/production.json
```

Políticas: `face_only`, `production_actual`, `silhouette_forced`,
`silhouette_off`, `birth_gate`, `deferred_merge`, `projection`.

Si no se pasa `--cfgdir`, se usan los flags del estudio en
`/tmp/opencode/an/cfgdir/.env` cuando existe.

## Salida

```json
{
  "policy": "production_actual",
  "rows": 406,
  "correct_face": 365,
  "correct_cascade": 1,
  "wrong": 0,
  "miss": 20,
  "ok_new": 20,
  "duplicates_born": 5,
  "infiltrates": 0,
  "pending_p95": 0.0,
  "birth_skipped": 0,
  "by_path": {"face": 365, "cascade": 1, "none": 40},
  "latency": {"n": 406, "mean_ms": 1.4, "p95_ms": 2.3}
}
```

## Línea base (2026-12-10, commit `2426a97`)

| Escenario | cara | cascada | duplicados | sin unir | infiltrados |
|---|---|---|---|---|---|
| S0 solo cara | 365 | 0 | 5 | 21 | 0 |
| S1 producción (silueta `log`) | 365 | 1 | 5 | 20 | 0 |
| S1b silueta forzada (ya no confirma) | 365 | 1 | 5 | 20 | 0 |
| S2 solo torso | 365 | 1 | 5 | 20 | 0 |

S1b ya **no** reproduce los 2 infiltrados del estudio antiguo: desde la
corrección F1 la silueta no confirma ninguna decisión.

## Tests

```bash
pytest motor/tests/test_replay_harness.py -q
```
