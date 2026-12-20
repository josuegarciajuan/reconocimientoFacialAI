# EXT02 · Descripción abierta, predicción y acción nueva

**Estado:** hipótesis de investigación posterior (**propuesto**). Reutilizable: registro, memoria, abstención. Nuevo: modelo de vídeo-lenguaje fuera del circuito inmediato, predictor de trayectorias, escenas reservadas. **Procedimiento compartido.** Solo fragmentos seleccionados y autorizados; toda salida distingue evidencia, hipótesis e información ausente. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Todo vive fuera del circuito inmediato y se apaga por perfil; revertir = desactivar. Reanudar desde `estado.json`.

<a id="ext021"></a>
### EXT02.1 · Descripción abierta

**Finalidad.** Describir fragmentos con un modelo de vídeo-lenguaje. Pregunta: ¿cuántas afirmaciones carecen de respaldo y cuántos hechos se omiten?
**Requisitos JV.** JV-07, JV-08.
**Dependencias.** EXT01.2.
**Entradas y datos.** Fragmentos autorizados con anotaciones.
**Alcance.** Comparación con anotaciones, omisiones, afirmaciones sin respaldo. Con solo articulaciones no se reconstruye una etiqueta ni el contenido de un bolsillo.
**Integración.** Consumidor lento, nunca en el camino inmediato.
**Implementación.** Plantilla de respuesta: evidencia/hipótesis/ausente.
**Comportamiento.** Falta información ⇒ «no hay información suficiente».
**Pruebas.** Anotaciones independientes; negativo: pregunta sobre un bolsillo.
**Métricas.** Omisiones, afirmaciones sin respaldo (por 100 afirmaciones).
**Entregables.** `evidencia/ext02-1.json`.
**Cierre.** Descripción con límites. Siguiente: EXT02.2. Repetible: preguntar.

<a id="ext022"></a>
### EXT02.2 · Predicción y atención

**Finalidad.** Predecir a corto plazo y priorizar zonas. Pregunta: ¿priorizar reduce costes sin perder acontecimientos periféricos?
**Requisitos JV.** JV-05, JV-06.
**Dependencias.** EXT01.1, LAB04.2.
**Entradas y datos.** Trayectorias de LAB04.
**Alcance.** Horizonte e incertidumbre; comparación con observaciones posteriores; la predicción orienta, no sustituye una observación confirmada en una penalización.
**Integración.** `nature="predicted"` siempre.
**Implementación.** Predictor lineal con varianza; asignación de atención.
**Comportamiento.** Incertidumbre alta ⇒ no prioriza.
**Pruebas.** Medición de coste y pérdida de periféricos; negativo: predicción nunca penaliza.
**Métricas.** Error de predicción (cm) por horizonte; acontecimientos perdidos/total.
**Entregables.** `evidencia/ext02-2.json`.
**Cierre.** Atención evaluada. Siguiente: EXT02.3. Repetible: ver predicción vs real.

<a id="ext023"></a>
### EXT02.3 · Acción nueva

**Finalidad.** Probar una acción no usada al configurar reglas. Pregunta: ¿qué se deduce de datos guardados, qué requiere revisar vídeo autorizado y qué es imposible?
**Requisitos JV.** JV-05, JV-07.
**Dependencias.** EXT02.1, EXT02.2.
**Entradas y datos.** Escenas reservadas con acciones nuevas.
**Alcance.** Aciertos, errores, cobertura, abstenciones; cómo convertir una hipótesis en capacidad evaluada con ejemplos y contraejemplos.
**Integración.** Proceso de promoción de hipótesis a capacidad.
**Implementación.** Etiquetado triple (deducible / requiere vídeo / imposible).
**Comportamiento.** Imposible ⇒ se declara.
**Pruebas.** Escenas ciegas; negativo: acción indistinguible con solo articulaciones.
**Métricas.** Aciertos, errores, cobertura, abstenciones.
**Entregables.** `evidencia/ext02-3.json`.
**Cierre.** Protocolo de promoción. Siguiente: VAL01. Repetible: nueva escena.
