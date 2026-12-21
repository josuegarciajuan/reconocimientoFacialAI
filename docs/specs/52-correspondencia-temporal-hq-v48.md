# 52 — Correspondencia temporal de la ruta HQ (V4.8 C06)

Este documento fija el **modelo real** de correspondencia temporal de la captura
HQ (stream principal) para que no se presente como algo que no es.

## Qué se guarda y qué se verifica

1. Cuando una cara procesable (MATCH, PROVISIONAL, REINFORCE o diferido) se
   evalúa en `InferenceWorker._handle`, el único punto de disparo
   (`_maybe_request_hq`) construye un **contexto de pase** con:
   `camera_id`, `event_id`, `session_key`, `frame_idx`, `ts` (instante del
   fotograma de análisis original), `bbox`, `roi_norm` (0..1), `ref_size` y la
   **trazabilidad real** del fotograma original: `frame_id`, `frame_sha256`,
   `frame_bytes`, `frame_retrievable`, `clock_domain`.
2. La trazabilidad NO se auto-declara: se recupera el fotograma original de la
   fuente real (buffer/retro) mediante `frame_resolver`. Si no se puede
   recuperar, `frame_retrievable=False` y la huella/tamaño quedan vacíos.
3. Un fotograma HQ que llega al worker como `hq_confirm` se evalúa con
   `_hq_temporal_state`:
   - se exige `frame_id`, `frame_bytes > 0`, dominio de reloj conocido,
     `frame_sha256` y `event_id` coincidente;
   - se recupera otra vez el fotograma original y se exige que su
     **sha256 y tamaño coincidan**;
   - si falta fuente, huella o hay incoherencia ⇒ `unknown` o `incompatible`,
     y **ambos rechazan la confirmación** sin mutar identidad.
4. El fotograma HQ asociado a la sesión es un **fotograma principal reciente**
   (capturado por la sesión main caliente hasta ~18 s después del pase según
   `hq_assist_max_age_s + open_timeout`), **no** necesariamente el fotograma
   principal del instante exacto del evento.

## Qué NO es

- **No es recuperacion historica** (tampoco recuperación histórica) del
  fotograma principal del instante exacto del evento. Si el objetivo exigiera
  ese fotograma exacto habría que implementar un almacén histórico del main;
  hoy no existe y no se declara.
- No se aceptan metadatos auto-declarados (`frame_retrievable=True` por
  defecto, `ts` sin dominio de reloj, etc.). Cualquier `unknown` o
  `incompatible` se rechaza.

## Cobertura del contexto

- La vigencia del contexto (`ctx_ttl`) cubre la latencia real de apertura del
  main (~11 s p95), la ventana y el keepalive; se refresca mientras la sesión
  HQ está activa (refrescar el contexto de una sesión activa no abre RTSP y no
  queda bloqueado por el governor).
- Un fotograma sin contexto de pase se descarta de forma explícita y
  contabilizada (`orphan_discarded`), nunca se reutiliza como pase nuevo ni se
  asigna a otra cara.
