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
| P3 | Fotos del cruce guardadas con retardo (se captura segundos después) | Guardar el fotograma más cercano a la línea entre los dos que enmarcan el cambio de lado (se elige al primer aviso y se conserva hasta confirmar el cruce). |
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
  `coordenadas_linea`. Se refrescan cada 30 s; una línea nueva/editada empieza a
  detectar sin reiniciar el servicio y **todas las líneas se evalúan en cada
  fotograma** (no cada 30 s: el refresco es solo de configuración).
- **Detección**: un único `CrossingEngine` por cámara (un MOG2 y un tracking
  comunes) evalúa todas sus líneas. Antes había un MOG2 por línea.
- **Coordenadas canónicas**: las líneas viven en el lienzo del panel
  (`CANVAS_WIDTH × CANVAS_HEIGHT` = 750×562). `scale_line_to_frame()` las lleva
  a la resolución del fotograma y `point_to_canvas()` devuelve el cruce al
  lienzo. Así `x_cruce`/`y_cruce`, la foto y el segmento dibujado coinciden.
- **Segmento finito**: el cruce solo cuenta si ocurre entre los extremos
  dibujados (con `RF_CRUCE_SEGMENT_MARGIN`, por defecto 10 px de lienzo). Ya no
  se acepta la prolongación infinita de la recta.
- **Histéresis por lado estable**: se fija el lado cuando el objeto supera
  `hysteresis` a cada lado; un cruce exige cambiar de lado estable **y
  mantenerse `RF_CRUCE_STABLE_CONFIRM` lecturas seguidas** (2 por defecto), de
  modo que un pico aislado del bounding box no cuenta como paso.
- **Dedup de eventos por línea**: un cruce por línea y ventana
  `RF_CRUCE_DEDUP_SECONDS` (2 s por defecto). Con 1-2 fps reales un mismo cuerpo
  se fragmenta en varios blobs (y su reflejo en un cristal) que cruzan la línea
  proyectando en puntos muy distintos, incluso en los extremos, así que el
  criterio fiable es temporal, no de distancia. `RF_CRUCE_DEDUP_RADIUS` (0 =
  sin límite) permite además exigir cercanía si se quiere separar personas
  simultáneas en líneas largas.
  - `RF_CRUCE_DEDUP_MODE` (`time` por defecto): `time` mantiene el
    comportamiento anterior (un evento por línea y ventana temporal, sin mirar
    la posición). `spatial` añade criterio espacial: dentro de una ventana
    corta (`0,3 s`, acotada por `RF_CRUCE_DEDUP_SECONDS`) un evento solo se
    descarta si el anterior está en el mismo cuerpo: bboxes solapadas o
    contenidas (`intersección / área menor ≥ 0,3`) o punto de cruce a menos de
    `RF_CRUCE_DEDUP_WIDTH_FACTOR × RF_CRUCE_PERSON_WIDTH_PX` a lo largo de la
    línea (en px del lienzo) con cajas cercanas. Sin solape espacial, dos
    personas separadas lateralmente (p.ej. 0,5 m) o en el tiempo (~0,5 s)
    generan dos eventos.
  - `RF_CRUCE_PERSON_WIDTH_PX` (60 px de lienzo): ancho de referencia de una
    persona a lo largo de la línea.
  - `RF_CRUCE_DEDUP_WIDTH_FACTOR` (0,6): fracción del ancho anterior que se
    considera "mismo cuerpo" a lo largo de la línea.
  - `RF_CRUCE_DEDUP_RADIUS` sigue aplicándose solo en modo `time`.
  - **Fase 2 (todas las flags con default seguro; producción no cambia si no
    se activan)**:
    - `RF_CRUCE_DILATE_ITER` (2): iteraciones de dilatación de la máscara.
    - `RF_CRUCE_CLOSE_VERTICAL` (0): cierre morfológico vertical `(1,3)` en vez
      del kernel `3×3`, para no unir dos siluetas laterales.
    - `RF_CRUCE_SPLIT` (0): parte blobs anchos que tocan la zona de una línea
      (`> 1.5 × person_width_px` proyectado, zona de 5 anchos para conservar
      historial con pocos fps). Usa valles del perfil a lo largo de la línea y
      si no `distanceTransform` (cabezas/hombros). Cada parte se emite como
      candidato independiente; se descartan partes `< area_min`, con anchura
      mínima `< 0.5 × person_width_px` y más de `RF_CRUCE_SPLIT_MAX` (3). Los
      blobs lejos de toda línea no se parten.
    - `RF_CRUCE_GROUP_COUNT` (0) y `RF_CRUCE_GROUP_MAX` (4): si un blob sigue
      `> 1.5 × person_width_px` tras el split, estima
      `n = round(w_proj / person_width_px)` cruces de la misma dirección con
      puntos repartidos sobre el ancho del blob; los eventos salen con
      `group_member=True` y `estimated=True` (propagados a `StreamCrossing`)
      para que la asociación cara-cruce no los trate como un mismo cuerpo.
    - **Anchura aprendida por línea**: los pasos aislados (sin otro track a
      menos de `1.5 ×` la anchura proyectada, caja no anómala) alimentan una
      mediana móvil de 200 muestras por `line_id`; con `>= 20` muestras
      sustituye a `RF_CRUCE_PERSON_WIDTH_PX` en el dedup espacial, split y
      conteo. `RF_CRUCE_WIDTH_STATE` (vacío = solo memoria) permite persistirla
      en un JSON bajo `data/` con escritura atómica y tolerante a errores.
    - `stats()` añade `split_blobs`, `group_crossings`, `person_width_px` (por
      línea) y `width_samples`; la suite sintética admite `--split`,
      `--group-count`, `--dilate`, `--close-vertical`, `--split-max` y
      `--group-max`.
- **Cooldown por track**: un mismo track no vuelve a cruzar la misma línea en
  `RF_CRUCE_TRACK_COOLDOWN` (60 s). Evita que una persona sentada o parada junto
  a la línea registre cruces repetidos por oscilación del bbox; un paso real
  llega con un track nuevo.
- **Fase lógica (2026-12-17, detrás de flags; defaults = comportamiento
  histórico)**:
  - `RF_CRUCE_POINT` (`center` | `feet`, por defecto `center`): punto del
    cuerpo usado para lado/histéresis/intersección y pertenencia al segmento.
    `feet` usa el centro de la base inferior del bbox en el lienzo
    (`y + 0.85·h`), útil cuando la línea está dibujada en el suelo y el torso
    cruza desplazado fuera del segmento. El `bbox` del evento no cambia.
  - `RF_CRUCE_TRAJECTORY_CONFIRM` (`0`): si el punto anterior y el actual están
    en lados opuestos y ambos fuera de la histéresis, y la trayectoria entre
    ellos corta el segmento, el cruce se acepta en esa misma lectura sin
    esperar `RF_CRUCE_STABLE_CONFIRM` lecturas. La evidencia
    (`pending_frame`) se mantiene coherente.
  - `RF_CRUCE_CONFIRM_ON_DEATH` (`0`) y
    `RF_CRUCE_CONFIRM_ON_DEATH_MIN_FRAMES` (`3`): al morir un track por TTL, si
    tiene un cambio de lado pendiente (`pending_side`/`pending_n >= 1`), su
    trayectoria desde el aviso hasta el último punto cruza el segmento y el
    track observó al menos `MIN_FRAMES`, se emite el cruce con la misma lógica
    normal (validaciones, cooldown, dedup, contadores).
  - `RF_CRUCE_SEED_SIDE` (`0`): al nacer el track (primer fotograma) y cuando
    `prev == 0`, fija el lado estable con el signo de `dist` aunque esté dentro
    de la banda de histéresis (si `dist == 0` no fija). Evita perder el primer
    cruce de quien nace sobre la línea; la banda sigue filtrando el rebote.
  - `RF_CRUCE_COOLDOWN_MODE` (`track` | `directional`, por defecto `track`):
    `track` mantiene el bloqueo total por 60 s. `directional` bloquea solo el
    mismo sentido; el sentido contrario se permite antes si el punto del nuevo
    cruce está a `RF_CRUCE_COOLDOWN_MOVE_FACTOR` (`2.0`, por defecto) ×
    `person_width_px` del último cruce o si ya pasó `RF_CRUCE_TRACK_COOLDOWN`.
  - **Banco sintético**: nuevos escenarios `sale_de_plano_tras_cruzar`,
    `entra_se_para_y_sale_rapido`, `nace_en_la_linea`, `linea_suelo_torso` y
    `hoja_puerta_ruido` (informativo), evaluados a 2,5 y 8 fps; la lista de fps
    base incluye 2,5. `motor/eval_cruces_suite.py` admite `--point`,
    `--trajectory-confirm`, `--confirm-on-death`,
    `--confirm-death-min-frames`, `--seed-side`, `--cooldown-mode` y
    `--cooldown-move-factor`.
- **Tracking con pocos fps**: además del IoU, se asocia por distancia entre
  centroides y similitud de tamaño, con tolerancia proporcional al tiempo entre
  frames. Personas rápidas con cajas sin solape siguen siendo el mismo track.
- **Efectos** (solo `authority`): foto en
  `motor/fotos_lineas/<linea_id>/<uid>.jpg` y registro en `cruces_lineas` vía
  `ws.php guarda_cruce`, desde una cola dedicada (`CrossingWriter`) para no
  bloquear la captura. En `shadow` solo se cuentan.
- **Marcas**: cada cruce llama a `CameraWorker.mark_crossing()`, así el evento
  de movimiento conserva evidencia y clip aunque la cara llegue después.
- **Calibración**: `RF_CRUCE_AREA_MIN`, `RF_CRUCE_MIN_TRACK_FRAMES`,
  `RF_CRUCE_VAR_THRESHOLD` y `RF_CRUCE_SEGMENT_MARGIN` se aplican también en el
  pipeline clásico (`CrossingConfig.from_env`).
- **Métricas**: `stream_status.json` publica `crossings` con `total`, `saved`,
  `errors`, `pending`, `dropped`, `rejected_outside_segment`,
  `rejected_short_track`, `rejected_static`, `rejected_dedup`, `by_camera` y
  `by_line`. El motor expone además `rejected_dedup_time` y
  `rejected_dedup_space` (`rejected_dedup` es la suma de ambos) y la suite
  sintética `motor/eval_cruces_suite.py` compara la línea base (`--mode time
  --baseline`) con `--mode spatial`.
- **Control**: `--no-crossings` desactiva la detección en `rf-stream`.

Estado en producción (2026-12-07): con `authority` activo y 8 líneas, el primer
conector detectaba sobre coordenadas incorrectas (lienzo tratado como frame) y
sobre la recta infinita; producía falsos cruces fuera del segmento y no veía los
pasos reales. Esta sección documenta la corrección completa.

## Nota 2026-12-15 — dirección → entrada/salida
La `direccion` de un cruce (1 | 2) ya no se interpreta por cámara: cada línea
configurada en un local en modo "líneas" declara qué dirección es ENTRADA
(`acceso_lineas.direccion_entrada`); la contraria es SALIDA. Ver
`docs/specs/49-acceso-por-camaras-o-lineas.md`.
