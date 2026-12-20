# JosVision · Contratos (versión de ensayo `josvision.obs/1`, `josvision.event/1`, `josvision.run/1`)

Fuente de verdad ejecutable: `packages/josvision/src/josvision/types.py` (validadores) y `store.py` (formato en disco).
Este documento describe lo que el código **ya valida**; lo previsto se marca como tal.

## 1. Interfaz pública mínima (`import josvision`)

| Nombre | Uso |
|---|---|
| `SessionConfig(session_id, profile, capabilities, ttl_us, arm)` | Configuración explícita. Nada se lee del entorno. |
| `Session(config, clock, writer=None)` | `add_consumer(c)` → `CapabilityResult`; `ingest(item)` → `IngestResult`; `advance_clock(t_us)`; `state(source_id)` → `StateView`; `run(source)`; `close(reason)`; `recent_events()`; `summary()`; `capability(name)`; `remove_consumer(name)`. |
| `Consumer` | Base con `name`, `needs`, `on_sample(obs, ctx)`, `on_event(ev)`, `on_degraded(notice)`, `close(summary)` (todos opcionales). |
| `Observation`, `Event`, `Degradation`, `StateView`, `CapabilityResult`, `Tick`, `Joint`, `JOINTS` | Tipos. |
| `VirtualClock`, `MonotonicClock`, `ms()` | Reloj inyectable (µs enteros). |
| `RunWriter`, `RunReader`, `RunReplaySource`, `IterableSource`, `Source` | Persistencia y fuentes. |
| `ArmConfig`, `ArmAnalyzer`, `ArmMetrics`, `summarize_gestures` | Módulo opcional de brazos. |
| `ContractError`, `UnsupportedVersion`, `IncompleteRunError`, `SessionClosedError` | Errores con `.code` estable. |

Capacidades: `observations`, `arm.metrics`, `arm.episodes`. Una capacidad no pedida en `SessionConfig.capabilities`, o no incluida en el
perfil, devuelve `CapabilityResult(available=False, reason=…)` y **el consumidor no se registra**; la etapa correspondiente **no se ejecuta**.

## 2. Observación (`josvision.obs/1`)

| Campo | Tipo | Obligatorio | Significado |
|---|---|---|---|
| `schema` | `"josvision.obs/1"` | sí (en disco) | Mayor distinta → `UnsupportedVersion`. Campos nuevos con la misma mayor se ignoran. |
| `obs_id` | texto | sí | Identidad **estable de la muestra en su grabación**; no cambia al reproducir. |
| `seq` | int ≥ 0 | sí | Orden dentro de (sesión origen, fuente, generación, pista). |
| `session_id` | texto | sí | Sesión *de origen*. No es el identificador de la ejecución (`run_id`). |
| `source_id`, `generation` | texto, int | sí | Fuente y generación tras reconexión. |
| `track_id` | texto \| null | no | Pista temporal. **No prueba identidad de persona.** La clave de aislamiento es `(session_id, source_id, generation, track_id)`. |
| `kind` | texto | sí | `body.pose2d`, `scalar.distance`, … (abierto). |
| `origin` | `synthetic` \| `recorded` \| `live` | sí | Una repetición de una toma conserva `recorded`. |
| `nature` | `observed` \| `derived` \| `predicted` \| `unknown` | sí | Un valor predicho nunca se presenta como observado. |
| `t_origin_us` | int ≥ 0 | sí | Instante de origen **en µs** en el dominio `clock`. |
| `clock` | texto | sí | Dominio de reloj de `t_origin_us` (`virtual:main`, futuro `pts:<stream>`, `mono:<host>`). |
| `t_err_us` | int ≥ 0 | sí | Error estimado de `t_origin_us` (0 = exacto, solo sintético). Fuente sin calibrar: valor alto, nunca 0. |
| `t_recv_us`, `t_pub_us`, `recv_clock` | int, int, texto | no | Recepción/publicación y su dominio (obligatorio si hay marca). Recepción < origen − error en el mismo reloj → `impossible_time`. |
| `frame` | texto | sí | `image_norm` o `sensor:<id>`. |
| `frame_size` | `[ancho, alto]` px | obligatorio en `body.pose2d` | Necesario para distancias: una unidad X ≠ una unidad Y. |
| `unit` | texto \| null | no | `m`, `px`… para escalares. |
| `data` | objeto | sí | Contenido por `kind`. Inmutable tras construir (copia congelada). |
| `quality` | 0–1 \| null | no | Calidad **de la observación**; no es probabilidad ni está calibrada. |
| `status` | `ok` \| `degraded` \| `no_subject` | no (def. `ok`) | `no_subject`: escena sin cuerpo. |
| `provenance` | objeto | no | proveedor, versión, semilla, configuración. |

### `body.pose2d`: `data = {"joints": {nombre: {x, y, visible, q}}}`

* Nombres estables (17, orden COCO): `nose, left_eye, right_eye, left_ear, right_ear, left_shoulder, right_shoulder, left_elbow, right_elbow, left_wrist, right_wrist, left_hip, right_hip, left_knee, right_knee, left_ankle, right_ankle`. Nombre distinto → `unknown_joint`.
* Coordenadas **normalizadas** en `[0,1]`, origen arriba-izquierda, X→derecha, Y→abajo. **Izquierda/derecha son anatómicas** (persona de frente: su hombro izquierdo cae a la derecha de la imagen). Un espejo es presentación.
* `visible=false` ⇒ `x`,`y` = `null`. **Desconocido nunca es 0, quietud, brazo bajado ni ausencia de obstáculos.**
* `q ∈ [0,1]`: fiabilidad del punto según el proveedor, **sin calibrar**.
* Distancias: usar `frame_size` (`Observation.aspect = ancho/alto`). `ArmAnalyzer` trabaja en «unidades de alto de imagen» (`x·ancho/alto`, `y`).
* Metros y profundidad **no se infieren de píxeles**. Deshacer recorte/escala/relleno (vídeo futuro): ver `motor/core/stream_buffer.py::compose_geometry` como modelo; contrato a fijar en LAB01.2.

### Observación genérica

`Observation(kind="scalar.distance", frame="sensor:range0", data={"value": 1.25}, unit="m", …)` es válida **sin articulaciones** (ensayada en `test_types.py`).

## 3. Tiempo

* Entero en **µs**; cada marca con su dominio. Solo se compara/resta dentro del mismo dominio (`comparable()`). Si el dominio de la muestra difiere del de la sesión, `state()` devuelve `clock_incomparable` y las decisiones dependientes del tiempo deben abstenerse.
* Duraciones locales: reloj monótono (`MonotonicClock`); LAB00 usa `VirtualClock` (no duerme).
* Intervalos semiabiertos `[inicio, fin)`. **Primer instante compatible** (`start_us`) ≠ **confirmación** (`at_us` del registro `confirmed`).
* Edad = `ahora − t_origin_us`; **caduca cuando edad > `ttl_us`** (300 000 µs por defecto; 300 000 exactos siguen válidos).
* Archivos futuros: marcas de presentación (PTS) y base temporal; si solo hay índice y FPS, se documenta la aproximación y `t_err_us` lo refleja (LAB01.2). Desfase entre dispositivos desconocido ⇒ se conserva la incertidumbre y se prohíben decisiones que exijan más precisión.

## 4. Orden, duplicados y continuidad (política determinista de LAB00)

| Situación | Resultado | Código |
|---|---|---|
| Mismo `obs_id` y contenido idéntico | no se entrega; cuenta | `duplicate_identical` |
| Mismo `obs_id`, contenido distinto | rechazo | `conflicting_duplicate` |
| `seq` ≤ último | rechazo | `out_of_order` |
| `t_origin_us` menor que el último (mismo reloj) | rechazo | `time_regression` |
| `seq` salta | se admite; `continuity="gap"`; aviso `seq_gap`; no se rellena | — |
| Edad a la llegada > TTL | no admitida; aviso `stale_on_arrival` | `stale_on_arrival` |
| Reloj avanza sin muestras y la última válida supera el TTL | `state()` → `expired`; aviso `expired` (una vez por transición) | — |
| Dos pistas/sesiones con el mismo `track_id` local | aisladas por clave completa | — |
| Fin de flujo con episodio abierto | cierra con `end_observed=false`, `closure_reason="stream_end"` | — |

Reinicio de fuente: nueva `generation` (los contadores de `seq` empiezan de nuevo) y nueva clave de pista.

## 5. Estado

`session.state(source_id)` → `StateView(validity, reason, age_us, last_valid_obs_id, continuity, observation)`.
`validity ∈ valid | expired | none | degraded | clock_incomparable`. **Consultar no rejuvenece**: la edad se recalcula con el reloj actual.

## 6. Evento (`josvision.event/1`)

Un episodio genera **un registro por fase** (mismo `event_id`): `confirmed` y `closed`.

| Campo | Significado |
|---|---|
| `event_id` | determinista: `tipo:sesión:fuente:g<gen>:<pista>:<lado>:<start_us>` (igual al reproducir). |
| `type` | `arm.raised` (por brazo, `attrs.side`) y `arms.raised_both` (bilateral, `attrs.side="both"`). |
| `phase`, `at_us` | fase y **instante de confirmación** de esa fase. |
| `start_us`, `start_observed` | primer instante compatible; si `start_observed=false` es **cota inferior** (el gesto ya estaba en curso). |
| `end_us`, `end_observed` | primer instante compatible con el final; `null` si se desconoce. |
| `last_observed_us` | último instante realmente observado (útil cuando `end_us` es `null`). |
| `closure_reason` | `released` · `signal_lost` · `subject_lost` · `stream_end` · `session_error`. |
| `refs` | ids de observaciones: `prev` (anterior al inicio), `start`, `confirm`, `end`, `close`, `last_observed`. |
| `rule` | nombre, versión, `params_hash` y parámetros efectivos. |

`summarize_gestures(events)` produce la **salida combinada**: izquierdo, derecho o bilateral, una vez cada uno; los episodios por brazo que se solapan con uno bilateral quedan absorbidos (sus transiciones no cuentan como gestos independientes).

## 7. Reglas de `arm.*` (versión `arms-1`)

Altura relativa `h = (y_hombro − y_muñeca)/escala`, escala = distancia entre hombros en unidades de alto de imagen (mín. 0,05).
`h ≥ +0,2` compatible-alto · `h ≤ −0,2` compatible-bajo · entre ambos neutro (histéresis). Confirmar inicio tras **150 ms** continuos de compatible-alto;
confirmar final tras **200 ms** continuos de compatible-bajo; hueco máximo entre muestras utilizables **250 ms**. Con la geometría de control (hombros a Y=0,40, 0,30 de separación)
el margen 0,2×0,30 equivale a **0,06 en Y**. Sin escala fiable el analizador declara `scale_unavailable`, **no infiere episodios** y no invalida las observaciones.
Elevación y desplazamiento son independientes (`ArmMetrics.side().cls` / `.wrist_speed_rel_s`).

## 8. Diagnóstico

`session.summary()`: `received`, `admitted`, `duplicates_identical`, `rejected{código:n}`, `stale`, `seq_gaps`, `events_emitted`, `ticks`, `degradations`,
`stage_calls`, `stage_time_ns` (volátil), `consumer_errors`, `consumers{…entregas, errores, razón de retirada}`, `window_max_samples`, `capabilities_*`, `max_age_us`, `entries` (acotado a 200).

## 9. Persistencia (`josvision.run/1`)

```
<raíz>/<run_id>/            run_id nuevo: nunca sobrescribe (FileExistsError)
  manifest.json             format, software_version, status, close_reason, config efectiva, source, profile,
                            capabilities, joint_schema, clock, calibration {"status":"absent"}, provider, files{sha256,lines}
  samples.jsonl             observaciones admitidas y {"schema":"josvision.tick/1","tick_us":N}
  events.jsonl              registros de evento
  diagnostics.json  metrics.json(volátil)  consumers/*.json  report.html      (escritos por el laboratorio)
```

`status`: `open` (escribiendo o muerto sin cerrar) · `complete` · `interrupted` (fallo controlado). **Solo `complete` con huellas y recuentos coincidentes es una ejecución válida** (`IncompleteRunError` en otro caso).
El lector usa JSON estricto (`NaN`/`Infinity` rechazados), no ejecuta nada del archivo y localiza el fallo (`samples.jsonl:3`).
Git conserva solo ejemplos pequeños/sintéticos; `*.jsonl` y `runs/` están ignorados y los resultados locales viven fuera de las rutas servidas por la web.

## 10. Compatibilidad

Aditiva dentro de la misma mayor: campos nuevos opcionales se ignoran; mayor desconocida → `UnsupportedVersion`. Migración: lector nuevo + conversor explícito, nunca reinterpretación silenciosa.

## 11. Ejemplos

Válido (resumido): ver `packages/josvision/tests/test_types.py::pose()`.

Inválidos, todos ensayados (`test_types.py::test_rejections_are_diagnosable`):

| Entrada | Código |
|---|---|
| sin `obs_id` | `missing_field` |
| `seq: true` | `bad_type` |
| `t_origin_us: -1` | `impossible_time` |
| `x: 1.5` | `coordinate_out_of_range` |
| `x: NaN` (en JSON) | `non_finite_number` |
| articulación visible sin coordenadas | `missing_field` |
| `third_arm` | `unknown_joint` |
| recepción antes del origen, mismo reloj | `impossible_time` |
| `schema: josvision.obs/9` | `unsupported_version` |

## 12. Recorrido completo de una muestra hasta una decisión externa («pared»)

1. El proveedor emite `Observation(t_origin_us=310 000 000 − …)`: el instante de origen es el del movimiento, `t_err_us=30 000`, `t_recv_us` = llegada.
2. `Session.ingest` valida, descarta duplicados, comprueba orden y **edad** (`recv − origen`); si supera 300 000 µs, **no entra** y el consumidor recibe `Degradation(stale_on_arrival)`.
3. Se escribe en `samples.jsonl`, se alimenta `ArmAnalyzer` (una vez) y se entrega la **misma** muestra a los consumidores.
4. Un consumidor de juego aplica **su** política con `josvision_lab.wall_timing.evaluate_wall_move` (instante 0 = señal audible):

| Movimiento | Recepción | Edad | Intervalo ±30 ms | Veredicto |
|---|---|---|---|---|
| −50 ms | +210 | 260 | [−80, −20] | `no_penalty` (`before_signal`) |
| +150 | +230 | 80 | [120, 180] toca 150 | `no_penalty` (`interval_touches_limit`) |
| +310 | +390 | 80 | [280, 340] > 150 | `penalizable` |
| +310 | +660 | 350 | — | `unevaluated` (`expired`) |
| pista dudosa / cámara movida / relojes incompatibles | — | — | — | `unevaluated` con razón recuperable |

Límites exactos ensayados: edad 300 ms válida, 301 ms caduca; límite 150 ms alcanzado ⇒ no sancionable. Margen de reacción, error temporal y caducidad son parámetros independientes.
La penalización, la ronda y el marcador **pertenecen al juego**; el núcleo solo entregó una muestra con origen, error, edad y razón de abstención.
Esta política solo prueba la lógica con datos sintéticos: **no mide** ningún retraso físico (ver [auditoría §3](auditoria.md#3-conclusión-crítica-para-bodyarena-tiempo-de-origen)).
