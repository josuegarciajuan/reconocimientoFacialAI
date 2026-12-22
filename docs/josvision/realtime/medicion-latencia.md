# Medición temporal y latencia real (RT-09)

## 1. Etapas y marcas

| Marca | Significado | Disponible hoy |
|---|---|---|
| `T_SOURCE` | captura física o timestamp de origen | solo si la fuente lo da (`origin_known`); MJPEG = desconocido |
| `T_RECEIVE` | llegada al receptor | `FrameIdentity.t_recv_us` |
| `T_DECODE_START/END` | decodificación | parcial (cabecera JPEG en la fuente; `decode_p95_ms` = SIN MEDIR) |
| `T_INFERENCE_QUEUE` | encolado/despacho | `expected_at` en el asociador; hora de dispatch del planificador |
| `T_INFERENCE_START/END` | inferencia | medido con reloj monótono local (`inference_us`) |
| `T_ANALYSIS_END` / `T_PUBLISH` | asociación y publicación | `t_pub_us`, latencia interna `T_RECEIVE→T_PUBLISH` |
| `T_CLIENT_RECEIVE` | llegada al consumidor | opcional (reloj del cliente, dominio distinto) |
| `T_RENDER_REQUEST` / `T_PRESENT` | presentación | solo por informe del cliente (`present` por WS); en el banco: canvas + `performance.now` |
| **latencia física completa** | movimiento real → píxel presentado | **SIN MEDIR** (requiere calibración externa) |

## 2. Reglas de honestidad

- No se resta directamente `Date.now()` con `performance.now()` ni relojes de máquinas
  distintas: `ClockDomainError`/`OffsetTrack`.
- Valor desconocido = `null`/`None` o `SIN MEDIR`/`DESCONOCIDA`/`ESTIMADA`; **nunca 0**.
- El RTT/2 no se usa como latencia unidireccional exacta.
- Se distinguen: latencia de adquisición (`source_age`), interna del motor
  (`T_RECEIVE→T_PUBLISH`), de percepción (con inferencia), de distribución (transporte) y
  de representación (render). La física completa solo con referencia válida.
- Las ventanas (corta 2 s, reciente 10 s, acumulada) se informan juntas: una ventana
  corta no oculta un problema anterior.

## 3. Estadística

`summarize(values, budget)` → `n, ignored_invalid, ignored_negative, mean, median,
p50, p90, p95, p99, max, min, stdev, jitter, out_of_budget, out_of_budget_fraction`.
Percentil por rango más cercano (igual convención que `bench.js`). `TimeSeries` añade
`trend_per_s` (pendiente por mínimos cuadrados) y `growth_recent_ms` (media corta − media
reciente). Valores `None`, no finitos, booleanos o negativos se ignoran **y se cuentan**.

Detección:
- retardo alto constante (1000 ms) → `p95` alto con `trend≈0` (no «acumulación»);
- acumulación (20→500 ms) → `trend>0` y `growth>40 ms` → `LATENCY_ACCUMULATING`;
- pico puntual → `max` alto con `trend≈0` (no se confunde con acumulación).

## 4. Calibración física (procedimiento; pendiente de ejecutar en persona)

`calibration.py` aporta todo lo necesario:
1. `FlashSchedule(start_us, period_us, count)` genera eventos de referencia con
   `event_id` estable (`flash-0000`…).
2. Un patrón de destellos se muestra en el dispositivo; una **cámara externa de alta
   velocidad** graba pantalla y entorno.
3. `detect_flashes(samples[(t_us, luma)])` detecta flancos de subida (umbral, separación),
   declara `sin contraste` si no hay señal.
4. Se introducen referencias (`add_reference`) y presentaciones observadas
   (`add_observation`) con sus dominios de reloj.
5. `CalibrationAnalyzer.analyze(tolerance_ms=...)` devuelve:
   `expected, observed, matched, lost_ids, unexpected_ids, incomparable_ids, loss_rate,
   latency_ms{…}, tolerance_ms, within_tolerance, verdict (PASS|FAIL|MEASURED|UNKNOWN)`.

Los eventos perdidos se declaran (`lost_ids`, `loss_rate`) y **no** se excluyen para
mejorar percentiles. Si los relojes no son comparables ⇒ `UNKNOWN`.

Pruebas sintéticas: 100 eventos con retraso conocido recuperados (T-RT09-14); 2 perdidos
declarados (T-RT09-15); relojes no comparables ⇒ `UNKNOWN`; detección de destellos.

### 4.1 Método `screen_loopback_flash` (bucle con una sola pantalla)

Alternativa sin cámara externa de alta velocidad: una sola pantalla muestra una zona
negra casi a pantalla completa que se pone blanca 300 ms cada 2000 ms (serie de **24
destellos**, ≈ 48 s). La cámara del laboratorio apunta **solo** a esa zona y el visor
JVR1 se decodifica en un canvas *offscreen* (nunca se muestra en pantalla, para evitar
realimentación). Cada destello se empareja con el flanco de subida de luma observado en
`[t_flash, t_flash + 1500 ms]`; `latencia = t_seen − t_flash`. Se descartan pares con
relojes no finitos o latencia fuera de `[0, 5000] ms`, y se exige **≥ 20 destellos
válidos**.

- `method="screen_loopback_flash"`, `source="screen_loopback_measurement"`.
- `uncertainty_ms = display_refresh_ms` (periodo de refresco medido por `p95` de los
  deltas de `requestAnimationFrame`), nunca menor que el refresco de pantalla.
- `display_refresh_ms` debe ser finito en `[4, 100] ms`; si no,
  `physical_display_refresh_invalid`. `uncertainty_ms < display_refresh_ms` ⇒
  `physical_uncertainty_invalid`.
- Los percentiles p50/p95/p99 usan rango más cercano (igual que `summarize`) y se
  someten a los mismos umbrales del perfil que la calibración externa.

Cuando la validación contra el perfil rechaza la calibración (p. ej.
`physical_p95_exceeds_profile` / `physical_p99_exceeds_profile`), el endpoint
`POST /rf/lab/api/realtime/sessions/<sid>/calibration` responde **HTTP 200** con
`ok: false`, `reasons`, la calibración medida (`p50_ms`/`p95_ms`/`p99_ms`) y el bloque
`internal` con las métricas internas del motor (p50/p95/p99, FPS de entrada/analizada,
muestras, duración y `timing_known`). La página `/rf/lab/calibrate` muestra igualmente
esos números, la lista de latencias medidas y las razones del rechazo para poder estudiar
el fallo. Toda calibración (aceptada o rechazada) se guarda como evidencia en
`calibration_attempts` del estado del laboratorio (lista acotada a 100 entradas, con
p50/p95/p99, muestras, incertidumbre, refresco, método, motivo y `ok`); solo las
aceptadas se persisten además en `calibrations` y se adjuntan a la sesión.

Pruebas: `tests/test_cor01_validacion.py` y `tests/test_labui_calibration.py`
(aceptación/rechazo del método, percentiles, persistencia e inyección por sesión, y
regla de cobertura de `source_timing_unknown`).

## 5. Inyección de retraso (T-RT00-03, medido)

`synthetic` con `origin_lag_us` = 50/100/250/500/1000 ms; `source_age p95` medido:

| Inyectado (ms) | Medido p95 (ms) | Error | Dentro de tolerancia (±60 ms) |
|---:|---:|---:|---|
| 50 | 50,8 | +0,8 | sí |
| 100 | 100,5 | +0,5 | sí |
| 250 | 250,8 | +0,8 | sí |
| 500 | 503,7 | +3,7 | sí |
| 1000 | 1001,3 | +1,3 | sí |

El retraso se atribuye a la etapa de adquisición; la latencia interna (`T_RECEIVE→T_PUBLISH`)
no crece con él. Si la fuente no da timestamps, la edad de origen queda `None` y el informe
declara `SOURCE_TIMING_UNKNOWN` (no se puede separar buffering del emisor).

## 6. Preparación de la próxima prueba física

Ver [pendientes.md](pendientes.md) y la sección 13 de [INFORME-AUDITORIA.md](INFORME-AUDITORIA.md).
Antes de ejecutarla: el bridge/emisor de la webcam debería exponer un timestamp de captura
(cabecera HTTP) para poder certificar `source_timing_known`; sin ello LAT-01 podrá medir
FPS y latencia interna, pero no latencia física completa.
