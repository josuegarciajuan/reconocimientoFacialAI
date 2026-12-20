# LAB03 · Quietud corporal y Dance Freeze

**Estado:** parcial (**implementado_sin_verificar** en sus tres subfases con datos sintéticos). **Procedimiento compartido.** Equipo y datos de LAB02; voluntarios ≥ 2 con consentimiento; música/pitidos reproducidos con registro de instante. El motor entrega **movimiento por región corporal**; la regla de eliminación y la puntuación son del consumidor (Dance Freeze / JosPlay). Comandos: `josvision_lab lab03-synthetic`.

## Estado de ejecución (2026-12-20, sesión manual)

Implementado en `labs/josvision/src/josvision_lab/lab03/` (sin tocar `packages/josvision`):
`body_motion.py` (LAB03.1: regiones cabeza/tronco/brazos/piernas/pies, velocidad relativa a
la altura de tronco, centro de masas y `camera_motion_suspected` por puntos de referencia o
traslación coherente; sin escala de tronco se abstiene), `quietness.py` (LAB03.2: p95/p99
del reposo, propuesta de umbral y decisión con cobertura; `profiles/lab03.json` deja
`threshold_rel_s: null` para que lo fije el operador), `freeze.py` (LAB03.3:
`FreezeRoundConsumer` por pista con pista señuelo aislada y `evaluate_freeze_rounds` con
gracia, cobertura, desfases ±100/±300 ms y conteo de falsas eliminaciones/omisiones).
Pruebas sintéticas: `tests/test_lab03.py`; evidencia:
`evidencia/lab03-1.json` … `lab03-3.json`. **Pendiente físico:** tomas de calibración
(reposo 60 s, respiración, maniquí, pasos), fijar umbral, 40 rondas reales con voluntarios.

## Reversión y reanudación (fase)

Nuevos tipos/capacidades son opcionales (`body.motion`), por perfil; revertir = retirar la capacidad del perfil. Reanudar: estado en `estado.json`; los parámetros calibrados se guardan versionados y separados del código.

<a id="lab031"></a>
### LAB03.1 · Tronco, cadera, pies y movimiento relativo

**Finalidad.** Separar desplazamiento del jugador, movimiento de extremidades y movimiento aparente de cámara. Pregunta: ¿se puede normalizar por tamaño corporal sin borrar un avance real?
**Requisitos JV.** JV-09.
**Dependencias.** LAB02.2, LAB01.3.
**Entradas y datos.** Tomas de cuerpo completo con paso lateral, avance, giro, extremidad aislada y cámara quieta/empujada.
**Alcance.** Capacidad `body.motion`: por región (cabeza, tronco, brazos, piernas) velocidad relativa a la escala (altura de torso) y velocidad del centro de masa aproximado; estimación del movimiento aparente de fondo con puntos de referencia fijos (solo detección «la cámara se movió»). Exclusión: seguimiento 3D.
**Integración.** Módulo opcional `josvision/body_motion.py` (propuesto) tras la misma interfaz de capacidades.
**Implementación.** Resta de la traslación del centro, normalización por escala (altura de tronco), ventana de 200 ms; bandera `camera_motion_suspected` si todo el fondo se mueve coherentemente.
**Comportamiento.** Región oculta ⇒ desconocida, no cero; escala no fiable ⇒ sin cálculo.
**Pruebas.** Sintéticas con movimiento conocido (oráculo analítico); reales: 5 maniobras etiquetadas. Negativo: empujar la cámara sin mover a la persona.
**Métricas.** Error relativo de velocidad vs oráculo; falsos «movimiento» por cámara (por minuto).
**Entregables.** Informe por región, `evidencia/lab03-1.json`.
**Cierre.** Medidas por región utilizables. Siguiente: LAB03.2. Repetible: ver en el informe la velocidad por región al agitar solo un brazo.

<a id="lab032"></a>
### LAB03.2 · Calibración de la quietud

**Finalidad.** Fijar qué es «quieto». Pregunta: ¿dónde acaban respiración y temblor del detector y empiezan pasos y gestos deliberados?
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** LAB03.1.
**Entradas y datos.** Tomas de calibración **distintas** de las de prueba: reposo 60 s, respiración, temblor del detector (maniquí), pasos, gestos deliberados, cambios de distancia.
**Alcance.** Distribuciones por región y propuesta de umbrales y de **puntos exigibles** (cuáles deben ser visibles para evaluar); regla de abstención. El umbral final lo **fija Josué** antes de LAB03.3.
**Integración.** Parámetros en `profiles/lab03.json` (propuesto).
**Implementación.** Percentiles 95/99 del reposo; margen mínimo sobre el ruido; ver dependencia con la distancia.
**Comportamiento.** Menos puntos visibles que los exigibles ⇒ «sin evaluar» con motivo.
**Pruebas.** Con datos de calibración no usados luego; negativo: maniquí (ruido sin movimiento) no debe superar el umbral.
**Métricas.** Falsos movimientos/min en reposo; sensibilidad al paso más lento.
**Entregables.** `profiles/lab03.json`, `evidencia/lab03-2.json`.
**Cierre.** Umbral y exigibilidad congelados. Siguiente: LAB03.3. Repetible: gráfica reposo vs paso lento.

<a id="lab033"></a>
### LAB03.3 · Paradas musicales (Dance Freeze)

**Finalidad.** Evaluar rondas de parada con instantes conocidos. Pregunta: ¿cuántas falsas eliminaciones y omisiones hay, con cobertura y tiempo de detección?
**Requisitos JV.** JV-02, JV-06, JV-08.
**Dependencias.** LAB03.2, LAB02.4.
**Entradas y datos.** Rondas con parada en instantes conocidos y desfases inyectados (±100, ±300 ms); participantes quietos y señuelos de fondo (persona que pasa detrás).
**Alcance.** Consumidor `FreezeRound` (en la demo, no en el paquete) que aplica la regla a `body.motion`.
**Integración.** Solo API pública; no modifica JosPlay.
**Implementación.** Ventana de gracia, umbral de LAB03.2, abstención si falta cobertura.
**Comportamiento.** Asignación o tiempo ambiguos ⇒ ronda «sin decisión».
**Pruebas.** 40 rondas etiquetadas; negativo: señuelo no elimina al jugador; desfase mayor que el error ⇒ abstención.
**Métricas.** Falsas eliminaciones / rondas legales; omisiones / infracciones; cobertura; tiempo de detección (ms); rondas sin decisión (%).
**Entregables.** `evidencia/lab03-3.json`.
**Cierre.** Sin aprobar un sistema que solo se abstiene. Siguiente: LAB04.1 (en paralelo LAB05.1). Repetible: ronda con señuelo.
