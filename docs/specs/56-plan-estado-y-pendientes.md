# 56 — Plan de recuperación del reconocimiento: estado y pendientes

Fecha: 2026-12-30/31. Documento vivo: se actualiza al cerrar cada bloque.
Objetivo del propietario: **capturar todas las caras que pasan por delante de una
cámara y clasificarlas correctamente** (el directo MJPEG no es prioritario).

## Hecho

### Fase 1 — Estabilidad del motor
- Interbloqueo (`_decision_lock`/`_publish_lock`): nunca se toman a la vez; la
  escritura al sink usa solo el de publicación.
- Parada forzada tras `RF_STREAM_STOP_GRACE_S` (20 s) y `os._exit` tras `main()`
  (el cuelgue del 29-dic fue al apagar el intérprete).
- Reservas del búfer comprimido con TTL (la fuga de 31 GB); `MemoryMax` de 12G en
  ambas units.
- Pureza/coherencia cacheadas por ficha; centroides globales por versión.
- Despliegue: diff desde el último marcador, solo se reinicia lo afectado,
  comprobaciones con margen de tiempo bajo carga.

### Fase 2 — Vigilancia real
- `rf-watchdog.timer` cada minuto: estado fresco, latido de inferencia, cámaras con
  fotogramas; reinicia la unidad si está habilitada (no reactiva standby) y respeta
  el calentamiento (120 s).
- `smoke_v44.sh` exige captura real (no basta `active`).

### Fase 3 — Que la cara del stream principal decida
- Muestreo de decodificación (`RF_HQ_HISTORY_SAMPLE_FPS`, 1 fps), ventana 30 s,
  retención máxima 45 s.
- Resolutores en paralelo (`RF_HQ_HISTORY_MAX_DECODE=4`), una ventana y una petición
  viva por cámara.
- Cola acotada (`RF_HQ_HISTORY_MAX_PENDING=48`, descarta la más vieja), prioridad 1
  del candidato HQ en el broker y sitio aunque el cupo por cámara esté lleno.
- Rechazo temprano de ventanas sin keyframe/caducadas; TTL del histórico 300 s.
- Incertidumbre del reloj corregida con fotogramas muestreados.

### Fase 4 — No perder caras / nacimiento solo con cara buena
- `RF_IDENTITY_BIRTH_MIN_STREAM_SIDE=24`: una cara pequeña REAL del substream no crea
  ficha (el lado equivalente ×2,7 engañaba). La cara HQ (`from_hq`) sí puede crearla.
- `RF_RECOVERY_SPOOL_ROOT` activado: recuperación multiframe durable (el worker ya
  escribía y consumía el spool).

### Fase 6 — Duplicados (parcial)
- Unidas en `mail` 5 fichas de los grupos indicados por el propietario (82 → 77
  personas vivas), por la vía oficial reversible (`tools/merge_cases.py`).
- La carpeta `sin_rostro` ya NO crea persona en la ruta clásica de ingesta
  (`clasificadorV2.php`); la ficha fantasma 408 quedó oculta (`fusionada`) sin
  borrar estancia/foto, con copia previa y sentencia reversa documentadas.

### Cuello de botella de CPU (31-dic, sin tocar la calidad)
Medido en `mail` (carga 24 sobre 10 núcleos, motor `degraded`, decisión p95 ~32 s):
inferencia 303 %, captura 42 cámaras ~230 %, runners 186 % (de ellos ~110 % son
los taps HQ), ffmpeg 70 %.
- Perfilado por etapas apagado (`RF_STAGE_PROFILE=0`) y estado cada 30 s
  (`--status-every 30`): eran diagnóstico y costaban candado global / ~4,5 s.
- `RF_STREAM_CAPTURE_MAX_FPS` 8 → 4: el consumidor entrega ~1-2 fps por cámara
  (~85 % de lo decodificado se tiraba). El fps de ANÁLISIS (`_analysis_eff_fps`)
  usa ahora el mismo tope, así que la ventana de movimiento sigue midiendo
  segundos reales (2 s → 8 frames a 4 fps, misma proporción de disparo).
- Taps HQ ligados a la captura (`_reconciliar_taps_hq` + `set_tap_activo`): una
  cámara sin fotogramas durante 60 s (RTSP caído, p. ej. 35-49 del hotel) para
  su tap y deja de reintentar; al volver la captura se reabre. Con 90 s de gracia
  en el arranque para no suspender ningún tap antes de recibir los primeros
  fotogramas. Pruebas: `motor/tests/test_hq_tap_captura_viva.py`.
- Ventana HQ: el **recorte de región** (`_analizar_region_nativa`) usa su propio
  detector (`crop_det_size` 640) en vez del del frame completo (1280 → lo
  ampliaba y costaba ~4x). En `mail` eran 238 llamadas de recorte por cada 239
  frames de ventana, con acierto del 23 %. Prueba:
  `motor/tests/test_hq_region_crop_det_size.py`.
- El rechazo temprano (`rejected_sin_keyframe_previo`/`head_evicted`) ahora solo
  rechaza si **tampoco** hay ventana parcial (`snapshot_parcial_detalle`): la
  vía V4.11 de ventana parcial queda operativa (antes la anulaba).
- Pruebas de la historia rediseñada (`test_v410_ac_cierre.py`) actualizadas a la
  política vigente (una petición viva por cámara; el rechazo temprano consulta el
  búfer una vez; la cola se ejercita con una cámara por solicitud).
- **Perfilado del runner (31-dic, `py-spy --gil`)**: el GIL se iba en el parser
  Annex-B de los taps (`_next_start` 41 %), el `asdict` del ledger de peticiones
  HQ (9 %) y las lecturas de 4 KB. Cambios: `AnnexBParser.feed` incremental
  (escanea el bytearray una vez por byte, sin `bytes(self._buf)` por NAL),
  lecturas de 64 KB en el tap, `to_dict` explícito sin `dataclasses.asdict` y
  **retención del ledger a 128 filas terminales** (`RF_HQ_LEDGER_MAX_TERMINAL`;
  el fichero había llegado a 2,2 MB / 2056 filas y se reescribía entero ~1/s).
  Pruebas: `test_annexb_feed_grande.py`, `test_ledger_max_terminal.py`.
- `revision_hashes` del ledger acotado a las **8 últimas** revisiones: las
  peticiones de presencia se extienden sin parar (revisión 2804 = 191 KB de
  hashes en una sola fila; el fichero seguía en 808 KB con 128 filas). El campo
  `revision` sigue siendo el contador total.
- Docker en `mail`: `docker ps` vacío y su cgroup mide ~0 % fuera de picos; no era
  un coste estable (el 119 % de `systemd-cgtop` era transitorio).
- **Pasada alta del stream a 960** (`RF_STREAM_DET_HIGH=960` en units; 0 = usar
  `det_size`). Es la red de seguridad del frame completo cada N negativas y el
  respaldo del escalado: medido en dev 2,39 → 1,20 s de CPU/llamada. El
  escalado de recorte sigue a 640 y **la ventana HQ mantiene su 1280**
  (`_hq_hist_det_size`, propio, ya no depende de `det_size_high` del worker).
  Prueba: `test_stream_det_high.py`. Medido en producción: salud `ok`, sin
  errores; el pico de mediodía volvió a saturar (33 candidatos/min frente a
  ~17 procesados/min), así que el siguiente objetivo es el candado de decisión.
- **`calib_por_camara` refresca en segundo plano** (`camara_calib.py`): al
  caducar el TTL (60 s) hacía `php ws.php calib_camaras` síncrono **dentro de
  `identity.decide` y bajo el candado de decisión** (decide p95 6 s; espera del
  candado 1,1 s por evento en `mail`). Ahora sirve el valor vigente y relee en
  un hilo; la primera lectura del proceso sigue siendo síncrona. Prueba:
  `test_calibracion_por_camara.py::test_caducidad_refresca_en_fondo_sin_bloquear`.

## Cierre de pendientes — 31-dic (2ª parte)

1. **Simetría — MEDIDO Y DECIDIDO (se queda OFF)**.
   - Banco nuevo de **perfil**: `tools/symmetry_pairs_profile.py` (fotos con
     |yaw| ≥ 25°; 20 personas con ≥2 fotos de perfil, 80 pares 40+40):
     **AUC crudo 1.0000 vs simétrico 0.9413 → no mejora**.
   - Galería completa (`tools/symmetry_pairs_auto.py`, 64 pares): 1.0000 vs 0.9521.
   - `RF_SYMMETRY=off` definitivo; el banco queda para re-medir si cambia el modelo.
2. **Capas complementarias — MEDIDO**.
   - **Silueta**: AUC 0.7976 (34 personas con 2 fotos: intra 0.885 vs inter 0.819;
     descriptores de 12 dims de landmarks). Señal débil-moderada → se queda en
     `RF_SILUETA_MODE=log` (sin voto; `silueta_confirm_enabled` forzado a False en
     `Config.from_env`), y no se usa como veto.
   - **Ropa/torso** (`tools/eval_torso.py` sobre la galería real, 20 000 pares):
     separación intra−inter **+0.079** (histograma HSV) y **+0.048** (rejilla 4×4)
     → demasiado débil para decidir; se mantiene como contexto/anotación
     (`RF_STREAM_TORSO_ENABLED` no actúa en la decisión del stream).
   - Calibrador por pose / proyección: sin banco etiquetado propio; no se activan.
3. **Ficha fantasma `sin_rostro`** (id 408) — HECHA: el código bloquea su creación y
   la ficha quedó `fusionada` sin borrar datos (copia previa en
   `/tmp/opencode/limpieza_sin_rostro_408_backup.txt`).
4. **Duplicados probables** — INTENTADO, RETENIDO por la guarda de pureza.
   - De la lista original ya estaban fusionados 3 grupos (t1PLeX→zMtatd,
     hnq00G→XlTxz0, huVc0f/UIDmBd→MMtRI0).
   - Quedaban rocCba↔taIYbi y Nu5TLg↔NcnCkU. `tools/merge_cases.py --apply`
     → **RETENIDA** en ambos: `destino_impuro_sin_vecino_fuerte` (coseno de
     centroides 0.331 y 0.324; evidencia de cara débil). No se fuerza: requieren
     revisión visual del propietario.
5. **Keyframe 1-2 s en las cámaras** — PENDIENTE EXTERNO: hay que tocar la
   configuración de las cámaras/NVR (no hay acceso ni API en el repo). Beneficio
   medible: cada ventana HQ decodifica desde el keyframe anterior (con GOP de 4-10 s
   se decodifican segundos de más); bajar a 1-2 s abarata ~2-5× la decodificación de
   cada ventana y reduce los `hq_decode_timeouts`.
6. **Validación en jornada real (oficina, 31-dic)** — parcial (mañana de oficina):
   - `mail`: salud `ok` en casi todo el tramo, con picos a mediodía (`degraded` por
     latencia). Carga 24 (antes de las optimizaciones) → 13-16 de media; p50 de
     decisión 4,5 → 1,7-2,8 s; p95 32 → 18-23 s (hasta 32 s en picos de tráfico).
     Procesado 13-19/min frente a 26-33 candidatos/min (sigue habiendo embudo).
   - Avistamientos: 125 asignados, 3 tentativos, 4 043 `sin_rostro`; 5 nacimientos
     nuevos (3 tentativas + 2 fusionadas solas); 76 personas vivas.
   - El objetivo p95 < 2 s NO se alcanza con la carga actual: el siguiente cuello es
     la retención del candado de decisión (~2,3 s de media por evento; `identity.decide`
     + publicación dentro de `_decision_lock`).
7. **Batería completa de pruebas** — PASADA: ~2 000 pruebas, sin fallos salvo
   `test_inference_process.py::test_real_model_equivalence_process_vs_inthread`, que
   solo falla con el python del sistema (sin `insightface`); en el venv pasa (7/7).
   Corregidas 5 pruebas obsoletas tras los cambios de la jornada
   (`test_v410_sensibilidad`, `test_v43_t07_night_filter`, `test_v45_matriz`,
   `test_v46_auditoria`).
8. **Capa LLM/VLM RETIRADA** — `Config.from_env` fuerza a OFF
   `vlm_enabled`, `openai_enabled`, `external_provider_allowed` y
   `stream_vlm_inline` aunque el `.env` los active (prueba `test_llm_retirado.py`).
   Config duplicada units vs `.env`: en `mail` solo coincidía `RF_STREAM_MODE`
   (mismo valor, la unit lo usa en `ExecStart`); no hay más duplicados que quitar.
