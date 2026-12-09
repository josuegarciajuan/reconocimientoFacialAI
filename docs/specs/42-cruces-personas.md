# 42 — Asociación de cruces de línea con personas

Estado: implementado (2026-12-09).
Ámbito: `sql/2026-12-09-cruces-personas.sql`, `libs/cruces_personas.php`,
`libs/vinculos.php`, `vinculador.php`, `libs/avistamientos.php`, `ws.php`,
`motor/cruces.py`, `motor/core/stream_crossings.py`,
`motor/stream_camera_worker.py`, `motor/core/pipeline_contracts.py`,
`motor/stream_inference_worker.py`, panel de líneas y ficha de persona.

## 1. Problema

Un cruce de línea no sabía con certeza a qué persona pertenecía. El vínculo
histórico (`libs/vinculos.php`) atribuía la persona por **proximidad temporal**
(cámara + ventana de hasta 30 s). Cuando pasaban varias personas, o el
reconocimiento llegaba con retraso, el cruce podía quedar mal atribuido.

## 2. Principio

**Cero atribuciones falsas.** Solo se asigna una persona con evidencia
inequívoca; en caso contrario el cruce se muestra como:

- **No identificada**,
- **Asociación ambigua** (varios candidatos),
- **Pendiente** (aún sin procesar),
- **Asociación antigua sin verificar** (heredada del método temporal).

La relación principal es **cruce → avistamiento → persona actual**. Si el
avistamiento se identifica, se fusiona o se corrige más tarde, el cruce lo
refleja automáticamente.

## 3. Modelo de datos (`sql/2026-12-09-cruces-personas.sql`)

Migración aditiva e idempotente.

### `cruces_lineas` — columnas nuevas

| Columna | Uso |
|---|---|
| `avistamiento_id` | pase relacionado con el cruce |
| `capture_ts` | instante exacto (DATETIME(3)) |
| `event_id`, `frame_idx` | evento/fotograma de origen |
| `body_track_key` | pista corporal que cruzó (cámara:gen:track) |
| `body_x1_norm`…`body_y2_norm` | caja corporal normalizada |
| `estado_asociacion` | `pendiente`, `identificado_auto`, `no_identificado`, `ambiguo`, `identificado_manual`, `no_identificado_manual`, `legacy_sin_verificar` |
| `metodo_asociacion` | `body_track`, `espacio_temporal`, `manual`, `legacy_temporal` |
| `confianza_asociacion` | 0..1 |
| `motivo_asociacion` | texto explicativo |
| `asociacion_bloqueada` | 1 = decisión manual, no se sobrescribe |
| `asociado_en` | fecha de la decisión |

`persona_id` se conserva como caché de la persona efectiva (compatibilidad).

### `avistamiento_observaciones`

Una fila por fotograma con cara: caja facial y corporal normalizadas, pista
corporal, cámara, `capture_ts`, `event_id`, `frame_idx`. Es la evidencia que
permite relacionar el cruce (cuerpo) con la cara del mismo cuerpo aunque la
identificación llegue antes o después.

### `cruce_asignaciones_historial`

Toda decisión (auto, reconciliación, manual, migración) con antes/después,
origen, actor y motivo. Permite auditar y deshacer.

Las asociaciones históricas (persona puesta solo por cercanía temporal) se
marcan como `legacy_sin_verificar` y dejan de presentarse como ciertas.

## 4. Motor de asociación (`libs/cruces_personas.php`)

### Nivel A — misma pista corporal

Coincide `body_track_key` + cámara + ventana `RF_CROSSING_IDENTITY_TRACK_WINDOW_S`
(def. 15 s). Si hay varios avistamientos con **la misma persona** → se asocia
(confianza 1.0). Si las pistas apuntan a **personas distintas** → `ambiguo`.

### Nivel B — espacio-temporal

Sin coincidencia de pista: se usan las observaciones dentro de
`RF_CROSSING_IDENTITY_SPATIAL_WINDOW_S` (def. 1.5 s) cuya **cara cae dentro de la
caja corporal** del cruce (holgura `RF_CROSSING_IDENTITY_BODY_MARGIN`). Candidato
único → se asocia (confianza 0.80). Varios → `ambiguo`.

### Nunca por tiempo solo

Si no hay evidencia espacial, el cruce queda `no_identificado`. El antiguo
margen temporal de 30 s ya no atribuye personas.

### Reconciliación

- `cruces_reconciliar_cercanos()`: tras ingerir un avistamiento, revisa cruces
  recientes de esa cámara.
- `cruces_reconciliar_pendientes()`: pasada periódica del `vinculador.php`
  sobre los cruces revisables de los últimos `RF_CROSSING_IDENTITY_RECONCILE_DAYS`
  (def. 30). No toca decisiones manuales.

## 5. Motor Python

- `CrossingEvent` incluye `track_id`, `bbox` y `frames`.
- `CameraCrossingTracker` produce `StreamCrossing` con `uid`, `body_track_key`,
  `body_bbox_norm` y `frame_idx`, y expone `active_tracks()`.
- `FrameCandidate` transporta `body_tracks` (pistas activas del fotograma).
- `stream_inference_worker`: cada cara se asocia a **un único** cuerpo (centro
  dentro de la caja, 10 % de holgura); si hay 0 o >1, no se asocia. El sidecar
  incluye `capture_ts`, `frame_idx`, `body_track_key`, `body_bbox` y `face_bbox`.
- `ws.php guarda_cruce_v2`: persiste el cruce con su pista/caja y estado
  `pendiente`; hay fallback a `guarda_cruce` si el endpoint no existe.

## 6. Panel

- Listado de cruces: columna **Persona** con enlace y distintivo (`Auto`,
  `Manual`, `Sin verificar`) o el estado explícito (`No identificada`,
  `Asociación ambigua`, `Pendiente`). Filtro por identificación y por persona.
- Corrección manual inline (`acciones_ajax.php`): asignar persona, marcar como
  no identificable o devolver a automático; con CSRF, motivo obligatorio,
  historial y bloqueo.
- Ficha de persona: cuenta y lista cruces con **persona efectiva** (manual manda;
  si no, identidad actual del avistamiento).

## 7. Configuración

| Constante | Env | Def. |
|---|---|---|
| `CONFIG_CRUCE_IDENTIDAD_ENABLED` | `RF_CROSSING_IDENTITY_ENABLED` | 1 |
| `CONFIG_CRUCE_IDENTIDAD_TRACK_WINDOW_S` | `RF_CROSSING_IDENTITY_TRACK_WINDOW_S` | 15 |
| `CONFIG_CRUCE_IDENTIDAD_SPATIAL_WINDOW_S` | `RF_CROSSING_IDENTITY_SPATIAL_WINDOW_S` | 1.5 |
| `CONFIG_CRUCE_IDENTIDAD_BODY_MARGIN` | `RF_CROSSING_IDENTITY_BODY_MARGIN` | 0.10 |
| `CONFIG_CRUCE_IDENTIDAD_MIN_CONFIDENCE` | `RF_CROSSING_IDENTITY_MIN_CONFIDENCE` | 0.80 |
| `CONFIG_CRUCE_IDENTIDAD_RECONCILE_DAYS` | `RF_CROSSING_IDENTITY_RECONCILE_DAYS` | 30 |

`RF_CROSSING_IDENTITY_ENABLED=0` desactiva la reconciliación sin tocar la
detección de cruces.

## 8. Limitaciones conocidas

- Una persona que cruza **de espaldas** sin haberse visto antes ni después no se
  puede identificar: queda `no_identificado`, que es el comportamiento buscado.
- La asociación depende de que el detector de caras procese algún fotograma del
  pase y de que la pista corporal siga viva; si no, queda sin identificar.
- Los cruces históricos solo se reasocian cuando existe evidencia moderna; no se
  reanalizan vídeos automáticamente.

## 9. Pruebas

- `php tests/cruces_personas_test.php` — geometría y persona efectiva.
- `php tests/vinculos_test.php` — solape/margen (sin cambios).
- `php tests/avistamientos_test.php` — contrato del sidecar.
- `python3 -m pytest motor/tests/test_cruces.py motor/tests/test_stream_crossings.py tests/test_stream_inference_worker.py`
