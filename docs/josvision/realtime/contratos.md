# Contratos del runtime (RT)

Fuente ejecutable: `packages/josvision-runtime/src/josvision_runtime/{timing,diagnostics,sync,transport,inference}.py`.
Los contratos del núcleo (`josvision.obs/1`, `josvision.event/1`) no cambian.

## 1. Identidad de fotograma — `FrameIdentity`

| Campo | Tipo | Regla |
|---|---|---|
| `scope` | texto | instancia lógica: `rf` · `ojos` · `lab` |
| `camera_id`, `session_id` | texto | no vacíos; el id numérico de cámara se repite entre RF y Ojos sin colisión |
| `generation` | int ≥ 0 | incrementa en cada (re)conexión; reinicia `seq` |
| `seq` | int ≥ 0 | dentro de la generación |
| `t_origin_us` | int ≥ 0 \| **null** | instante de origen; `null` = desconocido (nunca se inventa) |
| `origin_clock` | texto \| null | dominio del origen |
| `t_err_us` | int ≥ 0 \| **null** | error del origen; `null` = desconocido (no se finge 0) |
| `t_recv_us`, `recv_clock` | int, texto | llegada al receptor y su dominio |
| `width`, `height`, `fmt` | int, int, texto | tamaño y formato (`jpeg`, `raw_rgb`, `raw_bgr`) |
| `status` | texto | `ok` |

`frame_id = "<scope>:<camera_id>:<session_id>:g<generation>:<seq>"`.
Claves: `source_key=(scope,camera,session)`, `generation_key=(…,generation)`.
`origin_known`/`timing_known` indican si se puede calcular edad real de origen.

## 2. Reglas de reloj

- Toda marca lleva dominio. Comparar/restar dominios distintos lanza `ClockDomainError`.
- `OffsetTrack` estima `t_ref = t_local + offset + drift·(t_local−t0)` con incertidumbre
  (residuo + deriva + envejecimiento); un salto hacia atrás de la fuente reinicia la
  calibración y cuenta `restarts`.
- Nunca se resta directamente `Date.now()`/`performance.now()`/monotónico de máquinas distintas.

## 3. Contadores y reconciliación

Contadores: ver [diagnostico-inicial.md](diagnostico-inicial.md#5-instrumentación-añadida-contadores-canónicos).
Ecuaciones verificadas por `FrameCounters.reconcile(...)`; con `pending=0/0` en reposo
debe dar `unexplained == 0`. `frames_failed = frames_decode_failed + frames_inference_failed +
frames_invalid`.

## 4. Cobertura temporal

`CoverageContract(min_rate_hz, max_gap_us, max_age_us, min_samples)` →
`evaluate_coverage(...) → CoverageEvaluation(state, reason, samples, observed_rate_hz,
max_gap_us, age_us)`.

Prioridad: `SOURCE_LOST > INFERENCE_OVERLOAD > EXPIRED > INSUFFICIENT_COVERAGE
(no_samples | too_few_samples | gap_exceeds_max) > DEGRADED (rate_below_min) > OK`.
`race` no se rellena; un hueco declara cobertura insuficiente.

## 5. Memoria

| Mecanismo | Contrato |
|---|---|
| `LatestSlot` | una ranura; `set` devuelve lo sustituido; `wait_newer(after, generation)` despierta si cambia la generación |
| `FrameHistory` | topes simultáneos `max_age_us`, `max_count`, `max_bytes`; rechaza duplicados exactos y mayores que `max_bytes`; `purge_generation` |
| `ObservationHistory` | inserción ordenada por `t_origin_us`; `max_age_us/max_count/max_bytes`; `remove_between`; `coverage(contract)` |
| `EventChannel` | tope `max_events`; duplicados por `event_id` (incluidos ya entregados, memoria acotada); desbordar → descarta el más antiguo, `pending_gap`, `gap_from` (primero perdido), `recovery_required`; `poll()` devuelve `(events, gap)`; `recover()` |
| `BoundedMailbox` | última-imagen-gana; `put` nunca bloquea |

## 6. Percepción publicada — `PublishedPerception`

`valid`, `reason` (`ok|no_result|expired|deadline_exceeded|degraded|low_quality|
degraded_quality|capability_missing|out_of_order|stale_generation|unknown_frame|mismatch`),
`frame` (identidad), `pose` (estado/motivo/calidad/detectado/proveedor/articulaciones),
`age_us`, `age_kind` (`origin|recv|unknown`), `checks`.

Reglas: si no hay resultado válido, `valid=false` con causa; nunca se devuelve el
resultado anterior como vigente; un resultado viejo no retrocede el estado; caducar no
es lo mismo que «no haber visto nada».

## 7. Proveedor de inferencia — `ProviderInfo` / `PoseOutput`

`ProviderInfo`: `name, version, is_real, model, model_version, model_hash, hardware,
precision, input_size, joints, capabilities, limitations, available, unavailable_reason`.

`PoseOutput`: `joints{nombre:{x,y,visible,q}}`, `status(ok|degraded|no_subject)`,
`reason`, `quality`, `detected`, `provider`, `is_real`.
Reglas de escena (idénticas a la ficha MediaPipe y `bench.js`): `no_subject`,
`multiple_persons`, `low_quality` (media q<0.5 o sin puntos fiables), `body_cut`
(alto <30 % o punto a ≤2 % del borde). Punto no visible ⇒ `x=y=null` (nunca 0).
Un proveedor no disponible lanza `ProviderUnavailableError`; no hay fallback a simulado.

## 8. Transporte — mensaje binario `JVR1`

```
"JVR1" (4) | meta_len (u32 BE) | payload_len (u32 BE) | meta_json (UTF-8) | payload
```

- `meta.type` ∈ `frame` (imagen + metadatos en el mismo mensaje), `observation`,
  `event`, `diagnostics`, `events_gap`, `hello_ack`; `v=1`.
- `frame.meta`: `frame` (identidad completa), `pose`, `provider`, `t_pub_us`,
  `server_clock`, `valid`, `reason`, `quality`.
- WebSocket: `GET /ws?channel=<scope:camara>&mode=video|observations&token=<hmac>`.
  Token HMAC-SHA256 por ventana de 300 s (se acepta la anterior); rechazo HTTP 403;
  expiración en sesión → cierre `4001`; consumidor bloqueado > `stall_timeout_s` →
  cierre `4002`. Solo loopback.
- HTTP: `/healthz` (vivo), `/readyz` (listo: proveedor/fuente/modelo/perfil; 200/503),
  `/status`.

## 9. Errores del transporte de código

`encode_message`/`decode_message` → `TransportError` con motivo (magic, longitudes,
JSON inválido, tamaño). Entradas truncadas/corruptas rechazadas.

## 10. Endpoint HTTP `rf-live` `/live/latest` (compatibilidad)

Cabeceras: `X-Frame-Seq`, `X-Frame-Generation`, `X-Frame-At`, `X-Frame-Age-Ms`,
`X-Wait-Ms`, `X-Frame-Skipped` (fotogramas entre `after` y el actual no entregados a ESTE
consumidor), `X-Frame-Same` (bytes idénticos al anterior), `X-Source-Seq`.
`after` > secuencia actual o `gen` distinto ⇒ respuesta inmediata (nunca espera eterna).
`X-Frame-Replaced` se elimina (contaba todos los fotogramas producidos).

## 11. API de leases del servicio autónomo (`rf-josvision-runtime`)

Servicio loopback (`127.0.0.1:8795`) propietario del motor. `LabUI` solo consume esta API.

| Método y ruta | Contrato |
|---|---|
| `POST /v1/leases` | Crea/adquiere una lease para `(scope, instance, camera_id, source_kind, provider, profile)`. Adquisición **atómica** por clave (single-flight). Devuelve `lease_id`, `runtime_id`, `runtime_key` (pública, sin URLs ni secretos), canal JVR1, ticket HMAC renovable, `heartbeat_interval_s` (2 s), `ttl_s` (6 s), `expires_at_s`, estado del runtime y del origen. Cada adquisición devuelve una `lease_id` distinta. |
| `GET /v1/leases/<lease_id>` | Lease + `status` del runtime (métricas, diagnósticos, cobertura, `timing_known`, proveedor, perfil, revisión). 404 `LEASE_UNKNOWN`. |
| `POST /v1/leases/<lease_id>/heartbeat` | Renueva `expires_at_s` y ticket. 404 `LEASE_EXPIRED` si expiró/no existe. |
| `POST /v1/leases/<lease_id>/ticket` | Emite ticket HMAC nuevo para reconexión sin recrear motor. |
| `DELETE /v1/leases/<lease_id>` | Libera la lease. **Idempotente** (200 repetible). Si era la última lease inicia el cierre limpio del runtime tras `grace_s`. |
| `GET /v1/leases` | Lista de leases activas + `transport.port` autorizado (usado por LabUI para validar el proxy WS). |
| `GET /v1/runtimes/<runtime_id>` | Resumen/estado del runtime compartido. |

Invariantes:
- Un único runtime por clave; `runtime_id` identifica el motor y `lease_id` al consumidor.
- Cerrar/expirar una lease no interrumpe otras; el runtime se cierra solo al desaparecer
  su última lease (más `grace_s`).
- Creación fallida no deja runtime huérfano ni entrada parcial.
- `DELETE` `idempotente`; `heartbeat`/`ticket` sobre lease expirada → 404.
- Los endpoints `/sessions` (POST/GET/DELETE) son **adaptadores explícitos** a leases:
  cada POST es una lease nueva y `DELETE` solo libera esa lease.

Errores JSON: `{"error": {"code": "...", "message": "..."}}` con `CONFIG_INVALID` /
`CAMERA_UNKNOWN` (400), `provider_unavailable` (503), `CAPACITY_EXCEEDED` (429),
`LEASE_UNKNOWN`/`LEASE_EXPIRED` (404).

Proxy WebSocket de LabUI: `/rf/lab/ws` solo reenvía a `127.0.0.1:<transport.port>` si el
`channel` pertenece a una lease vigente reportada por el servicio; en otro caso responde
403 (no es proxy abierto). El puerto interno nunca se expone al navegador.
