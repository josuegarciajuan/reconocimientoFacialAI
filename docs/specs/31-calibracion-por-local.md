# 31 · Calibración por local e instalación física de las cámaras

Estado: implementado 2026-12-04 (motor + panel + medición pasiva)
Ámbito: `motor/core/config.py`, `motor/core/camara_calib.py`,
`motor/core/identity_service.py`, `motor/stream_inference_worker.py`,
`motor/stream_runner.py`, `ws.php`, `libs/calibracion.php`,
`admin/pages/config/*`, `sql/2026-12-04-camaras-calib.sql`,
`motor/audit/medir_calibracion_camaras.py`.

## Qué resuelve

Una parte de los parámetros del motor **no depende del modelo de IA, sino de la
instalación física de cada cámara**: su altura, su inclinación (pitch), la
distancia a la zona de paso, la óptica, la resolución, el fps, la luz y la
compresión. Un mismo umbral global deja de servir en cuanto un local mezcla una
cámara en el techo con una cámara a la altura de los ojos, o una cámara a 3 m
de la puerta con una a 15 m del pasillo.

Hasta esta spec esos umbrales eran **globales** (`motor/core/config.py` +
`.env`). Ahora se pueden fijar **por cámara** en una columna JSON, sin tocar el
comportamiento histórico cuando no hay override.

## Diseño

- **Almacenamiento**: `camaras.calib` (JSON). `NULL`/vacío = todo global.
  Migración portable MariaDB/MySQL: `sql/2026-12-04-camaras-calib.sql`.
- **Resolución** (`Config.for_camera(calib)`):
  1. override de la cámara (`camaras.calib`),
  2. valor global del `.env`,
  3. default del código.
  Solo se aceptan claves de una **lista blanca** con **rango** por clave
  (`CALIB_CAMARA_TIPOS` / `CALIB_CAMARA_RANGOS`); un valor inválido o fuera de
  rango se descarta (una errata no puede dejar el motor sin identidades).
  Sin overrides válidos devuelve **el mismo objeto** → comportamiento idéntico.
- **Lectura en el motor** (`motor/core/camara_calib.py`): consulta
  `php ws.php calib_camaras` (sin drivers de BD en Python), cachea 60 s y
  degrada en silencio a la config global si la BD no responde.
- **Aplicación en el pool**: el worker de inferencia y el servicio de identidad
  comparten hilos entre cámaras. La config efectiva es **thread-local**
  (`ContextoCamara`): cada fotograma se procesa con la config de SU cámara sin
  pisar a los demás hilos. Fuera del bloque, `cfg` vuelve a la global.
- **Panel** (La Forja → Cámaras → Editar): sección «🧠 Reconocimiento (por
  cámara)» agrupada en Tamaño / Pose / Calidad / Pistas. Campo vacío = global;
  todo cambio pasa por el journal `calibraciones` (reversible) y hay un botón
  «↺ Volver todo al global».

## Parámetros ajustables por cámara

| Grupo | Claves (`camaras.calib`) | Default | Por qué depende de la instalación |
|---|---|---|---|
| **Tamaño de cara** | `face_min_side` 52 · `match_min_face_side` 96 · `identity_min_face_side` 30 · `identity_match_min_side` 40 · `identity_gallery_min_side` 56 · `identity_admit_min_side` 45 · `identity_birth_min_side` 40 · `sr_embed_min_face` 96 · `face_restore_min_side` 48 | ver código | El nº de píxeles de una cara depende de la distancia y la óptica. Con cámara lejana, una cara “normal” mide 30 px y los umbrales de 96 la dejan sin poder hacer match (spec 29). |
| **Pose** | `pitch_frontal` 20° · `identity_max_pitch` 30° · `pose_valid_pitch` 45° · `pose_valid_yaw` 100° · `pose_valid_roll` 60° · `yaw_frontal` 15° · `yaw_45` 22.5° · `yaw_90` 67.5° · `identity_birth_max_yaw` 35° · `identity_match_max_yaw` 60° | ver código | Estos valores asumen cámara a la altura de los ojos. En el techo, una cara “recta” llega con **pitch alto** y ninguna se clasifica como frontal. |
| **Nitidez y confianza** | `min_sharpness` 70 · `capture_min_sharpness` 20 · `identity_min_sharpness` 25 · `identity_excellent_sharpness` 60 · `identity_min_det_score` 0.55 · `identity_admit_min_score` 0.60 | ver código | La varianza del Laplaciano y el `det_score` dependen de enfoque, luz, sensor y compresión de ESA cámara. |
| **Pistas y sesiones** | `identity_track_iou` 0.3 · `identity_track_center_dist` 0.6 · `identity_track_max_age_s` 3 · `identity_session_ttl_s` 120 | ver código | Dependen del fps real y de la densidad de gente en esa zona (un pasillo rápido rompe pistas antes que una oficina). |

Valores de fábrica exactos: `motor/core/config.py` (los mismos que muestra el
panel como «global: N»).

### Lo que NO es por cámara (a propósito)

Los umbrales de **coseno** (`secure_threshold` 0.55, `match_threshold` 0.48,
`margin`, `gray_low/high`, `centroid_*`, `cluster_confirm`, `admission_cosine`,
`identity_dup_group_cos`) describen la **separación del modelo ArcFace sobre la
población**, no la instalación. Se calibran con el **ritual E** (TAR/FAR sobre
el banco etiquetado) y siguen siendo globales. Si la calidad de una cámara los
degrada, se corrige en los umbrales de tamaño/pose/nitidez de esa cámara,
nunca bajando el suelo anti-mezcla.

## Ficha física por cámara (rellenar al instalar en un local nuevo)

| Dato | Ejemplo | Para qué |
|---|---|---|
| Altura del objetivo | 2,7 m | pitch esperado de una cara frontal |
| Inclinación (pitch del montaje) | −20° | `pitch_frontal`, `identity_max_pitch` |
| Distancia a la zona de paso | 4–12 m | tamaño de cara, `match_min_face_side` |
| Resolución / fps reales | 1080p / 10 | `det_size`, pistas, `identity_track_*` |
| Óptica (focal) y visión nocturna | 4 mm / IR | nitidez y `identity_min_det_score` |
| Iluminación | ventanal a contraluz | `min_sharpness`, `threshold` de movimiento |
| Rotación del stream | 90° | cajas/pose; usar `RF_CAMARA_PROFILE_URL` |
| Zona vigilada y líneas | puerta, pasillo | `dontCare`, `RF_CRUCE_AREA_MIN` |

## Procedimiento de puesta en marcha (orden obligatorio)

1. **A · Alcance** (Templar): a la distancia máxima útil, comprobar px y
   nitidez de la cara → fija `face_min_side` / `match_min_face_side` /
   `sr_embed_min_face`.
2. **F · Enfoque**: a la distancia máxima, la cara debe superar nitidez →
   `min_sharpness` / `identity_min_sharpness`.
3. **B · Paso veloz** y **C · Disparo** → `fps`, `sensibilidad`, `dontCare`,
   `porcentaje_mov`, `threshold` de movimiento.
4. **D · Cruce de línea** → `RF_CRUCE_AREA_MIN`.
5. **Medición pasiva** (abajo): poses y nitidez reales por cámara →
   `pitch_frontal`, `identity_max_pitch`, pisos de nitidez.
6. **E · Identidad** (banco etiquetado): TAR/FAR → umbrales de coseno
   (globales). Solo al final, cuando las caras llegan con tamaño y pose bien
   calibrados.
7. **Vigilancia de deriva** diaria (`rf-vigilar-deriva`): detecta cámara movida;
   si salta, volver al paso 1.

## Medición pasiva

```bash
python3 motor/audit/medir_calibracion_camaras.py --local 1 [--json]
```

Solo lectura: lee la galería (`face_enc_v2`), agrupa por cámara de origen del
encoding y la BD de `fotos`/`estancias`. Devuelve por cámara: encodings,
personas, distribución de pose, fracción frontal y percentiles de nitidez, y
propone valores **solo cuando hay señal para BAJAR un umbral** o **ampliar la
banda frontal** (nunca para endurecer). El pitch exacto del montaje, el alcance
máximo y la sensibilidad de disparo **no** se pueden deducir de datos
históricos: requieren los rituales presenciales A/B/C/F.

## Señales de que una cámara está mal calibrada

- Muchos rechazos `small` / `low_quality` en el diagnóstico de esa cámara.
- Nacimientos en serie con cara < 40 px (spec 29).
- Fracción frontal muy baja y predominio de `aba`/`arr` → montaje inclinado.
- Un mismo visitante con varias identidades solo en esa cámara (pistas).
- El disparo no salta con paso normal, o salta con sombras/reflejos.

## Estado actual de las instalaciones (medido 2026-12-04, solo lectura)

### Parámetros por cámara en la tabla `camaras`

| Parámetro | `/rf` (`mail`, 12 cámaras) | `/ojos` (5 cámaras) | Fábrica |
|---|---|---|---|
| `segundos_analizar` | 2 en todas | 2 en todas | 3 |
| `porcentaje_mov` | 35 en todas | 35 en todas | 35 (CONFIG) |
| `dontCare` | 120 en todas | 120 en todas | 120 (CONFIG) |
| `sensibilidad` | 1 en todas | 1 en todas | 1 |
| `redimesionframe` | 60 en todas | 60 en todas | 60 |
| `fps` | 10 o 12 | 14 en todas (ESP32 real: 3) | 15 |
| `threshold`/`blur`/`dilate` | NULL (usa el `.env`) | 15/15/2 | 15/15/2 |
| `seg_antes`/`seg_despues` | NULL | 4/4 | 4/4 |

- **No hay ninguna calibración aplicada**: la tabla `calibraciones` (journal de
  Templar) está **vacía** en las dos instancias.
- En `/rf` los valores son idénticos en las 12 cámaras; en `/ojos` también
  (ESP32, webcam y portátil comparten ajustes). Cámaras muy distintas con los
  mismos umbrales: no están calibradas a su instalación.
- `/ojos` tiene `fps=14` en cámaras que solo entregan 3 fps reales.

### Variables globales del `.env`

- `/rf`: `RF_FACE_MIN_SIDE=52`, `RF_FACE_EVERY=8`,
  `RF_MATCH_MIN_FACE_SIDE=56` (bajado desde 96), `RF_SR_EMBED_MIN_FACE=160`,
  `RF_MIN_SHARPNESS=70`.
- `/ojos`: `RF_FACE_MIN_SIDE=52`, `RF_FACE_EVERY=5`, resto por defecto.
- **No hay ninguna variable de pose** (`RF_POSE_*`, `RF_IDENTITY_MAX_PITCH`,
  etc.) en ninguna de las dos: rigen los defaults de código, que asumen cámara
  a la altura de los ojos.

### Medición pasiva en `/rf` (galería + fotos)

| Cámara | Fotos | Encodings / personas | Frontal | Nitidez p10 / p50 | Propuesta |
|---|---:|---:|---:|---|---|
| 14 | 9 | 7 / 2 | 14 % | 281 / 397 | — |
| 15 | 2 | 0 / 0 | — | — | sin datos |
| 16 | 31 | 39 / 5 | **5 %** | 3215 / 3948 | `pitch_frontal` 30, `identity_max_pitch` 45 |
| 17 | 67 | 24 / 5 | 25 % | 872 / 1057 | — |
| 18 | 47 | 8 / 8 | 63 % | 751 / 1819 | — |
| 19 | 29 | 8 / 6 | 25 % | 159 / 390 | — |
| 21 | 69 | 85 / 5 | **19 %** | 1199 / 1449 | `pitch_frontal` 30, `identity_max_pitch` 45 |
| 22 | 8 | 10 / 2 | 50 % | **64 / 89** | `min_sharpness` 51 |
| 24 | 12 | 1 / 1 | **0 %** | 3287 / 3287 | — (1 solo encoding; sin señal) |

Lectura: las cámaras 16, 21 y 24 no ven caras frontales (predominio de `aba`,
mirando hacia abajo) → el montaje está inclinado y el «frontal» de 20° del
código no es el suyo. La 22 tiene la nitidez real más baja de toda la
instalación (p10 = 64, por debajo del umbral de admisión 70).

En `/ojos` no hay galería ni fotos todavía: **no hay nada que medir** hasta que
las cámaras lleven días funcionando.

> Estas propuestas **no se han aplicado**. Se aplican desde el panel
> (Cámaras → Editar → Reconocimiento) o con
> `php ws.php`/SQL sobre `camaras.calib`, y quedan en el journal.
> La decisión es del responsable del local tras revisar la evidencia.

## Pendiente

- Rituales presenciales A/B/C/F en `/rf` y `/ojos` (los hace una persona delante
  de cada cámara) para fijar alcance, pitch real y sensibilidad de disparo.
- Aplicar (o descartar) las propuestas medidas de las cámaras 16, 21 y 22.
- `det_size` por cámara: hoy es global porque el detector se construye al
  arrancar el worker; si un local mezcla 1080p y 320×240 hará falta un segundo
  nivel por cámara.
