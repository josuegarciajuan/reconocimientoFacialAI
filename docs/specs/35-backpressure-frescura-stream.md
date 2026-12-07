# 35 — Backpressure y frescura del stream (rf-stream)

Ámbito: `motor/core/inference_broker.py`, `motor/stream_inference_worker.py`,
`motor/stream_service.py`, `motor/stream_runner.py`, `motor/core/stream_health.py`,
`deploy/systemd/rf-stream.service`.

Fecha: 2026-12-07. Instancia medida: `mail` (producción, `RF_STREAM_MODE=authority`,
11 cámaras).

## 1. Síntoma

`rf-stream` se reiniciaba cada 2-4 minutos con:

```
[stream] salud crítica, deteniendo: inferencia atrasada 121..204s
```

El proceso alcanzaba **557 % CPU**, 145 hilos y 6,6 GB RSS con PSI CPU `avg10=72 %`.
Los cruces de línea ya estaban corregidos y no se degradaron.

## 2. Diagnóstico medido (antes)

| Etapa | Medición | Lectura |
|---|---|---|
| Captura RTSP | `frame_age_s` 0-0,3 s; `capture_lag_s` 0,005-0,14 s | fresca: `LatestFrameCapture` ya descarta frames intermedios |
| Cola de inferencia | entrada ~0,714 cand/s, salida ~0,713/s, cola 0 | estable en promedio |
| Ráfagas | cola crecía hasta > 120 s de antigüedad | **aquí se acumulaba el retraso** |
| Inferencia | 640 ≈ 0,46-1,26 s; 1280 ≈ 1,57-1,97 s | capacidad ~0,7-1 inf/s con 3 hilos |
| Publicación | `PublicationSink` idempotente por clave | no era el cuello |
| Health | `oldest_pending_s >= 120` → `critical` → `stop.set()` | reiniciaba un worker **vivo** |

### Causa raíz

1. **Cola sin frescura:** `CandidateBroker` admitía hasta 2.000 candidatos ordenados por
   prioridad y FIFO, sin caducidad por edad del fotograma ni tope por cámara. Una ráfaga
   (varias cámaras con movimiento) dejaba minutos de trabajo obsoleto por delante.
2. **Descarte tardío y parcial:** el `shed` solo actuaba a partir de 150 pendientes y nunca
   descartaba el primer frame de un evento, así que el atraso seguía creciendo.
3. **Resultados fuera de orden:** 3 hilos podían inferir dos fotogramas de la misma cámara
   en paralelo y terminar en orden inverso; no había guarda antes de identidad/publicación.
4. **Watchdog mal calibrado:** el atraso de cola (saturación recuperable) se trataba como
   fallo fatal; `systemd` reiniciaba y el ciclo se repetía.
5. **Sobresuscripción de hilos:** la unit no aplicaba los topes de
   `motor/core/threads.py` (ONNX intra-op, OpenCV, BLAS), que sí usan otros servicios.

## 3. Diseño aplicado

### Broker: "el fotograma más reciente gana"

- Tope global pequeño (`RF_STREAM_BROKER_MAX`, 64) dimensionado por cámaras.
- Tope por cámara (`RF_STREAM_BROKER_PER_CAM`, 2).
- Caducidad por **edad del fotograma** (`RF_STREAM_MAX_FRAME_AGE_S`, 30 s): lo caducado se
  retira de la cola y se cuenta (`dropped_stale`), no se infiere.
- Al llenarse una cámara se reemplaza el trabajo **de igual o menor urgencia y más
  antiguo** (`dropped_replaced`); un `ALARM`/`NEW_EVENT` pendiente nunca cae por una mejora
  de calidad (`dropped_worse`).
- Desbordamiento global: paquete durable solo si el frame tiene ≤ 10 s
  (`overflow_spool_age_s`); si es más viejo se descarta (nadie consume ese spool en vivo).
- **Una inferencia en vuelo por cámara**: `pop()` salta cámaras ocupadas. Elimina por
  construcción los resultados fuera de orden dentro de una cámara.
- Cada candidato retirado dispara `on_evict(candidate, reason)` → el supervisor libera el
  fotograma fijado del búfer (memoria acotada) y cuenta la causa.

### Worker de inferencia

- Descarta antes de decodificar si `now - frame_ts > max_frame_age_s` (`stale_skipped`).
- Rechaza fotogramas con `frame_idx` anterior al último resuelto de esa cámara
  (`out_of_order`).
- Guarda de publicación: un resultado cuyo `ts` es anterior al último publicado de la
  cámara no se aplica (`publish_skipped_stale`). Las publicaciones tardías de sesión
  (`late`) conservan su `ts` histórico y no se bloquean.
- Métricas acotadas (ventana 256): latencia de inferencia, espera en cola, edad del frame y
  extremo a extremo (p50/p95/máx). Heartbeat del bucle (también en reposo).

### Health: saturación ≠ fallo

`evaluate()` devuelve además `restart_required`:

| Situación | Estado | Reinicia |
|---|---|---|
| Cola saturada / atraso recuperable | `degraded` | no |
| Spool alto, paquete viejo, provisionales | `degraded` | no |
| Workers de inferencia parcialmente caídos | `degraded` | no |
| Sin workers de inferencia vivos | `critical` | sí |
| Pool bloqueado (>90 s de latido) con cola | `critical` | sí |
| Spool al 95 %+ | `critical` | sí |
| Todas las cámaras caídas / sin frames | `critical` | sí |

El runner solo detiene el proceso (`stop.set()`) cuando `restart_required` es verdadero y
registra la causa en `status["lifecycle"]["stop_reason"]`. No se ha subido ningún umbral:
se ha eliminado la posibilidad de llegar a ellos procesando trabajo obsoleto.

### Hilos

`rf-stream` aplica `limit_threads()` al arrancar y la unit fija `RF_ORT_THREADS=2`,
`RF_CV_THREADS=1`, `OMP/OPENBLAS/MKL_NUM_THREADS=1`. El `.env` sigue mandando sobre la
unit (systemd aplica `EnvironmentFile` después de `Environment=`).

## 4. Variables nuevas

| Variable | Default | Efecto |
|---|---|---|
| `RF_STREAM_BROKER_MAX` | 64 | tope global de candidatos pendientes |
| `RF_STREAM_BROKER_PER_CAM` | 2 | tope por cámara (frescura) |
| `RF_STREAM_MAX_FRAME_AGE_S` | 30 | edad máxima del frame para inferirse (0 = off) |

## 5. Estado del status (nuevo)

```
candidates: {accepted, duplicates, full, shed, stale, replaced}
broker: {pending, in_flight, in_flight_cameras, max_items, max_per_camera,
         dropped_stale, dropped_replaced, dropped_worse,
         oldest_pending_s, oldest_frame_age_s, pending_by_camera, saturated}
inference: {processed, latency_s{p50,p95,max}, queue_wait_s{…}, frame_age_s{…},
            end_to_end_s{…}, stale_skipped, out_of_order,
            publish_skipped_stale, workers{threads, alive, heartbeat_age_s,
            loops}}
lifecycle: {stop_reason}
```

## 6. Pruebas

`motor/tests/test_stream_backpressure.py` (sobrecarga sintética):

- cola y frames fijados acotados con productor 20× más rápido;
- descarte de frames antiguos y victoria del más reciente;
- recuperación a cola vacía sin reinicio;
- 60 s de movimiento con la inferencia parada: 600 frames procesados y 120 cruces
  detectados (captura y cruces intactos);
- frame caducado no se infiere, frame atrasado no se publica;
- métricas de latencia presentes.

`test_inference_broker`, `test_stream_service`, `test_stream_health`,
`test_stream_runner` y `test_stream_inference_worker` actualizados al nuevo contrato.
Suite completa: **1253 passed, 1 skipped**.

## 7. Medición antes/después en producción

Protocolo (cubre varias ventanas de watchdog de 120 s):

```bash
# cada 60 s durante >= 15 min
bash deploy/stream_status.sh | python3 -c 'import json,sys; d=json.load(sys.stdin); ...'
journalctl -u rf-stream --since '-15min' | grep -E 'deteniendo|Started RF Stream'
```

Registrar: cola y `oldest_frame_age_s`, `stale`/`replaced`, latencia p50/p95,
`inferencia/s`, CPU/PSI/RSS, `NRestarts`, cruces y clips.

Criterios de aceptación:

- `oldest_frame_age_s` acotada (≤ `RF_STREAM_MAX_FRAME_AGE_S` + margen) bajo sobrecarga;
- ningún periodo con cola de minutos;
- `NRestarts` = 0 durante la observación;
- cruces guardados ≥ estado anterior y sin descartes nuevos de clips;
- `health` distingue saturación (`degraded`) de fallo (`restart_required`).
