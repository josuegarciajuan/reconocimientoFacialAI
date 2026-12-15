# 48 — Captura, restauración y clasificación de caras pequeñas

Estado: implementado 2026-12-15.
Ámbito: `motor/stream_camera_worker.py`, `motor/stream_runner.py`,
`motor/stream_inference_worker.py`, `motor/photo_worker.py`,
`motor/core/identity_service.py`, `motor/core/config.py`,
`motor/consolidar_nacidos.py`, `motor/audit/embudo_pases.py`,
`motor/audit/probar_rtsp.py`, `sql/2026-12-15-camaras-captura-hotel.sql`.

## Síntoma

En el local `viavalentia` (hotel) casi no se capturaban caras: el disparador
de movimiento usaba los defaults antiguos (`segundos_analizar=3`,
`porcentaje_mov=80`, `dontCare=220`, `fps=15`) y el worker procesa a 8 fps.
Eso exigía ~36 fotogramas con movimiento (≈4,5 s continuos); un pase de 1–3 s
no abría evento. Además se capturaba el substream 704×576 (caras p50 42 px,
p90 55 px), el stream no encolaba fotos HQ y los límites duros de tamaño
descartaban o impedían reconocer esas caras.

## Cambios

### Captura
- `CameraWorker` abre evento con el primer fotograma con movimiento
  (`early_motion_trigger`, `RF_STREAM_EARLY_MOTION=1`); el porcentaje de
  ventana se conserva para la histéresis/cierre.
- La ventana de movimiento usa el fps **real** procesado (`min(fps, max_fps)`),
  no el nominal de la cámara.
- Migración `sql/2026-12-15-camaras-captura-hotel.sql`: ajusta las cámaras de
  viavalentia que seguían en los defaults antiguos (solo esas; respeta
  calibraciones manuales).
- Piloto de alta resolución: `python3 -m motor.audit.probar_rtsp --cam 40
  --profile main --decode --json` (nunca imprime la URL) mide el stream
  principal sin cambiar la configuración de producción.

### Clasificación de caras pequeñas
- `identity_min_face_side` baja a 16 px y `identity_hard_floor_side=16`; las
  caras pequeñas NO se descartan al nacer (`identity_keep_small_faces`): se
  conservan como evidencia de baja calidad y se pasean a sesión/pase.
- Banda gris: `identity_gray_margin_publish=0` por defecto; ya no basta un
  fotograma con margen amplio. Se exige confirmación de la misma pista
  (`identity_gray_min_obs=2`).
- Resolución tardía: una cara pequeña solo puede hacer `late_match` con
  consenso de la pista (`identity_small_face_consensus_obs=3`) y score de
  consenso (`identity_small_face_consensus_threshold=0.42`); una observación
  aislada sigue como tentativa/candidato.
- Consolidación: no fusiona si la mejor cara conocida del par (ledger) está
  por debajo de `consolidate_min_face_side=40`; evita fusiones sostenidas solo
  por embeddings de 30–55 px (origen de mezclas 30/43/70).

### Fotos HQ y restauración
- El stream ahora alimenta `motor/photo_queue`: guarda hasta
  `RF_STREAM_HQ_FRAMES=4` recortes de busto de la pista y encola el job en el
  contrato de `photo_worker` (PNG lossless + JSON con bbox/out). El worker
  único genera `<out>.hq` con MF-SR + Real-ESRGAN + GFPGAN y el panel lo ingiere
  por el contrato existente.
- `photo_worker` aplica control de identidad: compara el embedding de la cara
  restaurada con la original; si el coseno baja de
  `RF_PHOTO_IDENTITY_MIN_COS=0.35`, guarda la versión SR-only.
- `sr_mf_enabled` pasa a `True` por defecto (multi-frame fusiona varios frames
  del mismo pase antes del SR; reduce ruido/compresión).

### Métricas
- `embudo_pases` elige el `stream_status` del local correcto
  (`stream_status_viavalentia.json` para viavalentia) y admite `--status-file`.
- Nuevos contadores: `identity.small_face_kept`, `hq_queued` en
  `stream_status.json`.

## Pruebas

- `motor/tests/test_stream_camera_worker.py`: disparo temprano con un solo
  fotograma.
- `motor/tests/test_identity_service.py`: conservar caras pequeñas y consenso
  en resolución tardía.
- `motor/tests/test_embudo_pases.py`: status por local.
- `motor/tests/test_stream_hq_foto.py`: encolado HQ multi-frame del stream.
- `motor/tests/test_photo_worker.py`: fallback SR-only si deriva de identidad.

## Operación y rollback

- Flags `.env` reversibles: `RF_STREAM_EARLY_MOTION=0`,
  `RF_IDENTITY_KEEP_SMALL_FACES=0`, `RF_STREAM_HQ_ENABLED=0`,
  `RF_PHOTO_IDENTITY_CHECK=0`, `RF_CONSOLIDATE_MIN_FACE_SIDE=0`.
- Rollback de cámara: SQL inverso manual o backup de `camaras` del proyecto
  `cerraduras`/deploy. La migración es idempotente y solo toca los defaults.
- Rolls de datos (separar infiltradas, limpiar perfiles 24/30/37/43/70,
  fusionar duplicados 115→18, 117→7) se harán con backup y herramientas de
  reparación existentes tras validar el despliegue.

## Pendiente / siguiente iteración

- Ejecutar el piloto `probar_rtsp --profile main` en una cámara del hotel,
  medir CPU/latencia y decidir snapshot/stream principal bajo demanda.
- Banco etiquetado por tamaño/calidad para calibrar umbrales (fase 0 del plan).
- Backfill/reproceso masivo de fotos antiguas HQ bajo presupuesto de CPU.

## Correcciones 2026-12-16 (cámaras nuevas, carga y MF-SR diferido)

- **Migración `sql/2026-12-16-camaras-viavalentia-captura.sql`**:
  - actualiza las cámaras de viavalentia que hayan quedado en `3/80/220`
    (incluidas las 50–65 creadas después de la migración anterior);
  - pasa las cámaras del NVR `:557` de `streamType=main` (2560×1440) a
    `streamType=sub` (352×288) para no decodificar 16 streams principales en
    el proceso de captura;
  - cambia los defaults de `camaras` a `2/35/120`.
- **Reparto de CPU** (`deploy/systemd`):
  - `rf-stream` oficina `2-6`; `rf-stream-viavalentia` `7-9`; `rf-photo` `0-1`.
- **Salud** (`motor/core/stream_health.py`): p95 de inferencia ≥10 s o
  extremo a extremo ≥30 s marcan `degraded` (sin reinicio), para no mostrar
  `ok` con la inferencia atrasada.
- **Consolidación** (`motor/stream_runner.py`): lock por local
  `consolidate_<local>.lock`; un timeout de lock ya no imprime traceback.
- **MF-SR diferido** (`motor/stream_inference_worker.py`): la foto HQ se
  programa al publicar y se encola cuando la pista tiene ≥2 frames o vence
  `RF_STREAM_HQ_FLUSH_S`; así el worker usa MF-SR de verdad cuando la pista
  aporta varios fotogramas.
- **`late_match`**: además de las caras pequeñas, las caras ≥40 px con score
  no seguro exigen consenso de la pista (`RF_IDENTITY_LATE_MIN_OBS=2`).
- **Métrica** `small_face_kept`: cuenta caras de baja calidad conservadas
  (entre el piso absoluto y `identity_match_min_side`), no solo las que
  disparaban `R_SMALL_FACE`.
