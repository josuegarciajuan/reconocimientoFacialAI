# ADR-0010: El proveedor de pose vive en el laboratorio (fuera del núcleo) y es opcional

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** si otra aplicación necesita el mismo
proveedor sin depender de `josvision-lab` (posible extracción a rueda propia en LAB06).

## Contexto
La ficha LAB01 proponía `packages/josvision/src/josvision/providers/pose_onnx.py` como
dependencia opcional `josvision[pose]`. El encargo de esta ejecución impone que el núcleo
`packages/josvision` sea **solo biblioteca estándar y SIN cambios** (es la línea base
verificada por `verify_lab00.py`, que además prohíbe en el núcleo entorno, subprocesos y
hilos). El contrato público (`Source`, `Observation`, `JOINTS`, `Session`) ya basta para
cualquier proveedor.

## Decisión
1. El adaptador y el proveedor viven en `labs/josvision/src/josvision_lab/providers/`
   (`geometry.py`, `pose_onnx.py`, `video_pose.py`); el laboratorio declara el extra
   opcional `josvision-lab[pose]` (onnxruntime CPU, numpy, opencv-python-headless).
2. `packages/josvision` no se modifica; no se cambia la API y no se actualiza la línea base.
3. `onnxruntime` solo se importa dentro del backend real; un backend inyectable permite
   probar mapeo, geometría, contador y rechazos sin instalar el extra.
4. `JOSVISION_FORBID_PROVIDER=1` bloquea instanciar/ejecutar el proveedor; la reproducción
   usa solo `RunReplaySource` y nunca lo importa.

## Alternativas
* Añadir `providers/` al núcleo con extra `josvision[pose]`: habría exigido tocar el
  núcleo y relajar el verificación estática de «solo biblioteca estándar». Descartada en
  esta fase; se reevalúa si un consumidor real (LAB06) necesita instalar el proveedor sin
  el laboratorio.
* Proveedor en el motor facial (`motor/`): prohibido por aislamiento (JV-01/JV-10).

## Coste y consecuencias
El nombre del extra es `josvision-lab[pose]` y no `josvision[pose]`; queda documentado en la
ficha del modelo y en `operacion.md`. El núcleo conserva su línea base sin cambios.
