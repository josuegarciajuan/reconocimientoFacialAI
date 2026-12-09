# 41 — Objetos confirmados, evidencia combinada y simultaneidad demostrable

Estado: **implementado** (2026-12-09).
Motivo: nueva muestra de visitantes etiquetada por el operador. Además de los
duplicados de personas, apareció un caso distinto: **una fotografía enmarcada
sobre una mesa** se detectó como cara y creó varias identidades de la misma
imagen inmóvil.

## Diagnóstico de la muestra

| Caso | Evidencia medida | Causa |
|---|---|---|
| Jack 6, 18, 25, 27 | 18↔27 = 0,660; 25↔27 = 0,728; **sin galería** las tres | La consolidación enumeraba solo `face_enc_v2` |
| Jack 6↔25 | 0,646 por evidencia, 0,142 con la galería | La evidencia se usaba **solo si la galería estaba vacía** |
| Foto 14, 16, 17 | Objeto inmóvil; 14↔17 = 0,619 | Nada distingue "objeto" de "persona" antes de crear identidad |
| Davi 12↔13 | 0,361 de similitud, **bloqueado** 16 s después | El bloqueo trataba "posiciones distintas" como simultaneidad |
| Anto 21/22/23 | 0,079–0,296; 22↔23 bloqueado a 5 s | Idem + embeddings poco representativos |
| Fichas confirmadas | `confirmada` con `poses=1` y "por tiempo" en el log | El plazo duro fabricaba certeza |

## Cambios

### A. Enumeración unificada de identidades (`motor/consolidar_nacidos.py`)

- `_identity_codes()`: galería ∪ ledger de evidencia. Una ficha con foto y
  evidencia pero sin `face_enc_v2` **existe** para la consolidación.
- `_encodings_for()`: combina galería y evidencia (topes por fuente y
  deduplicación a coseno 0,995 para que 80 fotogramas de una toma no dominen).
- `_dedupe_encodings()` y `_evidence_persons()` con caché por (mtime, tamaño).
- `_dup_groups_all()`: grupos por centroide sobre galería ∪ evidencia
  (enlace completo, sin transitividad).
- `_groups_from_pairs()` acepta el conjunto conocido, no solo las personas del
  store.
- La cola **no** expulsa una ficha por `store.person(cod) is None`: solo si no
  existe ni en galería ni en evidencia.
- La comprobación de robustez usa la mejor fila del par, no `enc[0]` (con una
  primera plantilla antigua, Jack 6 daba 0,14 y se descartaba).

### B. El plazo duro ya no confirma por reloj

`tentative_ok` exige poses suficientes o `RF_PENDING_CONFIRM_MIN_OBS` pases.
Sin evidencia suficiente, al llegar al plazo la ficha se marca `escalated`,
**sigue en la cola** y queda tentativa para revisión. Antes se confirmaba como
definitiva con `poses=1` y salía de la consolidación, justo cuando el duplicado
se podía fusionar.

### C. Simultaneidad demostrable (`motor/core/continuity.py`)

`blocking_pairs()` solo bloquea cuando la coexistencia es **demostrable**:

1. **Mismo fotograma** (`event_id` + `frame_idx`) con cajas distintas: dos caras
   en una imagen son dos cuerpos. Bloqueo **duro**, no lo levanta ninguna
   similitud.
2. **Casi simultáneo**: misma cámara, `|Δt| <= RF_CONTINUITY_BLOCK_MAX_DT_S`
   (default 2 s) y posiciones claramente distintas. Bloqueo **blando**, que sí
   puede levantar una continuidad verificada.

Un desplazamiento de 16 s en posiciones distintas ya no bloquea (Davi 12↔13):
es información desconocida, no una contradicción física.

Además, el ledger guarda `capture_ts`, `event_id`, `frame_idx` y `session_key`:
la continuidad usa el instante de **captura**, no el de publicación (las
publicaciones tardías desplazaban la evidencia decenas de segundos).

### D. Objetos confirmados (`motor/core/object_registry.py`)

Registro por instancia y cámara de regiones donde hay un objeto conocido:

- `motor/object_registry/<local>.json` con `{id, camera_id, bbox_norm, label,
  confirmed_by, created, expires, enabled, note}`.
- Una detección cuyo **centro** cae en una región confirmada y activa **no crea
  identidad nueva**: se revierte la provisional, se escribe una fila en
  `motor/object_evidence/<local>.jsonl` y se incrementa `objects_suppressed`.
- El filtro se evalúa en `_apply_decision`, el único punto donde se publica una
  identidad. **No** basta comprobarlo en el camino inmediato: una foto inmóvil
  suele resolverse como decisión **tardía** de sesión caducada
  (`defer` → `pending` → `_apply_decision`), y esa vía creaba las identidades
  duplicadas. `Observation` lleva `frame_w`/`frame_h` para poder normalizar el
  bbox también en la publicación tardía.
- Verificado con datos reales: reconstruyendo el store **sin** las fichas 14/16/17
  y reinyectando su propio embedding/bbox, las tres se resuelven como tardías y
  la decisión final es `object` con **cero** publicaciones.
- **Un match seguro a una identidad existente se publica igual**: una persona
  real que pasa delante del marco no se pierde.
- Sin regiones registradas no cambia nada (`RF_OBJECT_REGISTRY_SUPPRESS=1` es
  inocuo por defecto).
- Revocable en caliente (caché de 30 s): si se mueve la cámara o se retira el
  objeto, se desactiva la región.

CLI: `motor/objetos.py add|list|revoke` (coordenadas en píxeles, se normalizan).

### E. Publicación con sidecar (`motor/stream_inference_worker.py`)

El sink escribía el JPEG pero **no** el sidecar de avistamiento (spec 37), así
que la ingesta caía siempre al camino clásico: sin `avistamiento_id` y sin
estado tentativo. Ahora:

- `build_sidecar()` genera el contrato (clave idempotente, tiempos de captura,
  calidad, estado `tentativo`/`asignado`).
- El sidecar se escribe **antes** del JPEG y de forma atómica.
- `clasificadorV2.php` archiva el sidecar ya ingerido en
  `motor/avist_sidecar/<local>/` (sin huérfanos en `motor/caras`).

### F. Fusiones que no borran (`motor/consolidar_nacidos.py`)

`_merge_bd()` ya no hace `DELETE FROM personas`. Usa la semántica de
`IdentityDB`:

- ambas filas existen → `fusionar(src, dst)`: origen `estado='fusionada'` +
  movimientos con historial;
- solo existe el origen → `renombrar_cod()` (no se borra la fila);
- el ledger de evidencia de `src` se re-etiqueta a `dst` (antes quedaba
  apuntando a un código inexistente);
- si la BD no responde, la galería se fusiona igual y el journal anota
  `bd="error"` para reconciliar; nunca se borra nada.

## Flags

| Flag | Default | Efecto |
|---|---:|---|
| `RF_CONSOLIDATION_USE_EVIDENCE` | 1 | Evidencia además de la galería |
| `RF_CONSOLIDATION_EVIDENCE_MAX` | 8 | Vectores de evidencia por ficha |
| `RF_CONSOLIDATION_GALLERY_MAX` | 0 (todos) | Vectores de galería por ficha |
| `RF_PENDING_CONFIRM_MIN_OBS` | 2 | Pases mínimos para confirmar |
| `RF_CONTINUITY_BLOCK_MAX_DT_S` | 2.0 | Ventana de "casi simultáneo" |
| `RF_OBJECT_REGISTRY_SUPPRESS` | 1 | Activar supresión de objetos |
| `RF_OBJECT_REGISTRY_MARGIN` | 0.02 | Holgura de la región (fracción) |

## Operación

```bash
# Marcar la foto enmarcada (píxeles del fotograma de esa cámara)
motor/venv/bin/python motor/objetos.py add --local 1 --cam 24 \
    --bbox 672,324,864,486 --frame 1920x1080 \
    --label foto_enmarcada --nota "marco sobre la mesa"

motor/venv/bin/python motor/objetos.py list --local 1
motor/venv/bin/python motor/objetos.py revoke --local 1 --id <id>
```

## Limitaciones

- El filtro de objetos es **contextual y humano**: no es anti-spoofing pasivo.
  No detecta una foto que aparezca en otra mesa ni una pantalla nueva.
- No se resuelven por umbral los embeddings poco representativos (Anto 22/23);
  necesitan mejor captura o más evidencia.
- La reconciliación histórica de los datos actuales (marcar las fichas 14/16/17
  como objeto, fusionar Jack/Davi) es una operación **aparte** y requiere
  aprobación explícita: este cambio solo corrige el comportamiento futuro.

## Pruebas

- `test_objetos_evidencia_sidecar.py` (17): evidencia combinada con galería,
  flag que la desactiva, enumeración unificada, grupo con fichas solo-evidencia,
  cola que conserva fichas sin galería, bloqueo por mismo fotograma,
  desplazamiento de 16 s que no bloquea, registro de objetos (dentro/fuera/otra
  cámara/revocado/validación), sidecar (tentativa/asignado/escritura antes del
  JPEG) y `renombrar_cod` sin `DELETE`.
- Suite completa: **1431 passed, 1 skipped**.
