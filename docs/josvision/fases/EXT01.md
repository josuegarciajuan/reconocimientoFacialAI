# EXT01 · Estado, memoria y consulta de evidencia

**Estado:** hipótesis de investigación posterior (**propuesto**). Reutiliza de LAB07 las relaciones y de LAB00 el registro; requiere modelos de estado y almacenamiento nuevos. **Procedimiento compartido.** Retención por finalidad con caducidad, rectificación y borrado; sin guardar vídeo indefinidamente. Comandos: **propuestos**.

## Reversión y reanudación (fase)

La memoria es una proyección derivada del registro; revertir = borrarla y reconstruirla. Reanudar desde `estado.json`.

<a id="ext011"></a>
### EXT01.1 · Estado y memoria de escena

**Finalidad.** Entidades, relaciones, intervalos y cambios con historial limitado. Pregunta: ¿qué había en una mesa en dos momentos y qué cambió?
**Requisitos JV.** JV-07, JV-09.
**Dependencias.** LAB07.2.
**Entradas y datos.** Observaciones de LAB07 sobre una mesa.
**Alcance.** Modelo de entidades, caducidad, rectificación, borrado; diferencias entre dos instantes con las observaciones de origen. Una pérdida de seguimiento **no** prueba que el objeto salió de la sala.
**Integración.** Módulo `memory` opcional.
**Implementación.** Grafo temporal con intervalos semiabiertos y referencias.
**Comportamiento.** Entidad no vista ⇒ «no observada», no «ausente».
**Pruebas.** Reconstrucción con 2 instantes; negativo: oclusión.
**Métricas.** Diferencias correctas/casos; con referencia al 100 %.
**Entregables.** `evidencia/ext01-1.json`.
**Cierre.** Memoria con evidencia. Siguiente: EXT01.2. Repetible: consultar dos instantes.

<a id="ext012"></a>
### EXT01.2 · Consulta de evidencia y proyección

**Finalidad.** Preguntar por intervalo, zona, pista, objeto o relación. Pregunta: ¿una proyección independiente e idempotente reconstruye desde el registro?
**Requisitos JV.** JV-07, JV-10.
**Dependencias.** EXT01.1.
**Entradas y datos.** Registros de ejecuciones.
**Alcance.** Interfaz de consulta; si el volumen lo justifica, proyección a base de datos para sesiones, observaciones seleccionadas, eventos, relaciones y referencias. Sin fila por píxel.
**Integración.** Independiente de la BD del sistema facial.
**Implementación.** Inserción idempotente por claves estables.
**Comportamiento.** Inserción repetida no duplica; borrado coherente.
**Pruebas.** Inserción repetida, reconstrucción desde el registro, borrado.
**Métricas.** Filas/muestra; duplicados = 0.
**Entregables.** `evidencia/ext01-2.json`.
**Cierre.** Consulta reproducible. Siguiente: EXT02.1. Repetible: reconstruir.
