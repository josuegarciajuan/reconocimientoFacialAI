# LAB04 · Dos jugadores, suelo y 1, 2, 3, pared

**Estado:** parcial (**implementado_sin_verificar** en sus cuatro subfases con datos sintéticos). **Procedimiento compartido.** Sala con suelo marcado con cinta (cuadrícula de 50 cm y 6 marcas medidas con distanciómetro), dos voluntarios, señal audible con registro. Pistas **sin datos faciales**. Cualquier calibración se invalida si la cámara se mueve (comprobación activa). Comandos: `josvision_lab lab04-synthetic`.

## Estado de ejecución (2026-12-20, sesión manual)

Implementado en `labs/josvision/src/josvision_lab/lab04/` (sin tocar `packages/josvision`):
`tracking.py` (LAB04.1: asignación óptima por proximidad de caderas, duda explícita que
crea pistas separadas sin fusionar, recuperación tras oclusión y cambios de carril),
`floor.py` (LAB04.2: homografía pura sin numpy, validación con puntos independientes,
invalidación por `check_references` y solo tobillos como apoyo), `sync.py` (LAB04.3: retraso
audio→vídeo con mediana/sigma/p95 y compensación separada de reacción/caducidad reutilizando
`wall_timing.evaluate_wall_move`), `rounds.py` (LAB04.4: `ParedRoundConsumer` y evaluador de
rondas por jugador con abstención por ambigüedad/cobertura). Pruebas sintéticas:
`tests/test_lab04.py`; evidencia: `evidencia/lab04-1.json` … `lab04-4.json`; perfil
`profiles/lab04.json`. **Pendiente físico:** 20 pasadas reales, 6 puntos de suelo, umbral de
cámara movida, pitido+destello reales y 30 rondas de dos jugadores.

## Reversión y reanudación (fase)

La calibración es un artefacto versionado y fechado; revertir = volver a la versión anterior o marcar «sin calibración». Reanudar desde la última calibración vigente indicada en `estado.json`.

<a id="lab041"></a>
### LAB04.1 · Dos carriles y pistas de partida

**Finalidad.** Mantener dos pistas en dos carriles. Pregunta: ¿cuántos cambios espurios de pista y fragmentación hay en entrada, salida, cruce y reaparición?
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** LAB02.2.
**Entradas y datos.** Guiones: entrada, salida, cruce de carriles, ocultación por el otro, reaparición.
**Alcance.** Asignación de pistas por proximidad de caderas y continuidad, con «duda» explícita; no identidad. Exclusión: reconocimiento facial.
**Integración.** `tracking/pairs.py` (propuesto).
**Implementación.** Asociación húngara sobre distancia normalizada con umbral; pista nueva (generación) ante duda.
**Comportamiento.** Duda ⇒ pistas separadas con aviso; nunca se funden.
**Pruebas.** Sintéticas con guion; 20 pasadas reales; negativo: cruce con oclusión total.
**Métricas.** Cambios de identidad de pista por pasada; fragmentos por jugador; tiempo hasta recuperar.
**Entregables.** `evidencia/lab04-1.json`.
**Cierre.** Tasa de cambio espurio documentada. Siguiente: LAB04.2. Repetible: pasada de cruce en el informe.

<a id="lab042"></a>
### LAB04.2 · Calibración del suelo

**Finalidad.** Convertir imagen en suelo con error conocido. Pregunta: ¿qué error espacial hay en puntos no usados para calibrar?
**Requisitos JV.** JV-09.
**Dependencias.** LAB04.1.
**Entradas y datos.** 6 puntos de calibración, 4 de validación; homografía con `plano3d_geometry.calibrar_homografia` como referencia de implementación.
**Alcance.** Estado de vigencia (`calibration.status: valid/invalidated`), detección de cámara movida (referencias fijas), uso de **apoyo de pies válido**; no proyectar manos elevadas.
**Integración.** `geometry/floor.py` (propuesto) reutilizando funciones **puras** copiadas con tests (no import cruzado).
**Implementación.** Ajuste, validación, residuos; invalidación si el desplazamiento de referencias supera un umbral.
**Comportamiento.** Cámara movida ⇒ «sin calibración»; consumidores se abstienen en tareas de suelo.
**Pruebas.** Validación con puntos independientes; mover la cámara 5 cm y comprobar invalidación; negativo: mano elevada no cambia posición en suelo.
**Métricas.** Error espacial (cm) media/p95 sobre puntos de validación; detección de movimiento de cámara (sensibilidad en mm).
**Entregables.** `evidencia/lab04-2.json`, calibración fechada.
**Cierre.** Error declarado. Siguiente: LAB04.3. Repetible: pisar marca y leer posición.

<a id="lab043"></a>
### LAB04.3 · Sincronía con la señal audible

**Finalidad.** Alinear el audio con el reloj del vídeo. Pregunta: ¿qué error de sincronía queda y cumple los casos de tiempo de LAB00?
**Requisitos JV.** JV-06, JV-09.
**Dependencias.** LAB02.4, LAB04.1.
**Entradas y datos.** Destello+pitido por pared con marca común; escenas etiquetadas con movimiento sostenido.
**Alcance.** Compensación de retardo de audio separada de la tolerancia humana (150 ms) y de la caducidad (300 ms). Reutiliza `wall_timing.evaluate_wall_move`.
**Integración.** Consumidor en el juego; el núcleo aporta `t_err_us`.
**Implementación.** Medir retardo audio→reloj de vídeo ×50; fijar `t_err_us` del perfil; aplicar los 5 casos de LAB00 + límites.
**Comportamiento.** Relojes incomparables ⇒ abstención recuperable.
**Pruebas.** Escenas con movimiento antes/después y en el límite; negativo: audio desfasado a propósito 200 ms.
**Métricas.** Error de sincronía (ms, σ); rondas sin evaluar (%).
**Entregables.** `evidencia/lab04-3.json`.
**Cierre.** `t_err_us` medido o perfil no apto. Siguiente: LAB04.4. Repetible: grabar y ver el instante cero en el informe.

<a id="lab044"></a>
### LAB04.4 · Rondas conocidas con dos jugadores

**Finalidad.** Evaluar rondas completas. Pregunta: ¿cuántas falsas sanciones, faltas omitidas, pausas y pérdidas hay por jugador?
**Requisitos JV.** JV-02, JV-05, JV-08.
**Dependencias.** LAB04.2, LAB04.3.
**Entradas y datos.** 30 rondas guionizadas con infracciones conocidas.
**Alcance.** Consumidor de «1, 2, 3, pared» (en el juego). Informe por jugador, error de cruce de meta.
**Integración.** API pública.
**Implementación.** Reglas de avance, parada y meta con abstención por ambigüedad; indicación de recuperación.
**Comportamiento.** Asignación/tiempo ambiguos ⇒ suspender la puntuación afectada y avisar.
**Pruebas.** Rondas legales e ilegales; negativo: un sistema que siempre se abstiene no aprueba.
**Métricas.** Falsas sanciones/rondas legales; omisiones/infracciones; rondas sin decisión; error de meta (cm).
**Entregables.** `evidencia/lab04-4.json`.
**Cierre.** Informe por jugador. Siguiente: LAB05/LAB06.5. Repetible: reproducir una ronda con falta.
