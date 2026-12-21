# Estabilidad

## Ejecutado

Comando: `python3 labs/josvision/verify_realtime_corrections.py --stability --seconds 60 --out <dir>`

| Campo | Valor |
|---|---|
| Duracion solicitada | 60 s |
| Duracion efectiva | 60.55 s |
| Fuente / proveedor | sintetica 30 FPS / simulado 3 ms |
| analyzed_fps | 26.35 |
| internal p95 | 36.9 ms |
| RSS crecimiento | 0.77 MB (conocido) |
| reconcile_ok | true |
| certifies_1h | **false** |

Resultado `PASS` (software) pero **NO acredita 1 hora**. La evidencia de 1 h exige
`--seconds 3600` reales; comando:

```bash
python3 labs/josvision/verify_realtime_corrections.py --stability --seconds 3600 --out /tmp/opencode/jv-cor/stab1h
```

## No ejecutado (NOT_RUN)

* T-COR07-01 transporte 600 s reales (`verify_realtime.py --transport --seconds 600`).
* T-COR07-02 sesion autonoma 900 s sin navegador.
* T-COR07-03 tres consumidores 900 s.
* T-COR07-04 estabilidad 3600 s reales.
* T-COR07-05..20 (100 ciclos, 20 reconexiones, 5 min de sobrecarga, proxy de retrasos,
  consumidor que deja de leer, interferencia de perfiles) — cubiertos solo por pruebas unitarias
  del runtime/protocolo, no por ejecucion prolongada.
