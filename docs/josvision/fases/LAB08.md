# LAB08 · Varias cámaras y espacio común

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** Dos vistas fijas con zona común, relojes sincronizados con NTP local y destello común para medir deriva. Se conservan pistas locales y **nunca** se convierte una hipótesis en identidad persistente. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Calibraciones versionadas y fechadas; revertir = volver a la versión anterior. Reanudar desde `estado.json`.

<a id="lab081"></a>
### LAB08.1 · Geometría y relojes de dos vistas

**Finalidad.** Calibrar y sincronizar. Pregunta: ¿qué error de reproyección, desfase y deriva hay y se repite tras mover una cámara?
**Requisitos JV.** JV-09.
**Dependencias.** LAB02.2.
**Entradas y datos.** Puntos comunes medidos; destello.
**Alcance.** Calibración versionada, error de reproyección, desfase/deriva; validación con puntos y señales independientes; repetición tras cambiar resolución o desplazar.
**Integración.** Reutiliza geometría de LAB04.2.
**Implementación.** Homografías por vista al plano común; estimar desfase por destello.
**Comportamiento.** Calibración invalidada ⇒ sin fusión.
**Pruebas.** Validación independiente; negativo: mover una cámara.
**Métricas.** Reproyección (px), desfase (ms), deriva (ms/h).
**Entregables.** `evidencia/lab08-1.json`.
**Cierre.** Error declarado. Siguiente: LAB08.2. Repetible: mover y ver invalidación.

<a id="lab082"></a>
### LAB08.2 · Asociación entre vistas

**Finalidad.** Hipótesis de coincidencia. Pregunta: ¿qué ocurre con trayectorias cruzadas y dos jugadores próximos?
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** LAB08.1, LAB04.1.
**Entradas y datos.** Guiones con cruce, salida por borde, pérdida temporal.
**Alcance.** Hipótesis con origen, intervalo y confianza; ante duda pistas separadas.
**Integración.** `fusion/associate.py` (propuesto).
**Implementación.** Coste por posición común y tiempo; umbral de duda.
**Comportamiento.** Duda ⇒ separadas.
**Pruebas.** Cruce de jugadores; negativo: jugadores muy próximos.
**Métricas.** Uniones falsas, fragmentación.
**Entregables.** `evidencia/lab08-2.json`.
**Cierre.** Sin identidad persistente. Siguiente: LAB08.3. Repetible: cruce.

<a id="lab083"></a>
### LAB08.3 · Fusión sin doble recuento

**Finalidad.** Contar una vez un paso o entrega visto desde dos ángulos. Pregunta: ¿cuántos duplicados y uniones falsas quedan, y se recupera sin recontar al perder una cámara?
**Requisitos JV.** JV-07, JV-09.
**Dependencias.** LAB08.2.
**Entradas y datos.** Pasos y entregas con anotaciones externas.
**Alcance.** Evidencia de ambas vistas y desacuerdos; pérdida de una cámara y recuperación.
**Integración.** Eventos fusionados con `refs` a ambas.
**Implementación.** Identidad de evento por clave espacio-temporal.
**Comportamiento.** Desacuerdo ⇒ conservado.
**Pruebas.** Desconectar una cámara; negativo: recontar.
**Métricas.** Duplicados, uniones falsas, cobertura, error espacial.
**Entregables.** `evidencia/lab08-3.json`.
**Cierre.** Sin recuento doble. Siguiente: MOV/EXT. Repetible: desconectar.
