# LAB05 · Baile y evaluación de una secuencia

**Estado:** parcial (**implementado_sin_verificar** en sus cuatro subfases con datos sintéticos). **Procedimiento compartido.** Música con pulso conocido (BPM fijo, pistas de clic registradas), dos participantes, anotaciones independientes por componente (forma, amplitud, ritmo). El motor mide componentes; **la agregación en puntos y los empates pertenecen a JosPlay**. Comandos: `josvision_lab lab05-synthetic`.

## Estado de ejecución (2026-12-20, sesión manual)

Implementado en `labs/josvision/src/josvision_lab/lab05/` + `labs/josvision/choreo/` (sin
tocar `packages/josvision`): `choreo.py` + `choreo/schema.json` + dos ejemplos (LAB05.1:
validador propio stdlib; rechaza lado ambiguo, articulación inexistente, ventanas solapadas
y BPM inválido), `shape.py` (LAB05.2: ángulos de codo/hombro y dirección normalizada por
tronco, invariancia a escala, amplitud aparte, sin evaluar si falta articulación),
`rhythm.py` (LAB05.3: desfase contra pulsos esperados o pulso más cercano, alineación para
forma conservando el desfase original y abstención si `t_err_us` > tolerancia), `validate.py`
(LAB05.4: acuerdo por componente 1:1, ambiguos sin puntuar, proporción sin evaluar y
detección de sistema que siempre se abstiene). Pruebas sintéticas: `tests/test_lab05.py`;
evidencia: `evidencia/lab05-1.json` … `lab05-4.json`; perfil `profiles/lab05.json`.
**Pendiente físico:** dos participantes, pulso audible real, toma ciega anotada y
revisión con JosPlay.

## Reversión y reanudación (fase)

La coreografía es un archivo de datos; revertir = volver a la versión anterior del archivo. El algoritmo de percepción no cambia al cambiar de coreografía. Reanudar desde `estado.json`.

<a id="lab051"></a>
### LAB05.1 · Referencia de coreografía

**Finalidad.** Definir una coreografía como datos. Pregunta: ¿se cambia una coreografía editando solo un archivo?
**Requisitos JV.** JV-08.
**Dependencias.** LAB01.3.
**Entradas y datos.** 4 movimientos distinguibles (p. ej. brazo derecho arriba, izquierdo arriba, ambos lados, palmas al pecho), BPM, ventanas por compás.
**Alcance.** Esquema `choreo.json` (lado anatómico, articulaciones relevantes, amplitud esperada, ventana temporal en pulsos). Exclusión: comparación (LAB05.2).
**Integración.** `labs/josvision/choreo/schema.json` y validador (propuesto).
**Implementación.** Validar con el esquema; ejemplos válidos e inválidos.
**Comportamiento.** Lado ambiguo o ventana solapada ⇒ rechazo del archivo.
**Pruebas.** Cambiar una coreografía sin tocar código; negativo: articulación inexistente.
**Métricas.** Archivos válidos / presentados; líneas de código modificadas al cambiar coreografía (= 0).
**Entregables.** Esquema y 2 coreografías de ejemplo.
**Cierre.** Referencia reutilizable. Siguiente: LAB05.2. Repetible: cambiar el BPM y recomponer.

<a id="lab052"></a>
### LAB05.2 · Forma y amplitud

**Finalidad.** Comparar forma sin confundirla con amplitud. Pregunta: ¿la semejanza de forma sobrevive a distinta altura, distancia, lado opuesto y espejo?
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** LAB05.1, LAB03.1.
**Entradas y datos.** Ejecuciones a distinta altura/distancia, parciales, lado opuesto, vista en espejo, articulación oculta.
**Alcance.** Ángulos y distancias relativas tras normalizar escala y orientación (solo cuando es justificable); amplitud como componente aparte.
**Integración.** Capacidad opcional `choreo.compare` (propuesta).
**Implementación.** Ángulos de codos/hombros, vectores normalizados por longitud de torso; DTW solo en LAB05.3.
**Comportamiento.** Articulación oculta ⇒ componente «sin evaluar», no cero.
**Pruebas.** Sintéticas con transformaciones conocidas (oráculo analítico); manual con 2 participantes. Negativo: lado opuesto debe puntuar bajo forma.
**Métricas.** Correlación forma esperada/obtenida; invariancia a escala (error relativo < definido tras calibrar).
**Entregables.** `evidencia/lab05-2.json`.
**Cierre.** Forma y amplitud separadas. Siguiente: LAB05.3. Repetible: comparar una ejecución con espejo.

<a id="lab053"></a>
### LAB05.3 · Ritmo

**Finalidad.** Medir sincronía. Pregunta: ¿una ejecución correcta 300 ms tarde conserva mérito de forma y refleja el retraso en sincronía?
**Requisitos JV.** JV-06, JV-09.
**Dependencias.** LAB05.2, LAB04.3.
**Entradas y datos.** Pulso audible y ejecuciones con desfases inyectados (0, ±150, +300 ms).
**Alcance.** Desfase respecto del pulso, duración del gesto; alineación solo para comparar forma conservando el error temporal original.
**Integración.** Reutiliza `t_err_us` de LAB04.3.
**Implementación.** Detección de pico de gesto, diferencia con pulso; alineación por desplazamiento mínimo.
**Comportamiento.** `t_err_us` mayor que la tolerancia ⇒ ritmo «sin evaluar».
**Pruebas.** +300 ms: forma alta, sincronía baja (oráculo: desfase inyectado). Negativo: audio con desfase desconocido.
**Métricas.** Error de desfase (ms) vs inyectado; separabilidad forma/sincronía.
**Entregables.** `evidencia/lab05-3.json`.
**Cierre.** Componentes independientes. Siguiente: LAB05.4. Repetible: gesto retrasado en el informe.

<a id="lab054"></a>
### LAB05.4 · Validación de la secuencia

**Finalidad.** Validar contra anotadores. Pregunta: ¿cuánto discrepan motor y anotadores por componente?
**Requisitos JV.** JV-05, JV-08.
**Dependencias.** LAB05.3.
**Entradas y datos.** Dos participantes, cambios de tempo, gestos correctos, incorrectos y ambiguos; anotaciones independientes por componente.
**Alcance.** Informe de discrepancias por componente y jugador, proporción sin evaluar. Exclusión: puntos y empates.
**Integración.** Solo lectura de evidencia.
**Implementación.** Comparación por gesto 1:1; reserva de una toma ciega.
**Comportamiento.** Ambiguos ⇒ abstención contada.
**Pruebas.** Toma ciega; negativo: gestos ambiguos no se puntúan.
**Métricas.** Acuerdo por componente (aciertos/gestos), diferencias entre jugadores, sin evaluar (%).
**Entregables.** `evidencia/lab05-4.json`.
**Cierre.** Discrepancias visibles. Siguiente: LAB06 (integración con JosPlay). Repetible: lista de discrepancias.
