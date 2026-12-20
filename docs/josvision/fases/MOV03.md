# MOV03 · Dron y frontera con el controlador

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** Solo simulador y registros reproducibles; **no hay vuelo, órdenes físicas ni cambios en sistemas de control** en este plan. Los umbrales del coche **no** se trasladan al dron. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Solo simulación; revertir = borrar los registros. Reanudar desde `estado.json`.

<a id="mov031"></a>
### MOV03.1 · Dron en simulador y registros

**Finalidad.** Combinar imagen, orientación y posición. Pregunta: ¿cómo cambia la observación con altura, giros, objetos móviles y pérdida de cobertura?
**Requisitos JV.** JV-09.
**Dependencias.** MOV01.2, MOV02.2.
**Entradas y datos.** Registros de simulador con tiempo de imagen, orientación y posición.
**Alcance.** Fusión de referencias con incertidumbre; ensayos de altura, giro, objeto móvil, pérdida de cobertura.
**Integración.** Observaciones con `frame="world"/"device"` y transformación fechada.
**Implementación.** Transformaciones compuestas con tiempo.
**Comportamiento.** Sin pose válida ⇒ coordenadas de imagen solo.
**Pruebas.** Trayectorias con verdad de simulador; negativo: pérdida de pose.
**Métricas.** Error de proyección (m) vs verdad.
**Entregables.** `evidencia/mov03-1.json`.
**Cierre.** Referencias declaradas. Siguiente: MOV03.2. Repetible: reproducir un registro.

<a id="mov032"></a>
### MOV03.2 · Frontera con el controlador

**Finalidad.** Qué acepta el controlador y cómo identifica caducidad. Pregunta: ¿la interfaz transmite caducidad, incertidumbre y desconexión sin contener órdenes?
**Requisitos JV.** JV-08, JV-10.
**Dependencias.** MOV03.1.
**Entradas y datos.** Controlador simulado.
**Alcance.** Contrato de entrada del controlador (observaciones con edad, `t_err_us`, estado). Exclusión: vuelo.
**Integración.** Perfil `vehiculos`.
**Implementación.** Simulación con caducidades y desconexión.
**Comportamiento.** Desconexión ⇒ observación `expired` y salida segura del lado del controlador.
**Pruebas.** Simulaciones de pérdida; negativo: el motor no publica órdenes (comprobación estática).
**Métricas.** Mensajes con edad/error (100 %); órdenes publicadas (0).
**Entregables.** `evidencia/mov03-2.json`.
**Cierre.** Frontera definida. Siguiente: EXT01. Repetible: simulación.
