# Spec 03 — Cruces de línea

> Estado: aprobado (Fase 0). Se implementa en Fase 2. Sustituye la lógica embebida en `procesa_videosV6.py` (y el legacy `cruza_lineas*.py`, a eliminar).

## 1. Objetivo

Detectar cuándo un objeto cruza una línea virtual dibujada sobre la imagen de una cámara,
registrando dirección y foto del cruce, **sin falsos positivos por luz ni duplicados** por
pasos cercanos.

## 2. Comportamiento actual (a mantener)

- Las líneas se definen en `lineas` (camara_id, x1,y1,x2,y2) desde el panel.
- El análisis corre dentro del procesamiento de vídeo (`procesa_videosV6.py`): sustracción
  de fondo (MOG), contornos sobre el área de la línea, dos "gatillos" (X1_1/X2_1) para
  detectar dirección, debounce temporal, y guardado de foto + `guarda_cruce` en BD.

## 3. Problemas a resolver (Fase 2)

| # | Problema | Solución |
|---|---|---|
| P1 | Falsos positivos por cambios de luz (contornos grandes sin objeto) | Filtrar por área mínima + ratio de aspecto + persistencia temporal mínima del contorno. |
| P2 | Cruces duplicados (un mismo paso genera varios registros) | Debounce robusto por objeto: seguimiento del contorno (tracking simple IoU) en vez de solo tiempo global. |
| P3 | Fotos del cruce guardadas con retardo (se captura segundos después) | Capturar el frame en el instante del gatillo (frame congelado del buffer). |
| P4 | Parámetros mágicos dispersos | Config centralizada (dataclass) por cámara, calibrada con vídeos reales grabados. |

## 4. Diseño propuesto

1. **Módulo propio** `motor/cruces.py` (extraído de `procesa_videosV6.py`), testeable.
2. Pipeline por frame sobre el área de la línea:
   - MOG → umbral → morfología (open/close/dilate).
   - Contornos; filtro área mínima (`MinimoContorno`) + ratio de aspecto.
   - **Tracking ligero**: centroide + IoU para asociar el contorno entre frames.
   - Al cruzar la línea: gatillo único por objeto; dirección por orden de cruce de los
     extremos (A→B / B→A).
3. Salida: `cruces_lineas` (BD) + foto en `motor/fotos_lineas/<linea_id>/<uid>.jpg` con el
   frame exacto del cruce.
4. Harness de calibración: `motor/eval_cruces.py` corre sobre vídeos grabados y reporta
   cruces detectados para ajustar umbrales.

## 5. Criterios de éxito

- [ ] 1 cruce por paso real (sin duplicados).
- [ ] Cambios de luz no generan cruces.
- [ ] Dirección correcta en entrada/salida.
- [ ] Foto del cruce coincide con el instante del paso.
- [ ] Calibración reproducible sobre vídeos de test (comando documentado).

## 6. Cruces en el pipeline de stream (authority)

Cuando `RF_STREAM_MODE=authority`, el motor no analiza clips: `rf-stream`
(`motor/stream_runner.py`) lee RTSP en directo y el pipeline clásico
(`rf-detector`/`procesa_video.py`) queda apagado. La detección de cruces se
ejecuta entonces sobre los fotogramas vivos con `motor/core/stream_crossings.py`:

- **Líneas**: se cargan por cámara con `ws.php listado_lineas` +
  `coordenadas_linea`, igual que el pipeline clásico. Se refrescan cada 5 min
  (una línea dibujada en el panel empieza a detectar sin reiniciar el servicio).
- **Detección**: un `CrossingDetector` (MOG2 + tracking) por línea sobre el
  fotograma reducido del stream (`--resize`, 0.5 por defecto). `area_min`,
  `area_max` y `hysteresis` se escalan con la resolución para conservar el
  mismo criterio que a resolución completa.
- **Coordenadas**: el evento se devuelve en píxeles del fotograma ORIGINAL, de
  modo que `x_cruce`/`y_cruce` y la foto coinciden con lo dibujado en el panel.
- **Efectos** (solo `authority`): foto en
  `motor/fotos_lineas/<linea_id>/<uid>.jpg` y registro en `cruces_lineas` vía
  `ws.php guarda_cruce`, con el mismo contrato que `procesa_video.py`. En
  `shadow` solo se cuentan (no se escribe evidencia).
- **Marcas**: cada cruce llama a `CameraWorker.mark_crossing()`, así el evento
  de movimiento conserva evidencia y clip aunque la cara llegue después.
- **Calibración**: `RF_CRUCE_AREA_MIN`, `RF_CRUCE_MIN_TRACK_FRAMES` y
  `RF_CRUCE_VAR_THRESHOLD` se aplican también en el pipeline clásico
  (`CrossingConfig.from_env`).
- **Control**: `--no-crossings` desactiva la detección en `rf-stream` (ahorro de
  CPU); el estado del runner publica `crossings.total/saved/errors/by_camera`.

Estado en producción (2026-12-07): con `authority` activo y 8 líneas
configuradas, los cruces quedaban a 0 porque el detector solo estaba conectado
al pipeline clásico. Esta sección documenta la conexión que lo corrige.
