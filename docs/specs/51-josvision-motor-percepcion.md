# Spec 51 — JosVision: motor de percepción compartido

Índice breve; la documentación completa vive en **[`docs/josvision/`](../josvision/README.md)** (no se duplica aquí).

* Objetivo: biblioteca instalable e independiente del sistema facial para que aplicaciones distintas (BodyArena, FutbolLab, facial, vehículos) programen solo sus reglas.
* Estado (LAB00): paquete `packages/josvision/` y laboratorio `labs/josvision/` verificados con datos sintéticos. Sin vídeo real, cámara ni integración con aplicaciones reales; no modifica el motor, el panel, la BD ni los servicios.
* Requisitos: JV-01…JV-10 (ver [validacion.md](../josvision/validacion.md)).
* Decisiones: ADR [0005](../adr/0005-josvision-aislamiento-paquete-y-laboratorio.md)–[0009](../adr/0009-josvision-perfiles-de-capacidad.md).
* Plan de 15 fases / 56 subfases: [plan.md](../josvision/plan.md); registro canónico: [estado.json](../josvision/estado.json).
