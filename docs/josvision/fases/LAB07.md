# LAB07 · Objetos, acciones y memoria reciente

**Estado:** planificada (**propuesto**). **Procedimiento compartido.** Entorno controlado (mesa, silla, chaqueta, vaso, una persona), sin datos de clientes; tickets y ventas **ficticios**. Se registra lo observable; nunca se atribuye intención. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Nuevos tipos de observación son opcionales por perfil (`objetos`); revertir = retirar el perfil. Reanudar desde `estado.json`.

<a id="lab071"></a>
### LAB07.1 · Objetos observables

**Finalidad.** Observaciones de objeto con zonas y relaciones. Pregunta: ¿se detectan presencia, desaparición e intercambio de objetos similares ante oclusión?
**Requisitos JV.** JV-09.
**Dependencias.** LAB02.2.
**Entradas y datos.** Mesa, silla, chaqueta, vaso, persona; tomas con y sin oclusión.
**Alcance.** `object.detection` (detección general) y `object.region.manual` (región confirmada a mano, como `object_registry`) **como tipos distintos**; zonas y relaciones espaciales.
**Integración.** Mapeo conceptual con `motor/core/object_registry.py` sin importarlo.
**Implementación.** Detector de objetos opcional tras `Source`; registro de zonas por cámara con vigencia.
**Comportamiento.** Objeto ocluido ⇒ «no visible», no «ausente».
**Pruebas.** Guion con intercambio de dos vasos iguales; negativo: región manual no se confunde con detección.
**Métricas.** Presencia correcta / casos; intercambios mal atribuidos.
**Entregables.** `evidencia/lab07-1.json`.
**Cierre.** Objetos utilizables. Siguiente: LAB07.2. Repetible: ocultar un vaso.

<a id="lab072"></a>
### LAB07.2 · Relaciones temporales

**Finalidad.** Medir aproximación, contacto posible y transporte. Pregunta: ¿se distingue «la mano se proyecta sobre el bolsillo» de introducir algo?
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** LAB07.1, LAB03.1.
**Entradas y datos.** Pasar por delante de la prenda, transportarla, devolverla, dejarla en una silla, ponérsela.
**Alcance.** Aproximación de mano, proximidad, movimiento conjunto, separación, apoyo. Un solapamiento 2D no basta para asegurar contacto.
**Integración.** Capacidad `relations` (propuesta).
**Implementación.** Reglas sobre ventanas con evidencia mínima y salida parcial «contacto posible».
**Comportamiento.** Sin profundidad ⇒ «contacto posible», nunca «contacto».
**Pruebas.** 5 guiones × 10; negativo: pasar por delante.
**Métricas.** Aciertos/guion; falsos «contacto»; sin evaluar.
**Entregables.** `evidencia/lab07-2.json`.
**Cierre.** Relaciones con límites declarados. Siguiente: LAB07.3. Repetible: pasar la mano por delante.

<a id="lab073"></a>
### LAB07.3 · Acciones compuestas

**Finalidad.** Estados y transiciones revisables. Pregunta: ¿qué evidencia mínima justifica «sentarse», «levantarse», «manipular una prenda» y cuándo es parcial?
**Requisitos JV.** JV-05, JV-07.
**Dependencias.** LAB07.2.
**Entradas y datos.** Guiones con contraejemplos: persona agachada, prenda oculta; un posible bostezo solo tras revisar resolución y confusión con hablar.
**Alcance.** Máquinas de estado con evidencia mínima y salida parcial; registrar solo lo observable.
**Integración.** `actions/` (propuesto) sobre `relations`.
**Implementación.** Estados nombrados, condiciones y tiempos mínimos versionados.
**Comportamiento.** Evidencia insuficiente ⇒ «observable: …; acción no concluyente».
**Pruebas.** Contraejemplos; negativo: agacharse ≠ sentarse.
**Métricas.** Aciertos, parciales, falsos.
**Entregables.** `evidencia/lab07-3.json`.
**Cierre.** Acciones con trazas. Siguiente: LAB07.4. Repetible: revisar una traza.

<a id="lab074"></a>
### LAB07.4 · Conteo y contraste con tickets

**Finalidad.** Diferencia revisable entre entregas y tickets. Pregunta: ¿se distinguen coger, dejar, recoger y entregar uno o dos vasos?
**Requisitos JV.** JV-07, JV-08.
**Dependencias.** LAB07.3.
**Entradas y datos.** Barra simulada, tickets ficticios (relojes desfasados, varios vasos por ticket, pedidos divididos, devoluciones, datos incompletos).
**Alcance.** Consumidor separado que cruza entregas candidatas con tickets; salida: diferencia con explicaciones posibles. Nunca atribuye intención ni conducta ilícita.
**Integración.** Consumidor externo.
**Implementación.** Ventanas de coincidencia con tolerancia de reloj declarada.
**Comportamiento.** Ambigüedad ⇒ «diferencia revisable».
**Pruebas.** Escenarios con desfase de relojes y pedidos divididos.
**Métricas.** Entregas correctamente emparejadas; diferencias explicadas.
**Entregables.** `evidencia/lab07-4.json`.
**Cierre.** Solo diferencias revisables. Siguiente: LAB07.5. Repetible: tickets ficticios.

<a id="lab075"></a>
### LAB07.5 · FutbolLab: balón y diana física

**Finalidad.** Seguir un balón y contrastar con sensores. Pregunta: ¿se distingue rebote de nuevo impacto con error de tiempo conocido?
**Requisitos JV.** JV-06, JV-09.
**Dependencias.** LAB07.1.
**Entradas y datos.** Diana de laboratorio con sensores; tiros etiquetados.
**Alcance.** Trayectoria, instante de impacto, zona; determinar cuándo el sensor físico es mejor referencia.
**Integración.** Perfil `futbollab`.
**Implementación.** Seguimiento por filtro simple y detección de impacto por cambio de velocidad.
**Comportamiento.** Impacto no atribuible ⇒ declarado.
**Pruebas.** 50 tiros; negativo: rebote.
**Métricas.** Omisiones, doble conteo, error de tiempo (ms), zona equivocada.
**Entregables.** `evidencia/lab07-5.json`.
**Cierre.** Referencia determinada. Siguiente: LAB08. Repetible: un tiro.
