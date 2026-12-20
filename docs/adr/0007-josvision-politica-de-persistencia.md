# ADR-0007: Persistencia de laboratorio en directorio por ejecución (manifiesto JSON + JSONL)

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** si el volumen supera lo razonable para archivos (EXT01.2) o se necesitan consultas históricas frecuentes.

## Contexto
JV-07 exige reproducir y explicar. El proyecto ignora `*.jsonl`, `runs/` y `data/` en Git (git = código, no datos).

## Decisión
`<raíz>/<run_id>/{manifest.json, samples.jsonl, events.jsonl, diagnostics.json, consumers/, metrics.json, report.html}`. Escritura incremental con hash sha256 y recuentos en el manifiesto; `status ∈ open|complete|interrupted`; solo `complete` con huellas coincidentes es válida. **No se sobrescribe** (`mkdir` falla si existe). Lectura con JSON estricto, sin ejecutar código. Git conserva únicamente un resumen (`evidencia/lab00-resumen.json`) y fixtures pequeños.

## Alternativas
* SQLite: consultas cómodas, pero introduce esquema, migraciones y bloqueos; innecesario para LAB00. Se reconsidera como **proyección** independiente en EXT01.2.
* Un solo JSON por ejecución: obliga a acumular en memoria (incumple T13).
* Pickle/NumPy: ejecutaría código al leer o perdería legibilidad; descartada.

## Coste y consecuencias
El hash por línea cuesta CPU mínima; editar a mano una ejecución la invalida (intencionado). La política de retención de datos reales se decide en LAB01.1.
