# 29 — Anti-duplicados: caras pequeñas, pistas y consolidación

Estado: implementado 2026-12-03
Ámbito: `motor/core/identity_service.py`, `motor/core/quality.py`,
`motor/stream_inference_worker.py`, `motor/core/config.py`,
`motor/audit/analizar_nacimientos.py`.

## Síntoma

El clasificador creaba una identidad nueva por cada aparición de la misma
persona: 164 de 539 decisiones publicadas en 46 min fueron `provisional`
(30 %), 109 personas con una única publicación y 11 identidades para un mismo
visitante (cámara 21).

## Medición (producción `mail`, solo lectura, 2026-12-03)

| Métrica | Valor |
|---|---:|
| Decisiones publicadas (46 min) | 539 |
| `match` / `provisional` / `reinforce` | 330 / 164 / 45 |
| Personas con una sola publicación | 109 de 164 |
| Personas en galería / con 1 encoding | 162 / 149 |
| Nacimientos que debieron ser match (score ≥ secure) | 112 de 165 |
| … de esos, con cara < 40 px | **104 (93 %)** |
| Lado estimado de la cara al nacer (p50) | ~30 px |
| Nitidez almacenada (Laplaciano) min / p50 | 62 / 2206 |
| Consolidación automática (`pending` / `ops`) | 0 / 0 |
| Rechazos de admisión `small` | 257 |

Nacimientos por cámara: cámara 21 → 80 `provisional` frente a 33 `match`.

## Causas raíz

1. **Contradicción de guardas en caras pequeñas.** `identity_min_face_side=30`
   permite existir a una cara de 30 px, pero `identity_match_min_side=40`
   prohíbe hacer match. El worker, además, admitía el encoding en el alta
   (`bootstrap` usa el suelo de existencia). Resultado: una cara de 30 px con
   un candidato con score 0.60+ no podía ser match y creaba una identidad.
2. **El atajo de "una observación excelente basta" se disparaba siempre.** La
   nitidez es la varianza del Laplaciano sobre el recorte nativo, que depende
   del tamaño; con caras de 30 px el valor medido (mínimo 62, mediana 2206)
   supera siempre `identity_excellent_sharpness=60`. `identity_session_min_obs=2`
   nunca se aplicaba.
3. **Las pistas se rompían entre eventos.** El stream procesa frames sueltos y
   `_track_for` caducaba por índice de frame (30) y asociaba solo por IoU ≥ 0.3:
   cada aparición abría pista nueva → sesión nueva → identidad nueva.
4. **Consolidación no conectada.** Solo el clasificador clásico llamaba a
   `consolidar_nacidos.enqueue`; en el camino del stream la cola quedaba vacía
   (`pending=0, ops=0`) y los duplicados nunca se corregían solos.
5. **Galería congelada en un encoding.** `identity_gallery_min_side=56` rechaza
   las caras de 40-55 px que sí hicieron match (257 rechazos `small`): el
   centroide nunca aprende poses nuevas.

## Cambios

1. `identity_service.decide()`: si la cara es < `identity_match_min_side` y el
   mejor candidato supera el umbral de match SEGURO (`secure_threshold()` en la
   escala de scoring vigente), no se crea identidad: `DEFER` con razón
   `small_face_existing` y la sesión de la pista queda `blocked` (nunca
   promueve). Reversible con `RF_IDENTITY_SMALL_FACE_BLOCK=0`.
2. `_Session.ready()`: el atajo de una sola observación exige además
   `face_side >= identity_match_min_side` y usa `sharpness_norm` cuando existe.
3. `quality.face_sharpness_norm()`: varianza del Laplaciano sobre el recorte
   reescalado a 96 px; comparable entre tamaños. El worker la calcula por cara
   (`RF_IDENTITY_SHARPNESS_NORMALIZE=1`).
4. `_track_for()`: caducidad por tiempo real (`RF_IDENTITY_TRACK_MAX_AGE_S=3`)
   además de por frames, y asociación por distancia de centro
   (`RF_IDENTITY_TRACK_CENTER_DIST=0.6` veces el lado) con tamaño comparable.
5. `should_admit(secure=True)`: una cara de 40-55 px con match seguro entra en
   la galería (`RF_IDENTITY_SECURE_ADMISSION=1`).
6. `_handle()`: cada `provisional` se encola en la consolidación automática
   (`RF_CONSOLIDATION_ENQUEUE=1`).
7. Herramienta de medición `motor/audit/analizar_nacimientos.py` (solo lectura):
   clasifica los nacimientos (bootstrap / match_seguro / match_margen /
   uncertain / new), mide la nitidez y resume el ledger de publicaciones.

## Verificación

- `python -m motor.audit.analizar_nacimientos --ruta . --local-id 1`
- `motor/logs/stream_status.json` → `inference.identity.small_face_blocked`,
  `admission_reasons`, `consolidation.pending/ops`.
- Criterio: `provisional` < 15 % de las decisiones y `< 20 %` de personas con
  una sola foto en la primera semana.

## Reset asociado

Tras validar en sombra se ejecuta un reset **solo de la instancia `mail`**
(`bash deploy/reset_all.sh --instance mail`) para empezar la captura desde cero
con estas reglas; la galería medida estaba contaminada con ~150 nacimientos
erróneos. Ver `docs/specs/24-reset-total.md`.

## Ejecución en producción (2026-12-03, solo `mail`)

1. Merge `b7dac85` en `main` y `deploy/ojos/deploy_all.sh` (mail + ojos).
2. Backup previo en `mail:/root/rf_backup_pre_reset_<ts>/` (`face_enc_v2` +
   `mysqldump`).
3. `bash deploy/reset_all.sh --instance mail --yes --start`.
   - Avería detectada: `reset_datos --start` rehabilita los productores legacy y
     `rf-stream` en `authority` se niega a arrancar ("hay procesos legacy del
     motor activos"). Se pararon a mano y `reset_all.sh` queda corregido para
     dejar el standby correcto cuando `RF_STREAM_MODE=authority`.
   - Estado final: `rf-clasificador`, `rf-photo`, `rf-live`, `rf-stream`
     activos; resto `disabled+inactive`.

### Medición post-reset (14 min, galería desde cero)

| Métrica | Antes (46 min) | Después (14 min) |
|---|---:|---:|
| `provisional` / decisiones | 30 % | **13,5 %** (29/215) |
| `match` / decisiones | 61 % | **86 %** (186/215) |
| Personas con una sola publicación | 109/164 | 16/29 (recién nacidas) |
| Encodings por persona (p50) | 1 | 1 → 6 de media (162/27) |
| Galería con 1 encoding | 149/162 | 17/27 |
| Pares con coseno ≥ 0,55 | 419 | **1** |
| Pares ≥ 0,70 | 71 | **0** |
| Nacimientos que debieron ser match | 112/165 (68 %) | 3/26 (11,5 %) |
| `small_face_blocked` (nueva guarda) | — | 53 |
| Consolidación `ops` / `pending` | 0 / 0 | **10 / 19** |
| `admission_reasons` | ok 258, small 257 | ok 163, small 16, capped 29 |

`unir_duplicados --local 1` (dry-run) sobre la galería nueva: 1 único par
propuesto (`cos 0,578`, guarda de coocurrencia sin evidencia); el resto ya lo
resolvió la consolidación automática.

Pendiente de seguimiento a 24–48 h: `provisional` < 15 %, personas con una
sola foto < 20 % y `consolidation.ops` creciente.

Con el stream en `authority`, `reset_all.sh --instance mail --start` apaga al
final los productores legacy (capturador, detector, conciliador, vinculador,
alarmador, pipeline, panel-control, clasificador-serve) y reinicia `rf-stream`:
si no, el runner rechaza el modo `authority` por procesos legacy vivos (incidente
observado en la ejecución del 2026-12-03).

## Ejecución en producción (2026-12-03)

1. Merge `b7dac85` desplegado en `mail` (y `ojos` sin cambios de código).
2. Backup previo en `mail:/root/rf_backup_pre_reset_20261203-164334/`
   (`face_enc_v2` + `mysqldump`).
3. `deploy/reset_all.sh --instance mail --yes --start` y posterior apagado de
   productores legacy (ahora automatizado en el propio script).
4. Medición a los 14 min de captura nueva:

| Métrica | Antes | Después |
|---|---:|---:|
| `provisional` sobre decisiones | 30 % | **13,5 %** (29/215) |
| Nacimientos que debieron ser match | 68 % (112/165) | **11,5 %** (3/26) |
| Identidades nuevas en 14 min | 164 (46 min) | 29 |
| Personas con un solo encoding | 149/162 | 17/27 |
| Pares de centroide ≥ 0,55 | 419 | **1** |
| Pares ≥ 0,70 | 71 | **0** |
| `small_face_blocked` (nueva guarda) | — | 53 |
| Consolidación (`pending` / `ops`) | 0 / 0 | 19 / 10 |
| Encodings por persona (p50/máx) | 1 / 40 | 1 / 60 (cola; 6 media) |

5. `unir_duplicados.py --local 1` en dry-run: **1** único par candidato
   (cos 0,58) y sin evidencia de coocurrencia; no se aplica.

Pendiente de seguimiento (24-48 h): proporción de `provisional`, personas con
una sola foto, y que los pares ≥ 0,55 sigan en 0-1.

