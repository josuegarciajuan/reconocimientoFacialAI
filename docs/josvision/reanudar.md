# Cómo reanudar (p. ej. «continúa con LAB01.1»)

Los archivos del repositorio son la fuente de verdad; ninguna conversación previa es necesaria.

1. **Leer, en este orden:** `AGENTS.md` → `spec/git-workflow.md` → `.opencode-git-workflow.json` → [README](README.md) → [estado.json](estado.json) → [auditoria.md](auditoria.md) → ADR 0005–0010 → ficha de la fase en [fases/](fases/) → evidencia citada.
2. **Aislar el trabajo:** en sesión manual `workflow_start` (slug de la subfase); dentro de josueCode, usar el worktree asignado. **No** ejecutar `workflow_finish` salvo que se pida integrar y publicar (ver [operacion.md](operacion.md#9-integración-y-publicación)).
3. **Comparar revisiones:** `git rev-parse HEAD` contra `estado.json → revision_comprobada` y `evidencia/lab00-resumen.json → tested_revision`; `git diff --stat <tested_revision>..HEAD -- packages labs docs/josvision`. Si cambió una dependencia, repetir las pruebas afectadas y explicar por qué.
4. **Confirmar la base:** `python3 labs/josvision/verify_lab00.py --out /tmp/opencode/<nuevo>` (12 pasos, ~2 min). Si falla, arreglar eso antes de avanzar.
5. **Ejecutar la subfase:** preparar datos y oráculo → modificación mínima → pruebas → registrar discrepancias → conservar el último escenario que funcionaba.
6. **Cerrar:** actualizar `estado.json` (estado, pruebas, evidencia, siguiente), la ficha, decisiones/ADR si cambian, y volver a pasar `labs/josvision/tools/check_plan.py`. Estados: `planificado → en_curso → implementado_sin_verificar → verificado` (o `bloqueado` con motivo). **No marcar** revisión del operador, integración ni publicación que no hayan ocurrido.
7. **Si se interrumpe:** anotar en `estado.json → pendientes` qué quedó hecho, qué no se intentó, el último fallo reproducible y el primer comando útil. Una segunda ejecución del mismo encargo no debe duplicar carpetas, ADR, resultados ni commits equivalentes: comprobar antes con `git log --oneline -- docs/josvision` y `ls docs/josvision`.

Siguiente paso recomendado: **prueba física de `live-run`** según
[guia-demo-en-vivo.md](guia-demo-en-vivo.md) (puerta 1 PENDIENTE → modo `--synthetic`) y
fijar los umbrales de operador de LAB03.2/LAB04. M1–M5 (live-run, LAB03–LAB05) están
implementados y probados con datos sintéticos en la rama
`work/20261220T211516Z-josvision-live-demo`; LAB02 está integrado en `main` (9f2bd62).
Siguiente subfase no iniciada: **LAB06.1** (bloqueada hasta verificar lo anterior). Ver
`estado.json → live_demo`, `lab03`, `lab04`, `lab05` y `evidencia/`.
**LAB02.1–LAB02.4** están implementadas y probadas con datos sintéticos
(`estado.json → lab02`, `evidencia/lab02-*.json`); solo falta la verificación física
(cámara de laboratorio, voluntario y segunda cámara para la latencia). Reproducir el
software con `python3 -m josvision_lab lab02-synthetic`.


## Reanudar el trabajo en tiempo real (RT-00…RT-12)

- Punto de entrada: [realtime/INFORME-AUDITORIA.md](realtime/INFORME-AUDITORIA.md).
- Comprobación rápida tras cualquier cambio: `python3 labs/josvision/verify_realtime.py --quick --out /tmp/opencode/<dir>`.
- Siguiente bloqueo real: latencia física y timestamps de origen del bridge
  ([realtime/pendientes.md](realtime/pendientes.md)). No se aprueba LAT-01 ni se avanza G2
  hasta la prueba física posterior a la auditoría.
