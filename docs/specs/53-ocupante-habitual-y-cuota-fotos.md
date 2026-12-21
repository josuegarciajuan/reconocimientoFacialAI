# 53 — Ocupante habitual de cámara, estancia continua y cuota de fotos

Fecha: 2026-12-21 · Estado: implementado

## Problema

Persona sentada delante de una cámara todo el día (p. ej. `ojos` cámara 4):

- **619 estancias en 6 h** para una sola persona (326 de 0 s), muchas solapadas
  en el mismo segundo y la misma cámara.
- **~50 personas "confirmadas"** con 1–2 fotos cada una: la misma persona.
- **900 fotos** de la misma persona.

Causas medidas en el código:

1. `clasificador.py` + `RF_AUTOENROLL_NEW=1`: cada veredicto `uncertain`/`review`
   creaba una persona nueva. Perfil, cabeza girada o poca luz no alcanzan el
   margen de `match`, y en cuanto existe una copia el margen ya nunca se cumple.
2. `clasificadorV2.php` / `avistamientos.php`: la estancia solo se reutilizaba si
   `fecha_fin <= entrada`. Con fotos desordenadas o solapadas (o un hueco > 10 s)
   se abría otra estancia de la misma persona y cámara.
3. Sin tope de fotos por estancia: cada coincidencia insertaba una fila en `fotos`.
4. La consolidación retenía las fusiones por `evidencia_no_determinable`: el
   pipeline clásico no escribe el ledger `identity_evidence`
   (resuelto en `work/...-consolidacion-sin-ledger`, y ahora el clásico también
   lo alimenta).

## Solución

### 1. Ocupante habitual (`motor/core/habitual.py`, `clasificador.py`)

`motor/camera_memory/<local>.json` (runtime) recuerda la última persona asignada
por cámara. Si un sub-clúster queda en `new`/`uncertain`/`review` (ni `low_q` ni
`exact_match`) y su mejor persona **reciente en esa cámara**:

- supera `RF_HABITUAL_MIN_COS` (0.40), y
- no va por detrás del mejor candidato global más de `RF_HABITUAL_TOLERANCE` (0.02),

se asigna a esa persona como `match` con rama `habitual` (sin crear identidad,
con la admisión normal de galería). Si no se cumple, se mantiene el criterio del
proyecto: ante la duda, duplicado (que el consolidador fusiona) antes que mezclar.

Config (`motor/core/config.py`): `RF_HABITUAL_ENABLED` (1), `RF_HABITUAL_WINDOW_S`
(120), `RF_HABITUAL_MIN_COS` (0.40), `RF_HABITUAL_TOLERANCE` (0.02).

### 2. Estancia continua por solape (`clasificadorV2.php`, `libs/avistamientos.php`)

La estancia de una persona en una cámara se reutiliza si **se solapa** con la
ventana `[entrada − umbral, salida + umbral]` (`fecha_ini <= salida+umbral AND
fecha_fin >= entrada−umbral`), extendiendo `fecha_ini` y `fecha_fin` con
LEAST/GREATEST. `RF_UMBRAL_ESTANCIA` pasa de 10 s a **120 s** por defecto: una
ausencia mayor cierra la estancia y al volver se abre otra de la misma persona.

### 3. Cuota de fotos por estancia (`libs/avistamientos.php`: `avist_cuota_fotos`)

`RF_MAX_FOTOS_ESTANCIA` (default **6**, 0 = sin límite). Al superar el tope se
borran las **peor valoradas** de ESA estancia (misma clave que la portada:
`original_sharpness`, `quality_label`, `created`, `id`; ver
`avist_foto_clave_calidad`), con su fichero publicado y su frame original. Nunca
se borra una foto usada como avatar (`personas_avatar.foto_id`). Se llama tras
recalcular la portada en las dos rutas de ingesta (clásica y sidecar).

### 4. Evidencia en el pipeline clásico

`clasificador.py` escribe una entrada por sub-clúster publicado en
`motor/identity_evidence/<local>.json` (`_evidence_record`, `EvidenceStore`),
con lado, pose, scores y embedding. La consolidación (`_moving_evidence_side`)
ya puede decidir el tamaño de la cara que motiva una fusión en instancias
clásicas.

Además, `consolidar_nacidos._merge_face_quality_ok`: si el origen `a` **no
tiene ninguna fila** en el ledger (identidad anterior al ledger) se cae al
criterio histórico del par en vez de retener siempre; si tiene filas pero
ninguna con `ts` usable, se sigue reteniendo.

## Resultado esperado

Persona todo el día en su puesto: **1 persona**, 1 estancia por presencia
continua (más si se ausenta > 120 s) y **≤ 6 fotos por estancia**.

## Pruebas

- `motor/tests/test_habitual_sentado.py` (habitual, memoria, config, evidencia).
- `tests/cuota_fotos_test.php` (orden de calidad, tope y umbral por defecto).
- `tests/avistamientos_test.php`, `test_frenar_fragmentacion.py`, etc. siguen verdes.

## Despliegue

`bash deploy/ojos/deploy_all.sh` (ambas instancias). Requiere reiniciar el
clasificador (`rf-clasificador`, `rf-clasificador-serve`, `rf-detector`) para
cargar el código nuevo.
