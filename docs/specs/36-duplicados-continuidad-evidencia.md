# 36 — Duplicados por corte de pista: continuidad espaciotemporal y evidencia de pases

Estado: implementado y desplegado 2026-12-07 (fusión por continuidad **activa**;
escalera de nacimiento en sombra y runner-up apagado hasta medir).

Despliegue del 2026-12-07 (producción `mail`): el barrido fusionó solo el
duplicado de Paco (`LbFW40…` → `01rbA8…`, `merge_continuity`, con snapshot) a
los 30 s del arranque; las fichas de Cristóbal (`LUdjuk…` y `DGGuMi…`) se
fusionaron en `saHayD…` con `op="merge_manual"` tras confirmarlo el usuario.
Resultado: 8 fichas → 6 en la misma jornada.
Ámbito: `motor/core/continuity.py` (nuevo), `motor/core/identity_evidence.py`
(nuevo), `motor/core/config.py`, `motor/core/identity_service.py`,
`motor/core/stream_cascade.py`, `motor/stream_inference_worker.py`,
`motor/consolidar_nacidos.py`, `motor/stream_runner.py`,
`motor/local_publication_sink.py`.

## Síntoma

En producción (`mail`, 8-9 identidades, 2026-12-07 13:05-13:41) se seguían
creando fichas duplicadas de la misma persona:

- fichas BD 2, 4 y 8 = Cristóbal;
- fichas 3 y 5 = Paco.

La consolidación existente no las fusionaba: `dup_groups` exige centroides
>= 0,35 y estos pares dan 0,19-0,33; la cola confirmaba "persona NUEVA
definitiva" con `poses=1` a los 3-8 minutos, antes de que hubiera evidencia
suficiente para fusionar.

## Medición (solo lectura, producción `mail`)

Fuente: ledger `motor/stream_published/1.jsonl` (192 filas) y galería
`motor/bbdd_reconocimiento/1/face_enc_v2`.

### Coseno de la galería actual

| Par | Coseno mutuo |
|---|---:|
| Duplicados 2↔4 | 0,23 |
| Duplicados 2↔8 | 0,20 |
| Duplicados 4↔8 | 0,19 |
| Duplicados 3↔5 | 0,33 |
| **Personas distintas (máx. de la muestra)** | **0,16** |
| Personas distintas (banco previo, p99 impostor) | 0,15 |

Umbral de match vigente: `centroid_match_threshold=0,32`; suelo de nacimiento
`centroid_new_low_floor=0,20`. Varias fichas nacen con 0,20-0,25 (ficha 8:
yaw −50 / pitch −65; ficha 5: yaw −51; ficha 4: lado 41 px, det 0,55, pitch −35).

### Patrón: corte de pista en la misma cámara

Para cada par de fichas, en la misma cámara y con |Δt| ≤ 60 s:

| Par | Pases en el mismo punto (distancia/lado, IoU) | Δt (s) | Distancia MÍNIMA entre centros / lado | Interpretación |
|---|---|--:|---:|---|
| **3↔5 (duplicado)** | **0,02-0,30 lados, IoU 0,36-0,64** | **26-44** | **0,02** | Mismo cuerpo, mismo sitio |
| 1↔2 (distintas) | — | — | 8,35 | Dos cuerpos a la vez |
| 1↔4 (distintas) | — | 8,7 | 8,75 | Dos cuerpos a la vez |
| 1↔8 (distintas) | — | 7,2 | 8,06 | Dos cuerpos a la vez |
| 3↔4 (distintas) | — | 9,0 | 2,97 | Dos cuerpos a la vez |

Dos consecuencias que solo se ven con los datos reales:

1. **La ventana no puede ser de 10 s.** La primera versión usó 20 s porque el
   `max` del par 3↔5 estaba a 9,9 s; los pases que de verdad coinciden en el
   sitio están a **26-44 s** (el tracker guarda 8 s entre pases de una misma
   pista). Con 20 s el caso real no se detectaba. Ventana final: **60 s**.
2. **Bloquear por "algún pase lejos" es un fallo.** La primera versión de
   `blocking_pairs` bloqueaba el par si existía UN pase en posiciones distintas:
   eso bloqueaba justo el corte de pista (la misma persona, andando, tiene pases
   próximos en el tiempo y separados en la imagen). El bloqueo exige ahora que
   el par **nunca** haya aparecido en el mismo punto dentro de la ventana.

La guarda anterior `cooccurring_pairs` bloqueaba CUALQUIER par de personas en la
misma cámara a <= 6 s sin mirar la posición: confundía "dos cuerpos a la vez"
con "un mismo cuerpo en dos pases".

### Suelo biométrico: centroides, no el `second` del pase

El ledger histórico no trae `second_person`, y el coseno de una sola foto de
nacimiento (0,20-0,25) es demasiado ruidoso. El barrido usa el **coseno de
centroides de las galerías**: 3↔5 = **0,33**; impostor limpio 1↔6 = **0,16**.
Umbral `continuity_min_cos = 0,20`. Sin esa biometría, la posición sola nunca
fusiona (una persona puede salir por la puerta y entrar otra 30 s después al
mismo sitio).

### Capas descartadas (con medición)

- **Silueta**: `silhouette_sim` entre personas DISTINTAS llega a 0,98 (1↔3);
  los duplicados dan 0,84-0,92. No discrimina: NO se usa como evidencia.
- **Torso**: devuelve score 0,0 en la mayoría de nacimientos
  (`ropa_caducada` es en realidad similitud 0). No se usa como requisito.

## Reglas nuevas

1. **Continuidad espaciotemporal** (`motor/core/continuity.py`, funciones puras):
   dos pases son el mismo cuerpo si están en la misma cámara, |Δt| <= 60 s y la
   posición es compatible (`same_place`: distancia <= 0,5 lados de cara **o**
   IoU >= 0,30). Un enlace (`continuity_links`) exige además un coseno de
   centroides >= 0,20 (3↔5 = 0,33; impostor limpio 1↔6 = 0,16). Es evidencia
   FÍSICA: un cuerpo no está en dos sitios a la vez, pero sí puede volver.
2. **Bloqueo por coexistencia real** (`blocking_pairs`): un par se bloquea solo
   si, dentro de la ventana, NUNCA apareció en el mismo punto de la imagen
   (distancia mínima > 0,5 lados e IoU < 0,30 en todos sus pases cercanos). Un
   corte de pista nunca se bloquea. `motor/core/feedback.py::cooccurring_pairs`
   NO se toca (lo usa el clasificador legacy).
3. **Escalera previa al nacimiento** (`StreamCascade.birth_check`): si ningún
   candidato es `match` biométrico pero el top está en continuidad física con un
   pase reciente de la MISMA persona en la misma cámara, su coseno >= 0,18 y es
   el único plausible (margen >= 0,05 frente al 2º o 2º bajo el suelo), se asigna
   con `assigned_by="continuity"` en vez de crear ficha. En `active` el worker
   revierte la provisional y confirma la sesión en esa persona.
4. **Ledger de evidencia** (`motor/identity_evidence/<local>.json`): cada pas
   aplicado guarda ts, cámara, evento, bbox, lado, pose, yaw/pitch, score,
   segundo + `second_person` y el embedding (float16 → base64). Cap 80 por
   persona que NUNCA descarta el pase de nacimiento (`kind="birth"`). Se escribe
   atómico (tmp + `os.replace`) bajo lock; cualquier error degrada (nunca rompe
   el stream).
5. **`second_person` publicado**: `IdentityDecision` y el ledger de publicación
   ya dicen A QUIÉN apunta el segundo (antes solo el número). Base para medir un
   "parecido persistente" (ficha 4 -> 2 con 0,17-0,28; ficha 3 -> 5 con
   0,26-0,41).
6. **Consolidación** (`sweep_groups`): además de `dup_groups`, fusiona grupos
   de `continuity_links` (`op="merge_continuity"`) y, si se activa, de segundo
   persistente (`op="merge_runnerup"`, >= 3 pases con el mismo `second_person` y
   `second >= 0,17`, con guarda anti-encadenamiento). Destino: `canonical_member`;
   snapshot + journal reversibles.
7. **Confirmación de provisionales** (`run_once`): una ficha con
   `poses < pending_min_poses` no se confirma como nueva antes de
   `pending_tentative_s` (30 min), aunque se agoten intentos o venza
   `confirm_after_s`; se mantienen los plazos duros para no dejar nada colgando.
   Un intento solo cuenta si la galería o la evidencia cambiaron desde el último
   (`last_gallery_n` / `last_evidence_n`).
8. **Barrido más frecuente con identidades jóvenes**: si
   `pending_count > 0`, `stream_runner` barre cada `min(consolidation_sweep_s,
   300)` s para recuperar el corte antes de confirmar la ficha.

## Flags y defaults

| Flag | Default | Efecto |
|---|---:|---|
| `RF_IDENTITY_EVIDENCE` | 1 | Escribe el ledger de pases (0 = sin coste, nada en disco) |
| `RF_IDENTITY_EVIDENCE_CAP` | 80 | Pases conservados por persona (el nacimiento nunca se descarta) |
| `RF_CONTINUITY_WINDOW_S` | 60,0 | Ventana física (el corte medido coincide en el sitio a 26-44 s) |
| `RF_CONTINUITY_MAX_DIST_SIDE` | 0,5 | Distancia máx. entre centros, en lados de cara |
| `RF_CONTINUITY_MIN_IOU` | 0,30 | Alternativa a la distancia |
| `RF_CONTINUITY_MIN_COS` | 0,20 | Suelo biométrico (centroides: duplicado 0,33; impostor 0,16) |
| `RF_CONSOLIDATE_CONTINUITY` | 1 | Fusión automática por corte de pista |
| `RF_CONSOLIDATE_RUNNERUP` | 0 | Fusión por segundo persistente (activar tras medir) |
| `RF_DUP_RUNNERUP_MIN_OBS` | 3 | Pases con el mismo `second_person` |
| `RF_DUP_RUNNERUP_MIN_COS` | 0,17 | Coseno mínimo de esos pases |
| `RF_PENDING_TENTATIVE_S` | 1800,0 | Una provisional con < `pending_min_poses` no se confirma antes |

## Reversibilidad

- Todo son flags de `.env`: `RF_IDENTITY_EVIDENCE=0`,
  `RF_CONSOLIDATE_CONTINUITY=0` y `RF_CONSOLIDATE_RUNNERUP=0` recuperan el
  comportamiento anterior sin desplegar código.
- La fusión conserva snapshot (`motor/backups/<ts>_consolidar/face_enc_v2.bak`)
  y journal (`journal.jsonl` con `op`, `src`, `dst`, `encodings_moved`). El
  rollback se hace con `motor/core/backup.py`.
- El ledger de evidencia vive en `motor/identity_evidence/` (gitignored): git =
  código, no datos. Si está a 0 no se crea ni se escribe nada.

## Plan de validación

1. **Sombra 1 h** (`RF_STREAM_CASCADE_BIRTH=shadow`,
   `RF_CONSOLIDATE_CONTINUITY=0`): desplegar el código y medir en
   `motor/stream_published/cascade_birth_<local>.jsonl` cuántas veces
   `assigned_by="continuity"` habría asignado y a quién, con `dt`, `dist_side`,
   `iou` y `score`. Comparar con las fichas realmente creadas.
2. **Activar continuidad** (`RF_CONSOLIDATE_CONTINUITY=1`) manteniendo la
   escalera en sombra: comprobar en el journal `merge_continuity` que no fusiona
   personas distintas. Auditar con
   `python -m motor.audit.auditar_fotos_vs_persona --ruta . --local-id 1` los
   álbumes tocados (falsos merges = fotos de otra persona).
3. **Activar nacimiento** (`RF_STREAM_CASCADE_BIRTH=active`) cuando la sombra no
   muestre asignaciones erróneas.
4. **Runner-up**: dejarlo a 0 hasta acumular >= 3 pases consistentes por par;
   activar `RF_CONSOLIDATE_RUNNERUP=1` y repetir los pasos 2-3.
5. **Métricas por ronda**: `python -m motor.audit.metricas_ronda --ruta .
   --local-id 1` (delega en la auditoría foto↔persona) antes/después para
   comprobar que bajan los duplicados y no suben los falsos merges.

Criterio de aceptación: 0 falsos merges en la auditoría y ninguna ficha nueva
de una persona ya existente que haya vuelto a la misma posición en <= 60 s.

## Limitaciones

- Muestra pequeña: 1 enlace de continuidad real medido (3↔5) y 4 pares de
  personas distintas usados como contraejemplo (1↔2, 1↔4, 1↔8, 3↔4). Los
  umbrales son los medidos, no una calibración estadística amplia.
- La continuidad asume cámara fija y bbox comparable (píxeles del mismo frame).
  Con ROI/escalados distintos por cámara, la distancia en lados de cara lo
  normaliza pero no elimina el ruido.
- La silueta y el torso se descartaron con medición (arriba); si en el futuro se
  recalibran, podrían añadirse como corroboración, nunca como autoridad.
- **Duplicados entre cámaras distintas** (2/4/8: cam 18 vs 24, sin pases
  cercanos en el tiempo ni en la misma cámara) no los arregla la continuidad.
  Para eso está el "segundo persistente" (`RF_CONSOLIDATE_RUNNERUP`, apagado)
  y la acumulación del ledger de evidencia, que se miden antes de activar.
- `pending_tentative_s` retrasa la confirmación de fichas de una sola pose: si
  la escena no vuelve a ver a la persona, la ficha queda "pendiente" hasta 30
  min, pero nunca se pierde (plazos duros siguen activos).

Pruebas: `motor/tests/test_continuidad.py`, `motor/tests/test_evidencia_identidad.py`,
`motor/tests/test_consolidacion_continuidad.py`.
