# MOV02 · Coche de 10 × 10 cm

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** El coche se maneja **con motores deshabilitados** salvo decisión expresa posterior; JosVision publica observaciones, **nunca órdenes ni cambios de sistemas de control**. El controlador local conserva sus protecciones. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Todo es lectura y registro; revertir = desconectar. Reanudar desde `estado.json`; no se pasa a pruebas con movimiento sin un presupuesto aprobado por Josué.

<a id="mov021"></a>
### MOV02.1 · Inventario y reparto a bordo/auxiliar

**Finalidad.** Qué se hace a bordo y qué en un ordenador auxiliar. Pregunta: ¿qué cuesta más, enviar imágenes o enviar mediciones?
**Requisitos JV.** JV-06, JV-10.
**Dependencias.** LAB02.2. Decisión del operador: acceso al hardware.
**Entradas y datos.** Cámara, sensores existentes, alimentación, procesador, memoria, interfaces, cadencias.
**Alcance.** Ficha de hardware, medición de ancho de banda y latencia para ambos repartos; preservar sensores originales.
**Integración.** Ninguna con el código del coche.
**Implementación.** Inventario → medir transporte de JPEG vs mediciones → presupuesto.
**Comportamiento.** No altera el firmware.
**Pruebas.** Mediciones repetidas; negativo: no cambia la lectura de sensores originales.
**Métricas.** Bytes/s, latencia (ms), carga de CPU.
**Entregables.** `evidencia/mov02-1.json`, ficha.
**Cierre.** Reparto elegido con datos. Siguiente: MOV02.2. Repetible: repetir con carga.

<a id="mov022"></a>
### MOV02.2 · Banco de pruebas con motores deshabilitados

**Finalidad.** Sincronizar medidas y observaciones y degradar con seguridad. Pregunta: ¿qué presupuesto de reacción exigen velocidad, frenado y retardos medidos?
**Requisitos JV.** JV-05, JV-06, JV-08.
**Dependencias.** MOV02.1.
**Entradas y datos.** Sensores y observaciones; fallos inyectados: pérdida de red, imagen congelada, sensor contradictorio, demora creciente.
**Alcance.** Unidades, transformaciones entre sensores, desacuerdos y vencimientos; salida degradada; el controlador local conserva sus protecciones. Define presupuesto propio antes de cualquier prueba de movimiento.
**Integración.** Observaciones con `t_err_us` y vencimiento explícitos.
**Implementación.** Reloj común, registro, inyección de fallos.
**Comportamiento.** Dato vencido ⇒ el consumidor no lo usa; JosVision no emite órdenes.
**Pruebas.** Cada fallo inyectado; negativo: imagen congelada ≥ umbral ⇒ declarada.
**Métricas.** Tiempo de detección del fallo (ms); presupuesto derivado (ms).
**Entregables.** `evidencia/mov02-2.json`.
**Cierre.** Presupuesto documentado; sin movimiento. Siguiente: MOV03.1. Repetible: congelar la imagen.
