# 32 — Agrupación de identidad: admisión verificada y nacimiento con evidencia

Estado: implementado 2026-12-07
Ámbito: `motor/core/identity_service.py`, `motor/stream_inference_worker.py`,
`motor/consolidar_nacidos.py`, `motor/core/config.py`.

## Síntoma reportado

El clasificador no agrupaba las fotos de la misma persona: creaba una persona
nueva en cada aparición.

## Medición en producción (`mail`, solo lectura, 2026-12-07)

| Métrica | Valor |
|---|---:|
| Personas en galería / fotos | 145 / 866 |
| Personas con un único embedding | 114 de 145 |
| Personas con una sola foto | 97 |
| Últimas 500 publicaciones: `provisional` | 154 (30,8 %) |
| … de esas, `late_new` | 141 |
| Ledger completo: `late_new` | 239 de 277 altas |
| Consolidación | 37 fusiones, **64 confirmadas como nuevas** |
| Rechazos de admisión `gray_score` | 251 |
| Nacimientos `new` (s1) p10/p50/p90 | 0,20 / 0,323 / 0,384 |

## Causas raíz

1. **La memoria de cámara y los refuerzos no enriquecían la galería.**
   `camera_memory` y `REINFORCE` devolvían `score=0`; el worker exigía
   `score >= identity_admit_min_score` y rechazaba el embedding (`gray_score`).
   El match agrupaba temporalmente la foto, pero la galería seguía con un solo
   vector: al caducar la memoria (90 s) o reiniciar, la persona volvía a nacer.
2. **`late_new` convertía cualquier observación aislada en persona.** Al caducar
   una sesión sin match se creaba identidad automáticamente.
3. **La consolidación excluía a los pendientes entre sí** (`exclude=other_pending`)
   y, tras 4 ejecuciones del bucle, los confirmaba como nuevos **sin haberlos
   comparado con nadie**. El fallback pendiente↔pendiente que documentaba el
   comentario no existía.
4. **La cuarentena de galerías imán no se aplicaba**: `person_encodings(...) or []`
   lanzaba `truth value of an array is ambiguous` sobre un ndarray; la excepción
   se absorbía y `_drop_magnet` devolvía los scores originales.
5. Los umbrales globales (match 0,40 / consolidación 0,50) no cubren la
   variación real de la misma persona (centroides mediana 0,35). No se bajan
   globalmente: se exige **evidencia temporal** (recurrencia) antes de nacer.

## Cambios

### A. Evidencia de admisión explícita
- `IdentityDecision` añade `admission_score`, `admission_source` y
  `admission_verified`.
- `camera_memory` transporta el coseno real contra la referencia memorizada.
- `REINFORCE` transporta la coherencia de la observación contra el centroide
  previo de la sesión (`_Session.last_add_cos`).
- El worker usa esa evidencia para la puerta `identity_admit_min_score` y para
  `session_verified`, sin relajar frontalidad, tamaño, duplicado ni margen.
- La memoria solo se siembra con matches contra galería (no se re-siembra desde
  una decisión de memoria): evita deriva de la referencia.

### B. Nacimiento con evidencia (pool de candidatos)
- `identity_late_birth_policy="confirmed"` (default): una sesión que caduca sin
  match **no crea persona**; se guarda como `_Candidate` (TTL 900 s, máx 256).
- Una observación que no encaja en ninguna sesión abierta se compara con los
  candidatos de su cámara (`identity_candidate_cos=0,45`); si coincide, se
  acumula y nace **una única vez** cuando reúne evidencia:
  `identity_candidate_min_obs=2`, `identity_candidate_min_span_s`, una
  observación frontal y lado ≥ `identity_birth_min_side`.
- Al confirmarse, el nacimiento publica el mejor recorte del candidato y sus
  mejores embeddings.
- `identity_late_birth_policy="always"` recupera el comportamiento anterior.

### C. Admisión con metadatos por embedding
- `AdmissionCandidate` (embedding + sharpness + face_side + pose + yaw/pitch +
  key). Antes se guardaban vectores sueltos con los metadatos de la
  representante: un perfil podía entrar como frontal.

### D. Consolidación
- Pendiente↔pendiente implementado de verdad: si no hay candidato confirmado, se
  compara con las otras pendientes y se fusiona en la canónica
  (`canonical_member`).
- `attempts` solo se incrementa cuando existía al menos otra persona con la que
  comparar; una identidad aislada no se "confirma" por repetir el bucle.
- El filtro final de la cola ya no descarta por plazo duro a identidades que
  nunca pudieron compararse.

### E. Cuarentena de galerías
- `_drop_magnet` comprueba `encs is None or len(encs) < 4` (sin `or []`).
- Los fallos estructurales se cuentan (`gallery_quarantine_errors`) en lugar de
  desaparecer en silencio.

## Flags nuevas

| Variable | Default | Efecto |
|---|---|---|
| `RF_IDENTITY_EVIDENCE_ADMISSION` | 1 | Admisión con evidencia de memoria/refuerzo |
| `RF_IDENTITY_LATE_BIRTH_POLICY` | `confirmed` | `always` recupera el alta al caducar |
| `RF_IDENTITY_CANDIDATE_COS` | 0,45 | Coherencia para acumular candidatos |
| `RF_IDENTITY_CANDIDATE_MIN_OBS` | 2 | Observaciones para nacer |
| `RF_IDENTITY_CANDIDATE_MIN_SPAN_S` | 1,0 | Separación temporal mínima |
| `RF_IDENTITY_CANDIDATE_TTL_S` | 900 | Vida del candidato |
| `RF_IDENTITY_CANDIDATE_MAX` | 256 | Tope de candidatos por local |

## Verificación

- `pytest motor/tests`: **1088 passed, 1 skipped**.
- `motor/tests/test_agrupacion_identidad.py` (nuevo, 7 casos): memoria de cámara
  enriquece galería, refuerzo expone evidencia, observación aislada no nace,
  recurrencia nace una vez, cuarentena con ndarray, consolidación entre
  pendientes y no confirmación sin comparar.
- Tests antiguos de `late_new` actualizados a la nueva política; el camino
  `always` conserva cobertura.

## Operación posterior

Tras desplegar en las dos instancias, **se reinicia la captura desde cero**
(`deploy/reset_all.sh --instance mail --yes --start` / equivalente `ojos`) para
medir la política nueva sobre una galería limpia. Backup previo obligatorio.

Seguimiento a 24–48 h: `provisional` < 15 %, `late_new` < 5 %, personas con un
solo embedding < 20 %, p50 de encodings ≥ 5, 0 falsos merges.
