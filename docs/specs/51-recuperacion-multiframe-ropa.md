# 51 — Recuperación multifotograma y ropa contextual (sin bajar umbrales)

Estado: implementación incremental en worktree; no cambia umbrales faciales.

## Cambios aplicados

- `motor/core/hq_frame_provider.py`: sin PTS reales la hora asignada al paquete
  es la de recepción (mínimo monotónico de 1 ms), no un paso fijo de 0,04 s.
  `CompressedPacket` registra `clock_domain` y `pts_synthetic`.
- `motor/core/rescue_policy.py`: se admiten a recuperación los motivos
  `gray_pending` y `low_faceness_pending_improvement` (sin relajar identidad);
  `select_material_diverse` evita conservar siempre los cuatro primeros recortes.
- `motor/core/rescue_queue.py` y `motor/stream_inference_worker.py`: el permiso
  de goteo concedido al planificador se respeta al despachar; la pausa manual y
  CRÍTICO siguen bloqueando. El material de rescate se selecciona por diversidad.
- `motor/core/hq_history.py`: `HistoryFrame.recovery_members` transporta un lote
  acotado de originales diversos de la misma pista; el candidato único histórico
  permanece compatible.
- `motor/stream_runner.py` y `motor/stream_inference_worker.py`: entrega
  deduplicada por miembro del lote; ruta independiente para pistas sin persona.
- `motor/core/identity_service.py::recover_with_originals`: alimenta la decisión
  normal con varios originales y solo devuelve una decisión cuando las puertas
  faciales vigentes la permiten; `confirm_with_hq` conserva su contrato.
- Módulos nuevos: `recovery_contracts.py`, `recovery_spool.py`,
  `recovery_scheduler.py`, `recovery_selection.py`,
  `contextual_corroboration.py`, `audit/recovery_report.py` y
  `audit/replay_recuperacion.py`.
- El worker puede persistir lotes compactos en `RecoverySpool` cuando se
  configura `recovery_spool_root` (`RF_RECOVERY_SPOOL_ROOT` en `.env`/entorno);
  el planificador durable consume bundles con permiso del gobernador y aplica
  la decisión por el escritor único. Por defecto queda desactivado y no altera
  el flujo existente.
- La entrega multiframe exige validación temporal/procedencia antes de la
  recuperación, deduplica por original y confirma la petición padre solo cuando
  todos los miembros terminaron; un fallo de miembro manda NACK del padre.
- `RF_CONTEXTUAL_CORROBORATION` (`off|shadow|active`) integra la evaluación
  contextual como observación auditable; nunca modifica por sí sola la
  identidad facial ni admite embeddings débiles.
- El worker conserva el mejor original y diversidad temporal; un ACK de
  miembro no puede cerrar el lote completo antes de tiempo.
- El replay de `replay_pases.py` usa el fotograma real de cada candidato y
  solo cuenta como recuperación una identificación con persona.

## Invariantes

- No se cambian umbrales de detección, match, secure, margen ni calidad facial.
- La ropa solo corrobora dentro de la banda existente, con ancla previa segura,
  misma cámara, frescura y vetos facial/geométrico; nunca crea identidad ni
  admite embeddings débiles.
- Un fallo temporal (`unknown`) no se convierte en captura demostrada.
- El replay de evaluación es determinista, aislado y sin `--apply`.

## Verificación

Las pruebas nuevas y las regresiones relacionadas se ejecutan en el worktree
de implementación antes de `workflow_finish`. El resultado de cada ejecución se
registra en la sesión de implementación.
