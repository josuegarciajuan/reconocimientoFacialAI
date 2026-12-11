# 46 — Calidad del nacimiento con una sola observación (anti-duplicados)

**Fecha:** 2026-12-11 · **Modo:** implementación · **Base:** `main` tras `1117552`

## Problema

En la captura del 2026-12-10/11 **dos visitantes quedaron duplicados** (fichas 4
y 21, alias "Elnuevo" y "Fran") tras pasar por la vía normal de nacimiento con
**una sola observación**. En ambos casos la foto única era mala:

| Ficha | Problema de la foto | Calidad (gradiente) | Percentil |
|---|---|---:|---:|
| 4 | cabeza agachada, bloques de compresión HEVC, cara en el borde superior | 32,3 | p11 |
| 21 | borrosa, mano/móvil tapando la boca | 37,4 | p29 |

El filtro existente no las detectaba por dos motivos:

1. `identity_min_sharpness` (25) usa la **varianza del Laplaciano en bruto**, cuya
   escala en producción va de 62 a 9.000: no filtra nada. Además los **bloques de
   compresión la inflan**: la foto de la ficha 4 daba 839, "más nítida" que caras
   bien enfocadas.
2. La puerta de nacimiento solo exigía evidencia sostenida (3 observaciones, 2
   poses, 3 s) cuando **no** había cara frontal. Con cara frontal bastaba una.

Las dos fichas tenían además coseno bajo con su propia persona (0,23 y 0,39
frente al centroide real), así que el problema fue crear identidad con
información insuficiente, no el matcher.

## Solución

**Una única observación de mala calidad ya no crea identidad: queda `pending`.**
Si aparece una observación mejor de la misma persona, nace con esa. Si no llega,
el tope `RF_BIRTH_MAX_DEFER_S` (900 s) la hace nacer `tentative` (auto-fusionable):
**nadie se pierde**.

### 1. Métrica de calidad nueva — `quality.face_gradient_energy`

Energía de gradiente (Sobel) media sobre el recorte en gris:

- **normalizado a 96×96** (comparable entre tamaños de cara), y
- **llevado antes a la densidad de 1280 px de lado mayor** (la de la evidencia
  guardada). Sin esto el mismo umbral no serviría para cámaras de 1920 y de 2688.

Es decir: mide **detalle real**, no resolución ni artefactos de bloque.

### 2. Regla en la puerta de nacimiento

En `birth_gate()`: si `n_obs == 1` (y no es `profile_only`) y el gradiente del
representante es menor que `RF_BIRTH_MIN_QUALITY_GRAD`, la puerta devuelve
`pending` con motivo `calidad_insuficiente_una_obs`. Con dos o más observaciones,
o con el gradiente por encima del umbral, **el comportamiento no cambia**.

### 3. Auditoría

Cada nacimiento registra ahora `nitidez`, `nitidez_norm`, `grad`, `lado`,
`det_score` y `obs` en `birth_gate_audit_<local>.jsonl` (antes solo
`mejor_candidato`). Sirve para recalibrar el umbral con datos nuevos sin repetir
el análisis a mano.

## Calibración (solo con la captura actual)

Medido con la herramienta `motor/audit/medir_calidad_nacimientos.py` sobre las
**1.292 caras publicadas** de esta captura y los **11 nacimientos con una sola
observación**:

| Grupo | Gradiente |
|---|---|
| Población publicada p10 / p50 / p90 | 31,8 / 42,6 / 71,5 |
| Fichas duplicadas (4 y 21) | 32,3 · 37,4 |
| Ficha 26 (nueva, tentativa, 1 foto) | 36,7 |
| Nacimientos con una sola observación que quedaron bien (8) | 51,7 – 82,0 |

`RF_BIRTH_MIN_QUALITY_GRAD=44` cae en el hueco medido (37,4 → 51,7), con unos 7
puntos de margen por cada lado. Verificación con los datos actuales: de 11
nacimientos con una sola observación se diferirían **3** (4, 21 y 26) y **no
cambia ninguno** de los 8 restantes.

> El umbral se calibró con 11 muestras: si aparecen falsos aplazamientos, se
> sube; si se escapan duplicados, se baja. Es un flag por cámara
> (`CALIB_CAMARA_TIPOS`), sin redeploy de código.

## Qué pasa con un pase que no se repite

La regla hace que un nacimiento con una sola foto mala quede `pending`. Al
cerrar la sesión, la vía tardía ya existente (`identity_late_birth_policy`) hace
lo de siempre con un `pending`: **la evidencia se guarda como candidato** y se
publica cuando esa persona reaparezca. Si no reaparece, el candidato caduca
(`identity_candidate_ttl_s`, 900 s) y **no se crea ficha**.

Ese es exactamente el caso de la ficha 4: una única estancia de 1 segundo con
una foto sin señal de identidad (coseno 0,23 con su propia persona). Antes se
creaba un fantasma que no podía casar con nadie y que jamás se fusionaría; ahora
no se crea. Si una persona solo aparece una vez y desenfocada, su cara no aporta
identidad, pero **cualquier otra captura suya sí la registra**.

## Qué NO se hizo

- **No se usa restauración generativa (GFPGAN/SR) para decidir identidad.** Un
  embedding calculado sobre una cara "alucinada" parece de calidad alta y
  confunde personas distintas: subiría infiltrados. La restauración sigue solo
  para la foto que se muestra (`generada_hq`).
- **No se aplica a la admisión a galería ni al matching**, solo al nacimiento con
  una sola observación. Las caras que ya se clasifican bien no cambian.
- **No se mide todavía la tasa de pérdidas** (caras que pasan y no se capturan):
  requiere registro por pista y una ventana de grabación independiente.
- **No se publica como `tentative` una foto única de mala calidad que no se
  repite.** Se descarta la ficha y se conserva como candidato. Si se prefiere lo
  contrario (registrar el pase aun con foto mala y confiar en la fusión), es un
  cambio pequeño en `_late_decision`, pero reintroduce el duplicado de la ficha 4.

## Pruebas

```bash
pytest motor/tests -q                      # 1631 passed, 1 skipped
python3 -m motor.audit.medir_calidad_nacimientos --ruta . --local-id 1
```

Nuevos tests: `test_quality.py` (separa nitidez de desenfoque, comparable entre
tamaños y entre resoluciones de cámara) y `test_birth_gate.py` (una obs borrosa
→ pending; una obs nítida → allow; dos obs → sin cambios; sin gradiente → sin
cambios; flag 0 → apagado; tope → tentative; perfil aislado intacto).

## Flags

| Flag | Default | Efecto |
|---|---|---|
| `RF_BIRTH_MIN_QUALITY_GRAD` | 44.0 | umbral de gradiente para una sola observación (0 = off) |
