# ADR-0018: Validación en servidor de LAT-01 y evidencia para aprobación

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Sustituye en parte:** comportamiento de
`record_attempt`/`decide` para LAT-01 introducido con ADR-0015.

## Contexto
GL contiene únicamente LAT-01 y bloquea PER-04/PER-05. En la implementación anterior la
interfaz impedía parcialmente usar el esqueleto sintético, pero el backend no validaba las
condiciones de aprobación: un intento con métricas declaradas por el cliente o una
revisión obsoleta podía aprobar la tarjeta. Además, LAT-01 mide latencia en un tramo
parcial (servidor→pantalla); la latencia física no estaba medida.

## Decisión
1. Las métricas de LAT-01 se leen SIEMPRE del registro del servidor
   (`RuntimeRegistry`), creado por `RuntimeService` a partir de sesiones reales del motor
   (`POST /rf/lab/api/realtime/sessions`); el navegador solo aporta
   `runtime_session_id`. Las métricas declaradas por el cliente se ignoran.
2. `validate_lat01_attempt(record, expected_revision, camera_ref)` exige:
   revisión igual a la del gate, cámara igual, `source_real` y no sintética, proveedor
   real (`is_real=true`), ≥20 muestras con `p50/p95/analyzed_fps/input_fps`, cero
   `identity_mismatches`/`expired_used`, sin diagnósticos bloqueantes, cobertura `OK`,
   `timing_known=true`, perfil satisfecho y **latencia física medida**.
3. `record_attempt` para LAT-01 rechaza `mode != camera` (`EVIDENCE_SYNTHETIC`), exige
   `runtime_session_id` en intentos positivos y guarda `validation{eligible, reasons,
   checks}` y un resumen sin URLs/secretos. Los intentos **negativos** se pueden registrar
   aunque el motor no alcance el rendimiento (T-RT10-17).
4. `decide(accepted)` para LAT-01 exige `validation.eligible` y `outcome=passed`; si no,
   `ACCEPTANCE_BLOCKED` con razones. `decide(rejected)` siempre está permitido.
5. El runtime de laboratorio está apagado por defecto (`JOSVISION_LABUI_REALTIME=0`);
   solo acepta URLs locales del laboratorio y nunca devuelve URLs/credenciales.
6. La UI muestra el estado de aptitud sin declarar «Tiempo real» con reloj parcial o
   proveedor simulado; la latencia física se muestra «SIN MEDIR».

## Consecuencias
- LAT-01 no aprobada en esta entrega (falta latencia física); G2 sigue bloqueado; G1 y su
  historial se conservan.
- Pruebas: `tests/test_realtime_lat01.py` (catalog/GL, rechazos, sesión sintética no
  elegible, `ACCEPTANCE_BLOCKED`, endpoint deshabilitado, revisión).
- Activación futura: `JOSVISION_LABUI_REALTIME=1` + proveedor real + calibración física.
