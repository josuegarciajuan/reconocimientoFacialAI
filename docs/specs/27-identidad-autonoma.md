# 27 — Identidad autónoma (sin bandeja de revisión)

Estado: implementado por fases desde 2026-12-02
Ámbito: pipeline de stream (`rf-stream`, modo `authority`)

## Decisión

El sistema clasifica **solo**. Ninguna cara debe terminar en una bandeja manual:
“En revisión” deja de ser un destino del producto.

Toda cara utilizable acaba:

1. asignada a una identidad existente (`match`), o
2. creando una identidad **provisional** que se refuerza y consolida
   automáticamente.

Las caras no utilizables (pequeñas, borrosas, con baja confianza del detector) se
**descartan** sin foto, sin tarjeta y sin identidad. Se contabilizan como métrica.

## Por qué

Antes, `InferenceWorker._handle()` solo publicaba con veredicto `match`; todo lo
demás se escribía en `motor/revision/` y en el índice de tarjetas. Con la galería
vacía nunca hay `match`, así que la primera identidad no podía nacer nunca y el
100 % de las caras terminaba en revisión. Eso contradice el objetivo del
producto: que el sistema clasifique de forma autónoma.

## Reglas

1. **Preferir duplicado a mezcla.** Ante duda, identidad provisional nueva. Un
   duplicado se corrige con consolidación automática; una mezcla es mucho más
   cara de deshacer.
2. **Una cara mala no existe.** Sin nitidez, tamaño y confianza mínimos no hay
   embedding que valga.
3. **Coherencia de sesión.** Observaciones de la misma pista/cámara se agrupan
   solo si su coseno supera `RF_IDENTITY_SESSION_COS`. Dos personas simultáneas
   abren sesiones distintas.
4. **Nada queda colgando.** Una sesión sin evidencia se descarta al cerrarse o al
   expirar. Una provisional sin pareja segura se confirma tras
   `RF_IDENTITY_CONFIRM_AFTER_S`.
5. **Coocurrencia intocable.** Dos identidades vistas en la misma cámara dentro
   de `RF_COOCCUR_WINDOW_S` nunca se fusionan.
6. **Reversible.** Toda fusión usa `FaceStore.merge_undoable` con snapshot en
   `motor/backups/`.

## Flujo

```text
cara → calidad ─┬─ insuficiente ───────────────► discard
                └─ válida → ClassificationEngine
                     ├─ match seguro ──────────► match
                     └─ resto → sesión compatible
                          ├─ lista → código nuevo ─► provisional
                          ├─ ya provisional ────────► reinforce
                          └─ insuficiente ──────────► defer
```

## Configuración (`.env`)

| Clave | Default | Uso |
|---|---|---|
| `RF_AUTOENROLL_NEW` | `1` en `.env` | activa creación de identidades |
| `RF_IDENTITY_MIN_SHARPNESS` | 25.0 | nitidez mínima |
| `RF_IDENTITY_MIN_FACE_SIDE` | 40 px | lado mínimo del bbox |
| `RF_IDENTITY_MIN_DET_SCORE` | 0.55 | confianza mínima del detector |
| `RF_IDENTITY_SESSION_COS` | 0.42 | coherencia dentro de la sesión |
| `RF_IDENTITY_SESSION_TTL_S` | 120 | caducidad de sesión |
| `RF_IDENTITY_SESSION_MIN_OBS` | 2 | observaciones para crear identidad |
| `RF_IDENTITY_EXCELLENT_SHARPNESS` | 60.0 | alta con una sola observación |
| `RF_IDENTITY_CONFIRM_AFTER_S` | 900 | provisional sin pareja → confirmada |
| `RF_REVIEW_ENABLED` | 0 | bandeja manual en el stream |

## Métricas

`AutonomousIdentityService.stats()` expone `matched`, `provisional_created`,
`provisional_reinforced`, `reinforce_skipped`, `deferred`, `discarded`,
`discard_reasons` y `sessions_active`. Son la base para estudiar la eficiencia
del clasificador sin trabajo manual.

## Módulos

- `motor/core/identity_service.py` — decisión y sesiones.
- `motor/stream_inference_worker.py` — integración y publicación.
- `motor/consolidar_nacidos.py` — fusión y confirmación automática.
- `motor/reconsolidar.py` — reconciliación manual y rollback.

## Resultado de la puesta en marcha (2026-12-02)

Reset completo de las dos instancias y arranque solo de `/rf` (11 cámaras,
`authority`, `rf-clasificador` activo). Medición a los ~6 minutos:

| Métrica | Valor |
|---|---:|
| Caras detectadas | 65 |
| `matches` sobre identidades creadas en la propia marcha | 32 |
| Identidades provisionales creadas | 7 |
| Descartes por calidad | 26 (25 `small_face`, 1 `low_det_score`) |
| Errores | 0 |
| Ficheros en `motor/revision` | **0** |
| BD | 7 personas · 19 fotos · 13 estancias |
| Galería | 7 personas · 45 encodings |
| Pendientes de consolidación | 0 |
| Salud / reinicios | `ok` / 0 |

Lectura: con la galería vacía el sistema creó 7 identidades sin intervención y
ya reconoció a esas mismas personas 32 veces. Ninguna cara fue a una bandeja
manual y no se escribió ni un fichero de revisión.

`/ojos` quedó vacío, apagado y deshabilitado (incluido `rf-live`).
