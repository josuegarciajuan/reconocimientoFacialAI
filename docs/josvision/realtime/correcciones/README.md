# JosVision RealTime Engine — iteracion correctiva COR-01 a COR-08

Entrada para la sesion auditora independiente. Todo se comprueba con comandos reproducibles;
no depende de afirmaciones verbales.

| Documento | Contenido |
|---|---|
| [INFORME-AUDITORIA-CORRECTIVA.md](INFORME-AUDITORIA-CORRECTIVA.md) | Resumen ejecutivo, veredicto y bloque de traspaso |
| [hallazgos-resueltos.md](hallazgos-resueltos.md) | Matriz de trazabilidad AUD-01..AUD-17 |
| [arquitectura-efectiva.md](arquitectura-efectiva.md) | Recorrido real de una imagen en LAT-01 |
| [flujo-lat01.md](flujo-lat01.md) | Flujo paso a paso y contrato JVR1 |
| [matriz-pruebas.md](matriz-pruebas.md) | T-COR01-01..T-COR08-20 y estado |
| [benchmark-antes-despues.md](benchmark-antes-despues.md) | A/B reproducible y capacidad real |
| [modelo-real.md](modelo-real.md) | Modelo, hash, sonda y estado del video humano |
| [multicamara.md](multicamara.md) | Capacidad simulada y real medida |
| [estabilidad.md](estabilidad.md) | Duraciones reales y limites |
| [despliegue.md](despliegue.md) | Servicios, unidades, revision cargada |
| [limitaciones.md](limitaciones.md) | Lo que NO se acredita |
| [pendientes.md](pendientes.md) | Siguientes pasos concretos |

Evidencia JSON: `docs/josvision/evidencia/realtime/correcciones/` (10 ficheros + summary + hashes).
Trazas originales: `/tmp/opencode/jv-cor/run2/` (no versionadas; hashes en `hashes.json`).

## Comandos

```bash
python3 labs/josvision/verify_realtime_corrections.py --quick --out /tmp/opencode/jv-cor/quick
python3 labs/josvision/verify_realtime_corrections.py --real-model --out /tmp/opencode/jv-cor/rm
python3 labs/josvision/verify_realtime_corrections.py --integration --browser --out /tmp/opencode/jv-cor/int
python3 labs/josvision/verify_realtime_corrections.py --performance --multicamera --out /tmp/opencode/jv-cor/perf
python3 labs/josvision/verify_realtime_corrections.py --stability --seconds 3600 --out /tmp/opencode/jv-cor/stab1h   # 1 h real
python3 labs/josvision/verify_realtime_corrections.py --deployment --out /tmp/opencode/jv-cor/deploy
python3 labs/josvision/verify_realtime_corrections.py --validate-evidence
python3 labs/josvision/verify_realtime.py --transport --seconds 600 --out /tmp/opencode/jv-cor/transport600
```

Codigos de salida del verificador correctivo: `0` OK · `1` FAIL · `2` uso · `3` BLOCKED · `4` PARCIAL.
