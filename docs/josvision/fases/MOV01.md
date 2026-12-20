# MOV01 · Cámara en movimiento, distancia y cobertura

**Estado:** planificada (**propuesto**). Rama móvil a partir de LAB02; numeración independiente de los juegos. **Procedimiento compartido.** Una cámara de mano/gimbal sobre trípode con giro y traslación controlados; objetos conocidos; sin personas identificables. Una calibración de sala **no** se reutiliza sin validar. Comandos: **propuestos**.

## Reversión y reanudación (fase)

Solo añade capacidades opcionales (`ego.motion`, `coverage`); revertir = retirarlas del perfil. Reanudar desde `estado.json`.

<a id="mov011"></a>
### MOV01.1 · Movimiento de cámara

**Finalidad.** Separar movimiento aparente del fondo, movimiento relativo y desplazamiento propio. Pregunta: ¿se estima el movimiento de la cámara cuando un objeto también se mueve?
**Requisitos JV.** JV-09.
**Dependencias.** LAB02.2.
**Entradas y datos.** Grabaciones con cámara quieta, giro, traslación y un objeto móvil; escenas sin textura, poca luz y desenfoque.
**Alcance.** Flujo óptico disperso y homografía de fondo con RANSAC; salida `ego.motion` con incertidumbre. Exclusión: odometría métrica.
**Integración.** Capacidad opcional; no cambia el núcleo.
**Implementación.** Puntos de esquina → seguimiento → modelo de movimiento robusto → residuo = movimiento propio del objeto.
**Comportamiento.** Poca textura ⇒ «no estimable».
**Pruebas.** Giros de ángulo conocido (transportador) como oráculo; negativo: pared sin textura.
**Métricas.** Error angular (°) vs oráculo; tasa de «no estimable» por condición.
**Entregables.** `evidencia/mov01-1.json`.
**Cierre.** Movimiento de cámara separable con límites. Siguiente: MOV01.2. Repetible: girar y ver el campo.

<a id="mov012"></a>
### MOV01.2 · Distancia y cobertura

**Finalidad.** Representar zonas observadas y distancias solo con fuente métrica validada. Pregunta: ¿qué zonas son «desconocidas» y qué error tiene la distancia?
**Requisitos JV.** JV-09.
**Dependencias.** MOV01.1.
**Entradas y datos.** Referencias medidas a 0,5/1/2/3 m; objetos próximos, parcialmente invisibles y fuera de rango.
**Alcance.** Mapa de cobertura angular, distancia con unidad y fuente (sensor o estéreo), zona no observada = desconocida.
**Integración.** Observaciones con `unit="m"` y `nature` explícita.
**Implementación.** Cobertura por FOV y pose; distancia solo de sensor validado.
**Comportamiento.** Sin fuente métrica ⇒ sin distancia.
**Pruebas.** Medición contra cinta; negativo: objeto fuera de rango no se declara «libre».
**Métricas.** Error de distancia (cm); proporción de zonas declaradas desconocidas correctamente.
**Entregables.** `evidencia/mov01-2.json`.
**Cierre.** Cobertura y distancia con error declarado. Siguiente: MOV03.1. Repetible: ocultar un objeto.
