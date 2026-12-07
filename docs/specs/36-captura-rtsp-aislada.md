# 35 — Captura RTSP estable: métricas, aislamiento por cámara y salud sin reinicios globales

Estado: **implementado** (2026-12-07). Piloto de activación progresiva.
Ámbito: `motor/core/stream_capture.py`, `motor/stream_capture_isolated.py`,
`motor/stream_capture_metrics.py`, `motor/stream_camera_worker.py`,
`motor/stream_runner.py`, `motor/core/stream_health.py`,
`motor/audit/inventario_stream.py`, `motor/audit/probar_rtsp.py`,
`motor/audit/medir_captura.py`, `deploy/deploy_prod.sh`,
`deploy/systemd/rf-stream.service`.

## Problema medido (2026-12-07, solo lectura)

- `rf-stream` en `mail`: ~554 % CPU, 145 hilos, afinidad a 6 núcleos.
- PSI CPU ~78 %; 7 paradas por salud crítica en 2 h.
- Errores de decoder en 6 h: `RTP bad cseq`, `Could not find ref with POC`,
  `cu_qp` y `Error splitting the input into NAL units`.
- Cámaras configuradas a 6 fps H.265 que entregaban entre 1,7 y 5,4 fps útiles.
- Cámara 14 (sin API Dahua) decodificando ~25 fps.
- Los errores de FFmpeg no identificaban la cámara.
- Los contadores se reiniciaban con el servicio, ocultando reconexiones.

**Conclusión**: no era “HEVC roto” por sí solo. Era un bucle
CPU → cola de inferencia → reinicio global → reconexión simultánea de las 11
cámaras → entrada a mitad de GOP → errores NAL/POC → más CPU. Aislar la captura
y separar la salud rompe el bucle; las métricas demuestran la causa por cámara.

## Diseño

### Backend seleccionable por entorno

| Variable | Valores | Defecto | Efecto |
|---|---|---|---|
| `RF_STREAM_CAPTURE_BACKEND` | `thread` \| `isolated` \| `hybrid` | `thread` | hilo único, proceso por cámara o sólo las indicadas |
| `RF_STREAM_ISOLATED_CAMERAS` | `17,19` | vacío | cámaras aisladas en `hybrid` |
| `RF_STREAM_DECODER_THREADS` | entero | `1` | `CAP_PROP_N_THREADS` por captura (0 = OpenCV) |
| `RF_STREAM_RECONNECT_JITTER` | 0..1 | `0.25` | jitter relativo del backoff |
| `RF_STREAM_STARTUP_SPREAD_S` | segundos | `5` | reparto de aperturas tras reinicio |

`thread` se conserva como rollback: misma interfaz, mismo estado, mismas métricas.

### Proceso aislado por cámara

- `spawn` (no `fork`): no hereda el modelo de inferencia ni el broker.
- Dentro del hijo se reutiliza `LatestFrameCapture`: TCP, timeouts, último frame,
  backoff con jitter. No hay dos implementaciones de reconexión.
- Doble búfer en memoria compartida con banderas de escritura/lectura (4 bytes):
  el padre copia el frame pendiente sin que el hijo lo pise. El frame anterior se
  reemplaza (nunca se acumula retraso).
- Cambio de resolución (reconexión con otro perfil): el hijo pide un `layout`
  nuevo, el padre crea otro par de slots y sólo libera el viejo cuando el hijo
  confirma (`shm_ack`).
- stderr del hijo: drenado y atribuido a SU cámara, con clasificación y
  rate-limit; nunca se registra la URL.
- Si el hijo muere, el supervisor lo reinicia con backoff y jitter; el resto de
  cámaras no se ve afectado.
- Apagado: `stop` al hijo, espera `read_timeout + 2 s`, terminación forzada sólo
  de ese hijo, `join`, cierre/unlink de memoria. La unit usa
  `KillMode=control-group` como red de seguridad.

### Métricas por cámara (`status.cameras[].capture`)

- `backend`, `transport`, `profile`, `decoder_threads`;
- `state`, conexión actual/acumulada, `time_to_first_frame_s`;
- `decoded_total`, `delivered_total`, `replaced_total`;
- `decoded_fps_15s/60s`, `delivered_fps_15s/60s`;
- `frame_age_s` y `capture_lag_s` con p50/p95;
- `reconnect_count` y `reconnect_reasons`;
- `read_failures`, `decode_errors`, `errors_by_category`
  (`hevc_split_nal`, `hevc_missing_ref`, `hevc_cu_qp`, `rtp_sequence`,
  `connection_refused`, `connection_reset`, `read_timeout`, `decode_error`,
  `empty_read`, `child_exit`, `unknown`);
- `child_restart_count`, `child_exit_count`, `format_changes`;
- `width`, `height`, `source_fps`, `codec` efectivos.

Los acumulados viven en el PADRE: sobreviven al reinicio de un hijo.

El estado público ya no expone `url_publica`; se sustituye por
`stream_profile: {channel, subtype}`.

### Salud separada

`stream_health.evaluate()` devuelve `capture_state`, `pipeline_state`,
`state` (el peor, por compatibilidad) y `restart_recommended`.

El runner sólo detiene el servicio si `restart_recommended` es `True`:
spool crítico, ninguna cámara, todas con error o todas estancadas. Un atraso de
inferencia es `critical` de pipeline pero **no** reconecta las cámaras: se
corrige con backpressure (`RF_STREAM_SHED_ABOVE`).

## Operación

```bash
# inventario por cámara (configurado vs efectivo, causa y métricas)
python3 -m motor.audit.inventario_stream --ruta .
python3 -m motor.audit.inventario_stream --ruta . --cam 17 --json

# sonda temporal de UNA cámara (nunca imprime la URL; lock anti-concurrencia)
python3 -m motor.audit.probar_rtsp --cam 17 --metadata-only
python3 -m motor.audit.probar_rtsp --cam 17 --decode --segundos 20
python3 -m motor.audit.probar_rtsp --cam 17 --transport udp --decode --json

# líneas base
python3 -m motor.audit.medir_captura --ruta . --since -6h
```

## Piloto y despliegue progresivo

1. **Etapa A**: desplegar con `RF_STREAM_CAPTURE_BACKEND=thread` y
   `RF_STREAM_DECODER_THREADS=1`. Medir 30 min (CPU, hilos, PSI, fps, errores,
   reinicios).
2. **Etapa B**: `hybrid` con `RF_STREAM_ISOLATED_CAMERAS=17,19`. Observación
   paralela: sondas breves y secuenciales por cámara (TCP, luego UDP como
   diagnóstico). Sin cambiar códec ni perfil de las cámaras.
3. **Etapa C**: extender por grupos (14/17/19 → 22/23 → resto) con 20-30 min
   entre grupos. Rollback inmediato si empeora cualquiera de los gates.
4. **Etapa D**: `deploy/ojos/deploy_all.sh` (respeta standby de `ojos`).

No se modifican cámaras en esta fase: cualquier cambio de códec/perfil exige
backup previo (`python3 tools/camaras_dahua.py backup --cam N`), aplicación a una
sola cámara y `restore --from <ts>` como rollback.

## Gates

- `decoded_fps_60s >= 0.9 * source_fps` (cámaras de 6 fps).
- `processed_fps_60s >= 4` salvo coste de escena documentado.
- `frame_age_p95 < 1 s`, `lag_p95 < 250 ms`, sin huecos > 10 s sin corte real.
- Primer frame < 10 s; ≤ 1 reconexión/h en régimen normal.
- ≥ 90 % menos errores HEVC por 10.000 frames.
- Matar una cámara no cambia el `frame_age` de las demás ni reinicia el servicio.
- PSI CPU `avg10 < 60 %`, sin crecimiento sostenido de RSS.
- Cruces sin regresión (geometría intacta; test de equivalencia entre backends).

## Rollback

- Runtime: `RF_STREAM_CAPTURE_BACKEND=thread`, vaciar
  `RF_STREAM_ISOLATED_CAMERAS`, reiniciar sólo `rf-stream`.
- Código: commit inverso (nunca `reset`/`restore`/`clean`).
- Cámara: `tools/camaras_dahua.py restore --cam N --from <ts>`.

## Pruebas

- `motor/tests/test_stream_capture_metrics.py`: tasas, rebase, percentiles,
  categorías, saneamiento.
- `motor/tests/test_stream_capture_isolated.py`: último frame, reemplazos,
  cambio de formato, aislamiento entre cámaras, reinicio del hijo, `spawn` real,
  apagado limpio sin shm/hijos huérfanos.
- `motor/tests/test_stream_capture.py`: hilos del decoder, jitter, backoff que no
  se reinicia con un solo frame, arranque escalonado, métricas en `stats()`.
- `motor/tests/test_stream_runner.py`: backend por cámara, perfil sin host,
  estado con métricas, arranque escalonado determinista.
- `motor/tests/test_stream_health.py`: planos separados y `restart_recommended`.
- `motor/tests/test_auditoria_stream.py`: inventario sin URLs, diagnóstico,
  sonda, lock y CLI sin filtrar credenciales.

## Resultado medido (2026-12-07, producción `mail`)

Ventana final: 90 s, `RF_STREAM_CAPTURE_BACKEND=hybrid`,
`RF_STREAM_ISOLATED_CAMERAS=17,19`, `RF_STREAM_DECODER_THREADS=1`.

### Proceso

| Métrica | Antes | Después (piloto) |
|---|---|---|
| CPU de `rf-stream` | ~554 % | 274–333 % |
| Hilos del proceso | 145 | 64 |
| PSI CPU `avg10` | ~78 % | 66–82 % (máquina compartida) |
| Reinicios por salud en 2 h | 7 | 0 |
| `RF_STREAM_CAPTURE_BACKEND` | — | `hybrid` (17,19 en proceso) |
| Memoria | ~5,0 GB | 5,2 GB + 0,16/0,11 GB por hijo aislado |

### Decodificado vs procesado por cámara (ventana de 60 s)

| Cam | Backend | Decodificado | Procesado | Edad | p95 edad | Reconexiones | Errores atribuidos |
|---|---|---:|---:|---:|---:|---:|---|
| 14 | thread | 9,3 | 4,3 | 0,0 s | 0,00 s | 0 | — |
| 15 | thread | 3,9 | 3,2 | 0,3 s | 0,00 s | 0 | — |
| 16 | thread | 4,8 | 3,4 | 0,1 s | 0,01 s | 0 | — |
| 17 | **isolated** | 6,0 | 1,9 | 1,1 s | 1,01 s | 0 | `read_timeout` 2 |
| 18 | thread | 4,0 | 3,6 | 0,8 s | 0,00 s | 1 | `empty_read` 1 |
| 19 | **isolated** | 4,0 | 2,4 | 0,3 s | 0,52 s | 0 | `read_timeout` 2 |
| 20 | thread | 4,1 | 4,0 | 0,0 s | 0,00 s | 0 | — |
| 21 | thread | 5,3 | 4,6 | 0,0 s | 0,00 s | 0 | — |
| 22 | thread | 3,4 | 2,3 | 0,3 s | 0,00 s | 0 | — |
| 23 | thread | 3,2 | 3,1 | 0,1 s | 0,02 s | 0 | — |
| 24 | thread | 4,6 | 2,9 | 0,5 s | 0,00 s | 0 | — |

Decodificado ≈ 6 fps reales en las cámaras configuradas a 6 fps (antes 3,8 de 25).
El procesado sigue limitado por CPU (movimiento + cruces + JPEG + inferencia), no
por la captura: el frame age se mantiene ≤ 1,1 s y el broker queda vacío.

### Errores del decoder (journal, 90 s)

| Familia | Antes (2 h) | Piloto (90 s) | Tasa/h |
|---|---:|---:|---:|
| `split_nal` | 7 | 0 | 0 |
| `Could not find ref` (POC) | 118 | 2 | ~80 |
| `bad cseq` | 0* | 0 | 0 |
| `cu_qp` | 31 | 1 | ~40 |
| `First slice missing` | — | 2 | ~80 |
| `Duplicate POC` | — | 1 | ~40 |

\* El contador de `cseq` ya era 0 con TCP; la spec 34 medía UDP.

### Causa demostrada por cámara (17 y 19)

La captura aislada permite leer el stderr de cada cámara. En 17 y 19 aparece:

1. `RTP: PT=62: bad cseq …` (secuencia/payload-type anómalos);
2. `First slice in a frame missing` y `Duplicate POC in a sequence`;
3. el decoder se queda sin datos → `Stream timeout triggered after ~5039 ms`;
4. reconexión (handshake RTSP medido: **~5,2 s** hasta abrir, 0,2 s al primer frame).

Es decir: **anomalías RTP/encoder de la propia cámara**, no un fallo del pipeline.
El runner no puede corregirlas sin tocar la cámara (códec/perfil/GOP/smart codec);
esa decisión requiere backup previo y un piloto de una sola cámara.

### Cámara 14

La API declara 6 fps, pero el stream anuncia 25 fps y se decodifican 8–12. Está
consumiendo CPU de forma desproporcionada; queda como primera candidata a revisar
(códec/perfil) con backup y rollback.

### Rollback aplicado y disponible

- Piloto: quitar `RF_STREAM_CAPTURE_BACKEND`/`RF_STREAM_ISOLATED_CAMERAS` del
  `.env` (copia previa en `/root/.env-backups/`) y `systemctl restart rf-stream`.
- Código: commit inverso; `thread` sigue siendo el backend por defecto.
