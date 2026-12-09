# 40 — Consolidación por evidencia, contexto tardío y fin de la confirmación por tiempo

Estado: **implementado** (2026-12-09). Motivado por la muestra nueva de
visitantes (Paco, Jack, HERMar, Nuevo, José, Pablo Iglesias, Pepe…).

## Diagnóstico

Los duplicados de la muestra tenían seis causas distintas:

| Caso | Causa |
|---|---|
| José 7/8 | La ficha 8 no tenía galería: la consolidación solo comparaba `face_enc_v2`. Su evidencia actual da 0,52–0,54. |
| Pepe 4/5 | Nacimientos tardíos a 5 s en la misma cámara, pero sin `bbox`: la continuidad no podía comprobar que era el mismo cuerpo. |
| HERMar 6/9/10 | Candidato correcto en banda baja (0,22–0,29) sin capas auxiliares disponibles. |
| Nuevo 16/18 | Caras de 31–32 px y nacimiento tardío. |
| Jack 21/22 | Embedding no representativo (0,11): no se resuelve con umbrales. |
| NOse 14/15 | Poses extremas; biométricamente indistinguibles de impostores. |

Además, fichas de **una sola foto** llegaban a `confirmada` por el mero paso del
tiempo (`pending_tentative_s`), saliendo de la cola antes de que la
consolidación pudiera fusionarlas.

## Cambios

### A. Contexto físico en las observaciones (`motor/core/identity_service.py`)

`Observation` incorpora `bbox`. El worker lo rellena al crear la observación y
lo propaga a:

- la sesión (representante),
- la publicación tardía (`_drain_pending`),
- el ledger de evidencia,
- la escalera previa al nacimiento (`birth_check.current`).

Sin esto, `continuity` recibía `bbox=[]` y **nunca** podía enlazar un corte de
pista en un nacimiento tardío.

### B. Consolidación desde el ledger de identidad (`motor/consolidar_nacidos.py`)

- `_evidence_encodings()`: embeddings de la ficha desde `identity_evidence`.
- `_encodings_for()`: usa la galería; si está vacía, la evidencia.
- `choose_merge_candidate(..., ruta, local_id)`: compara también fichas sin
  galería (José 7/8).
- `_gallery_scorer(..., cfg, ruta, local_id)`: la continuidad puntúa igual.
- `_distinct_poses()` y `_evidence_passes()`: cuentan también el ledger, para
  decidir el mínimo de evidencia.
- `evidence_n` incluye el total del ledger: una evidencia nueva **cuenta como
  cambio** y dispara reevaluación (antes una cola quieta podía no reintentar).

### C. Fin de la confirmación por tiempo

`tentative_ok` exige ahora:

- `poses >= pending_min_poses`, **o**
- `pending_confirm_min_obs` pases en el ledger, **o**
- `pending_hard_deadline_s` (plazo duro, para que nada quede colgando).

El paso de `pending_tentative_s` ya **no** confirma por sí solo una ficha de una
foto.

## Flags

| Flag | Default | Efecto |
|---|---:|---|
| `RF_CONSOLIDATION_USE_EVIDENCE` | 1 | Consolidar fichas sin galería con el ledger de identidad |
| `RF_PENDING_CONFIRM_MIN_OBS` | 2 | Pases mínimos para confirmar una provisional |

Ambos son reversibles sin desplegar código.

## Limitaciones y pendientes

- No se resuelven por umbral los casos con embedding no representativo
  (Jack 21/22, NOse 14/15): necesitan mejor captura/modelo o más evidencia.
- Sigue pendiente la captura de alta resolución bajo demanda para caras
  pequeñas (cámaras 15/16/18/22).
- La persistencia de avistamientos como entidad propia (independiente de la
  identidad) no se incluye aquí.

## Pruebas

- `test_consolidacion_continuidad`: ficha sin galería se fusiona por evidencia;
  el flag la desactiva; una foto no se confirma por tiempo; con dos pases sí.
- `test_stream_inference_worker`: el nacimiento tardío pasa el `bbox` a la
  escalera y conserva `det_score`.
- Suite completa: 1414 tests en verde.
