# Informe para la sesión auditora — JOSVISION REALTIME ENGINE (RT-00 a RT-12)

Documento principal para reconstruir y comprobar el trabajo **sin depender de explicación
verbal**. Punto de entrada: [README.md](README.md).

## 0. Identificación

| Campo | Valor |
|---|---|
| Repositorio | `/root/reconocimientoFacial` |
| Commit base | `4fb46ac` (`main` al abrir la rama) |
| Rama de trabajo | `work/20261221T202227Z-josvision-motor-de-percepcion-rt-00-a-rt` (worktree `/root/.opencode-worktrees/…`) |
| Paquete nuevo | `packages/josvision-runtime/` (nombre `josvision-runtime`, 0.1.0) |
| Evidencia | `docs/josvision/evidencia/realtime/*.json` (14 ficheros) |
| Trazas de la ejecución | `/tmp/opencode/jv-rt-full/` (`results.json`, `bench.json`, `transport.json`, `stability.json`, `models.json`, `browser.json`; no versionadas; hashes en §7) |
| Verificador | `labs/josvision/verify_realtime.py` |

## 1. Qué se ha implementado (resumen)

1. **Motor autónomo** `josvision-runtime`: fuentes intercambiables, captura continua con
   último fotograma, identidad de fotograma, planificador multicámara, inferencia en
   servidor, asociación estricta resultado↔fotograma, memoria temporal acotada (estado,
   historial, eventos), perfiles versionados, transporte WebSocket binario persistente,
   medición de latencia por etapas y diagnóstico automático.
2. **Proveedor real en servidor** (MediaPipe Pose Landmarker, modelo ya autorizado y con
   hash fijado) y **proveedor simulado marcado como no real**; ONNX/RTMPose bloqueado por
   puerta 1.
3. **Corrección de los defectos de la implementación anterior** (§3).
4. **Rediseño de LAT-01** con validación en servidor y UI sincronizada (canvas atómico,
   diagnósticos, exportación sin imágenes/credenciales).
5. **Verificación de revisión cargada** integrada en el despliegue de Ojos.

## 2. Estado por fase

| Fase | Implementada | Verificada (nivel) | Evidencia | Pendiente |
|---|---|---|---|---|
| RT-00 | sí | PASS `SYNTHETIC_VIDEO`/`SYNTHETIC_CLOCK` | `rt00-baseline.json`; `bench.json` | webcam física |
| RT-01 | sí | PASS_PARCIAL `REAL_CODEC` (JPEG/H.264) | `rt01-sources.json` | servidor RTSP, USB, H.265 |
| RT-02 | sí | PASS_PARCIAL `SYNTHETIC_VIDEO` | `rt02-capture.json` | 10 min (`--long`) |
| RT-03 | sí | PASS `UNIT_TEST` | `rt03-temporal.json` | — |
| RT-04 | sí | PASS_REAL_MODEL_PARCIAL (real + simulado + ONNX bloqueado) | `rt04-inference.json` | pesos RTMPose; precisión |
| RT-05 | sí | PASS `BROWSER_E2E` + `UNIT_TEST` | `rt05-synchronization.json` | cámara física |
| RT-06 | sí | PASS `LOCAL_NETWORK_SIMULATION` | `rt06-transport.json` | 10 min; red real |
| RT-07 | sí | PASS `SYNTHETIC_VIDEO` (simulado) | `rt07-multicamera.json` | capacidad con modelo real; 10 cámaras |
| RT-08 | sí | PASS `UNIT_TEST` | `rt08-profiles.json` | — |
| RT-09 | sí | PASS `SYNTHETIC_CLOCK`; **física SIN MEDIR** | `rt09-latency.json` | calibración física |
| RT-10 | sí | PASS `BROWSER_E2E` + `UNIT_TEST` (servidor) | `rt10-labui.json` | LAT-01 no aprobada |
| RT-11 | sí | PASS_PARCIAL `UNIT_TEST`/`SYNTHETIC_VIDEO` | `rt11-regression.json` | 15 min/1 h |
| RT-12 | sí | **PENDIENTE_WORKFLOW** (`DEPLOYED_SERVICE`) | `rt12-deployment.json` | ejecución del workflow y verificación post-deploy |

Regresiones: núcleo **49 passed** · runtime **95 passed** · laboratorio **178 passed** ·
`check_bench_js` **72 checks** · `node --check live/mjpeg-stream.js` OK · `check_plan.py` OK.

## 3. Defectos corregidos (19.1–19.15)

| # | Defecto | Corrección | Prueba |
|---|---|---|---|
| 19.1 | `X-Frame-Replaced = sourceSeq-1` | `X-Frame-Skipped` por consumidor; contadores `frames_replaced/dropped/result_dropped` reconciliables | `test_reconciliation…`, `test_live_latest_endpoint` |
| 19.2 | Edad parcial llamada latencia | Etapas separadas; «SIN MEDIR» para físico; incertidumbre | `medicion-latencia.md`, UI |
| 19.3 | `after` colgado tras reinicio | `X-Frame-Generation` + `after > seq` ⇒ respuesta inmediata (`wants()`) | E2E camaraip: `after=999999` → 200 |
| 19.4 | Waiters huérfanos al abortar | `req.on("close")`/`res.on("close")` → `cleanup()`; test de `/status` waiters=0 | `test_camaraip_latest…` |
| 19.5 | `ffmpeg` en camaraip `/live/latest` | `camaraipPoll` lee `camaraip/latest.jpg` (sin ffmpeg, sin recode); ffmpeg solo RTSP | ídem (marcador: ffmpeg no usado) |
| 19.6 | Procesos duplicados `streams.get(id)`/`latest:` | `latest:` solo ffmpeg para RTSP; camaraip comparte store de sondeo; un ffmpeg por cámara RTSP | código + tests |
| 19.7 | Imagen y overlay asíncronos | mismo `ImageBitmap` en canvas imagen, trabajo y overlay | E2E oráculo de píxeles |
| 19.8 | Código muerto | eliminados `copyFrameToWork` y rama cámara de `tick`; tests actualizados | `test_labui_pose.py` |
| 19.9 | Reglas de brazos JS divergentes | tracker JS reescrito = `arms.py`; prueba de paridad JS↔Python con 20+ eventos | `test_arm_parity.py`, `check_bench_js.js` |
| 19.10 | Validación insuficiente de LAT-01 | validación servidor (fuente real, sesión, métricas, revisión, diagnósticos, latencia física) | `test_realtime_lat01.py` |
| 19.11 | Estática vs congelación | `same_payload` ≠ `stalled`; estancamiento solo por ausencia de fotogramas | `test_static_scene…`, `bench_rates.static` |
| 19.12 | Tiempos de apertura | `warmup`/carga/primera inferencia/estable separados en la sonda | `rt04-inference.json` |
| 19.13 | Recursos del servidor | host compartido documentado; unidades con límites (opcional) | `benchmarks.md` |
| 19.14 | Caducidad del token | HMAC por ventana; cierre `4001` explícito; UI reabre sesión | `test_token_expiry…` |
| 19.15 | Persistencia/concurrencia | `_reload_if_changed` + `os.replace` atómico mantenidos; validación añadida sin sobrescrituras | `test_external_state_change…` |

## 4. Decisiones arquitectónicas (ADR)

- Nuevos: **0016** runtime autónomo y transporte, **0017** proveedor de pose real en
  servidor (MediaPipe autorizado; RTMPose puerta 1), **0018** validación servidor de
  LAT-01, **0019** revisión cargada y camaraip sin ffmpeg, **0020** revisión de
  ADR-0013/0014/0015.

## 5. Cómo comprobar (comandos exactos)

```bash
cd <worktree>   # o main tras integrar
# 1) Regresiones y pruebas rápidas (~40 s)
python3 labs/josvision/verify_realtime.py --quick --out /tmp/opencode/audit-quick
# 2) Completa (~4-5 min; incluye banco, transporte 10 s, estabilidad 60 s, modelo real, navegador)
python3 labs/josvision/verify_realtime.py --full --out /tmp/opencode/audit-full --emit-evidence
# 3) Validar evidencia versionada
python3 labs/josvision/verify_realtime.py --validate-evidence
# 4) Pruebas concretas de un defecto
cd packages/josvision-runtime && PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
cd labs/josvision && PYTHONPATH=../../packages/josvision/src:../../packages/josvision-runtime/src:src \
  python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
node labs/josvision/tools/check_bench_js.js
python3 labs/josvision/tools/check_plan.py
node --check live/mjpeg-stream.js
# 5) Modelo real (venv propio de JosVision)
PYTHONPATH=packages/josvision-runtime/src \
LD_LIBRARY_PATH=/root/.venvs/josvision-runtime/extralibs/usr/lib/x86_64-linux-gnu \
/root/.venvs/josvision-runtime/bin/python labs/josvision/tools/rt_real_model_probe.py --frames 10
# 6) Navegador E2E
PYTHONPATH=packages/josvision/src:packages/josvision-runtime/src:labs/josvision/src \
python3 labs/josvision/tools/rt_browser_e2e.py --timeout 120
# 7) Revisión cargada tras despliegue
python3 labs/josvision/tools/verify_loaded_revision.py \
  --url http://127.0.0.1:8790/rf/lab/api/status --repo-root /root/reconocimientoFacial
```

## 6. Archivos modificados/creados (agrupados)

- **Runtime nuevo**: `packages/josvision-runtime/{pyproject.toml,src/josvision_runtime/*,tests/*}`.
- **Laboratorio**: `labs/josvision/src/josvision_lab/realtime.py`,
  `versioning.py`, `labui/{server.py,store.py,ui.py,bench.js}`, tests nuevos
  (`test_realtime_lat01.py`, `test_arm_parity.py`) y actualizados (`test_labui*.py`,
  `test_live_latest_endpoint.py`).
- **Vídeo**: `live/mjpeg-stream.js` (`/live/latest` camaraip sin ffmpeg, generación,
  skipped, limpieza de waiters, `/status`).
- **Herramientas**: `labs/josvision/verify_realtime.py`,
  `tools/{verify_loaded_revision.py,rt_real_model_probe.py,rt_browser_e2e.py,arm_tracker_cli.js,check_bench_js.js}`.
- **Despliegue**: `deploy/labui/rf-labui.service`, `deploy/ojos/deploy_ojos.sh`,
  `deploy/systemd/rf-josvision-runtime.service`, `deploy/runtime/install.sh`.
- **Documentación**: `docs/josvision/realtime/*` (13), `docs/adr/0016…0020`,
  `docs/josvision/evidencia/realtime/*` (14), `docs/josvision/fases/RT.md`,
  `estado.json`, `plan.md`, `README.md`, `validacion.md`, `operacion.md`,
  `guia-demo-en-vivo.md`, `reanudar.md`.

## 7. Evidencia no versionada

Trazas detalladas en `/tmp/opencode/jv-rt-full/` (no se versionan para evitar datos
grandes/runtime). Hashes y estado en `realtime-summary.json` y en §8. No contienen
imágenes, credenciales ni datos personales.

## 8. Limitaciones y bloqueos (resumen)

- **Latencia física: SIN MEDIR** → LAT-01 no aprobada; G2 bloqueado; PER-04/05 sin tocar.
- MJPEG/camaraip sin `t_origin` → `SOURCE_TIMING_UNKNOWN` (no certifica tiempo real aunque
  los FPS basten).
- RTMPose/ONNX bloqueado (puerta 1); RTSP server real, USB y H.265 no disponibles.
- Pruebas largas (10 min / 15 min / 1 h) no ejecutadas; comandos disponibles.
- Host compartido con load ≈13: cifras de FPS del navegador (≈1 FPS WASM) y del banco no
  son extrapolables.

## 9. Bloque de traspaso

```
REPOSITORIO: /root/reconocimientoFacial
COMMIT_BASE: 4fb46ac
COMMIT_IMPLEMENTACION: dc15a55 (runtime), 65ba855 (labui+rf-live), 482e7e3 (verificador+docs), 245af2c (deploy), 9e62cd0 (plan)
COMMIT_MAIN: 6cc2bca6370a7122357b260ab6169df977d9c673
ESTADO_WORKFLOW: integrado en main, push realizado, worktree/rama limpiados
ESTADO_DEPLOY_RF: desplegado por workflow_finish (deploy_all.sh + smoke OK)
ESTADO_DEPLOY_OJOS: desplegado por workflow_finish; rf-labui cargado 6cc2bca6370a == disco; rf-live y rf-labui active; rf-josvision-runtime inactive (opcional)
REVISION_RUNTIME: la marca de /var/lib/josvision-runtime/loaded-revision.json (solo si se activa)
REVISION_LABUI: 6cc2bca6370a7122357b260ab6169df977d9c673 (env.loaded == disk_revision; stale=false; 43 tarjetas servidas)
REVISION_RF_LIVE: live/mjpeg-stream.js del checkout (reinicio por deploy)
RUTA_INFORME_AUDITORIA: docs/josvision/realtime/INFORME-AUDITORIA.md
RUTA_MATRIZ_PRUEBAS: docs/josvision/realtime/matriz-pruebas.md
RUTA_EVIDENCIAS_JSON: docs/josvision/evidencia/realtime/
RUTA_TRAZAS: /tmp/opencode/jv-rt-full/
COMANDO_VERIFICACION_RAPIDA: python3 labs/josvision/verify_realtime.py --quick --out /tmp/opencode/audit-quick
COMANDO_VERIFICACION_COMPLETA: python3 labs/josvision/verify_realtime.py --full --out /tmp/opencode/audit-full --emit-evidence
COMANDO_BENCHMARK: python3 labs/josvision/verify_realtime.py --bench --out /tmp/opencode/audit-bench
COMANDO_ESTABILIDAD: python3 labs/josvision/verify_realtime.py --stability --seconds 60 --out /tmp/opencode/audit-stab
PROVEEDOR_REAL_DISPONIBLE: mediapipe-pose-server (MediaPipe Pose Landmarker, modelo autorizado .task, venv propio); RTMPose/ONNX BLOQUEADO puerta 1
MODELO_REAL_UTILIZADO: pose_landmarker_lite.task sha256 59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a
TRANSPORTE_IMPLEMENTADO: WebSocket binario JVR1 (video+pose en el mismo mensaje; canal observations; /healthz /readyz /status)
FPS_EFECTIVOS_MEDIDOS: 25,1–26,5 FPS de percepción con fuente 30 FPS MJPEG (proveedor simulado, host compartido)
LATENCIA_INTERNA_P95: ≈37–40 ms (banco controlado)
LATENCIA_FISICA_P95: SIN MEDIR
PRUEBAS_PASS: core 49 · runtime 95 · lab 178 · bench y verificación PASS (ver realtime-summary.json)
PRUEBAS_FAIL: 0 en la última ejecución completa
PRUEBAS_BLOCKED: latencia física, webcam física, servidor RTSP, USB, H.265, RTMPose (puerta 1)
FASES_PENDIENTES: RT-01 (RTSP/USB/H.265), RT-02 (10 min), RT-06 (red real/10 min), RT-07 (modelo real/10 cámaras), RT-09 (física), RT-11 (15 min/1 h)
ESTADO_LAT_01: NO APROBADA (lista para probar; validación servidor activa)
ESTADO_PER_04: BLOQUEADA (G2)
ESTADO_PER_05: BLOQUEADA (G2)
RIESGOS_CONOCIDOS: fuente MJPEG sin timestamps; host compartido; navegador WASM lento; proveedor simulado no acredita IA real
```

## 10. Procedimiento para la futura prueba física del usuario

No ejecutar todavía: la hará el usuario tras la auditoría independiente.

1. **Preparación**
   - Abrir `/rf/lab` (panel autenticado) y la tarjeta **LAT-01** (gate GL).
   - Si se quiere medir con el runtime del servidor: activar `JOSVISION_LABUI_REALTIME=1`,
     proveedor real (`JOSVISION_MEDIAPIPE_MODEL` o `--python` del venv) y reiniciar
     `rf-labui`; comprobar `GET /rf/lab/api/realtime/status` (`enabled=true`,
     proveedor `mediapipe-pose-server` disponible).
   - Idealmente, que el emisor/bridge de la webcam exponga un timestamp de captura para
     que `source_timing_known` sea `true`.
2. **Ejecución**
   - Seleccionar la cámara (RF u Ojos) y pulsar «Iniciar prueba».
   - Observar 30 s: el HUD debe indicar «Imagen y esqueleto del mismo fotograma (seq N)».
   - Realizar movimientos rápidos de manos/brazos, pausas y reanudaciones.
   - Observar: FPS recibidos vs analizados vs mostrados; `Saltados`; diagnósticos;
     veredicto; latencia con tramos y «Latencia física completa: SIN MEDIR».
3. **Qué indica fallo**
   - `FRAME_RESULT_MISMATCH` o el aviso de sincronía en rojo.
   - `LATENCY_ACCUMULATING` / `LATENCY_TOO_HIGH`; crecimiento sostenido de la edad.
   - `SOURCE_FPS_TOO_LOW` con la cámara produciendo ≈1,5 FPS (problema del emisor/bridge).
   - `SOURCE_STALLED`: congelación real (sin fotogramas nuevos).
   - «Tiempo real» mostrado con `analyzedFps < 20` (no debe ocurrir: bug de honestidad).
4. **Exportar**: botón «Exportar informe» → `lat01-informe.json` (sin imágenes ni
   credenciales). Guardar junto con la hora y el resultado observado.
5. **Comparar webcam vs cámara IP**: repetir con una cámara IP del panel; comparar FPS de
   fuente/analizados, saltos, latencias internas y diagnósticos.
6. **Verificar imagen y esqueleto simultáneamente**: mover una mano rápidamente y
   detenerla; la postura debe corresponder al fotograma visible (no al anterior).
7. **Registrar intento**: con cámara real; si no se cumple el resultado, registrar
   «No se ha cumplido» (permitido siempre). No aprobar mientras falte latencia física.
8. **Calibración física**: cuando se disponga de cámara externa, seguir
   [medicion-latencia.md](medicion-latencia.md#4-calibración-física-procedimiento-pendiente-de-ejecutar-en-persona)
   y anexar el resultado a `rt09-latency.json`.
