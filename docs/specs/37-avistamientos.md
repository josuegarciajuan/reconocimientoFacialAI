# 37 — Avistamientos: contrato entre el motor, la ingesta y el panel

Estado: implementado 2026-12-07 (F4a)
Ámbito: `sql/2026-12-08-avistamientos.sql`, `bbdd.sql`, `libs/avistamientos.php`,
`clasificadorV2.php`, `motor/core/identity_db.py`, `motor/retener_fotos.py`.
Contexto: `docs/specs/34-cero-perdidas-cero-errores.md`.

## Idea

El **avistamiento** es un pase de una persona por una cámara. Es la unidad que
**nunca se pierde**; la identidad (`personas`) es una asignación reversible
encima. Así "no perder ninguna cara" deja de depender del reconocimiento.

## Esquema

| Tabla | Para qué |
|---|---|
| `avistamientos` | un pase: cámara, ventana temporal, nº de frames/caras, mejor lado, nitidez, faceness, pose, calidad, `estado`, `persona_id`, `confianza`, `metodo`, segunda persona y `embedding_ref` |
| `asignaciones_historial` | toda decisión (auto, consolidación, qwen, humano) con `detalle` JSON, para auditar y **deshacer** |
| `restricciones_identidad` | pares `nunca_unir` / `siempre_unir`, con `origen` y `fuerza` |
| `personas.estado` | `tentativa` / `confirmada` / `fusionada` (+ `fusionada_en`, `posible_duplicado_de`, `confirmada_en`) |
| `fotos.avistamiento_id`, `fotos.es_portada` | la foto pertenece a un pase; **no se borran** fotos |
| `estancias.avistamiento_id` | enlace de la estancia con el pase que la originó |

`avistamientos.estado`:
- `asignado`: tiene persona con evidencia clara;
- `tentativo`: nació como persona tentativa (posible duplicado a fusionar);
- `sin_rostro`: pase real sin cara identificable. Cuenta para aforo/cruces, no
  aparece como visitante y se intenta vincular por continuidad.

## Idempotencia

`avistamientos.clave` es UNIQUE. El stream la forma con `generation +
session_key`; repetir la ingesta del mismo pase **actualiza** (GREATEST de
métricas, MAX de `ts_fin` y `n_caras`) sin duplicar filas ni historial.

## Sidecar de publicación

El motor escribe `<foto>.json` junto al JPEG:

```json
{
  "clave": "1733580000-ab12:1:22:17",
  "generation": "1733580000-ab12",
  "session_key": "1:22:17", "track_key": "1:22:17",
  "event_id": "22-1733580000123",
  "local_id": 1, "camera_id": "22",
  "ts_ini": 1733580000.123, "ts_fin": 1733580004.5,
  "n_frames": 4, "n_caras": 3,
  "mejor_lado_px": 78.0, "mejor_nitidez": 120.5, "mejor_faceness": 21.3,
  "pose_mejor": "f", "calidad": 0.81,
  "estado": "asignado",
  "person": "AbC123",
  "verdict": "match", "reason": "match",
  "score": 0.44, "second": 0.31, "second_person": null,
  "tentativa": false,
  "embedding_ref": "1:22:17",
  "foto_id": "a1b2c3", "ts": 1733580003.2
}
```

Sin sidecar, `clasificadorV2.php` mantiene el comportamiento anterior (compatible
con el clasificador clásico y con `ojos`).

## Operaciones de identidad

`libs/avistamientos.php` (PHP) y `motor/core/identity_db.py` (Python) tienen **la
misma semántica**:

| Operación | Efecto |
|---|---|
| `fusionar(src, dst)` | mueve avistamientos, estancias y fotos; historial por avistamiento; `src.estado='fusionada'`, `fusionada_en=dst`; **nunca DELETE**; traslada restricciones |
| `separar(persona, avistamientos)` | crea persona nueva, mueve los avistamientos, historial y restricción `nunca_unir` dura |
| `deshacer(historial_id)` | aplica el inverso y revive la persona fusionada |

Toda fusión hecha por la consolidación debe ir acompañada de
`FaceStore.merge_undoable` + snapshot (la parte de galería): la transacción es
lógica (si falla la BD se revierte el store).

## Retención

`motor/retener_fotos.py` purga **solo** fotos `es_portada=0` de personas
`confirmada` con más de `RF_AVIST_RETENCION_DIAS` (30). Dry-run por defecto.
Nunca toca tentativas ni portadas.

## Compatibilidad

- Migración aditiva e idempotente (`sql/2026-12-08-avistamientos.sql`), probada
  dos veces sobre una BD de prueba.
- `bbdd.sql` refleja el esquema para instalaciones nuevas y para el reset.
- El panel sigue leyendo `personas`/`estancias`/`fotos`; las personas
  `fusionada` deben redirigirse a `fusionada_en` (F4c).
