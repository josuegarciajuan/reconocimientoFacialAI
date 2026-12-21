# LAB02 · Cámara de laboratorio y respuesta local

**Estado:** parcial (**implementado_sin_verificar** en sus cuatro subfases: software de
laboratorio probado con datos sintéticos; verificación física pendiente). **Procedimiento compartido.** Equipo: una cámara de laboratorio local (USB o RTSP en red de laboratorio), **no** las cámaras de producción ni las de las instancias; ordenador de pruebas declarado (CPU, RAM, SO). Red: ninguna salida a Internet. Datos: solo el voluntario; nada de imágenes se guarda salvo permiso explícito. Presupuesto de latencia **preliminar**: movimiento físico → cambio visible ≤ 100 ms en p95, sin retraso creciente (se confirma o se rectifica en LAB02.4). Comandos: **propuestos**.

**Excepción del banco visual (`/rf/lab`).** Las tarjetas de pose pueden seleccionar una cámara
encendida de RF u Ojos para comprobar la interfaz y la postura observable (ADR-0014): una sola
cámara por prueba, stream MJPEG de `rf-live`, inferencia local en el navegador y sin grabar
fotogramas. Esto **no** cambia el procedimiento físico de LAB02 ni cuenta como verificación de
latencia, precisión o cobertura con la cámara de laboratorio.

## Estado de ejecución (2026-12-20, sesión manual)

**LAB02.1–LAB02.4: software implementado y probado con datos sintéticos; nada físico
medido.** `packages/josvision` sigue sin cambios (solo biblioteca estándar); todo vive en
`labs/josvision`:

* `lab02/live_camera.py` (LAB02.1): `LiveCameraSource` emite `Observation(origin="live")`
  con `t_recv_us` monótono (`mono:live`), `t_origin_us = t_recv − retraso` y `t_err_us`
  declarado; congelación por hash ⇒ `degraded/frozen_frame` sin reinferir; reconexión ⇒
  nueva `generation`; cámara muda ⇒ `Tick`. `LatestFrameCapture` (propia, hilo opcional)
  cuenta `frames_read/frames_dropped`. `estimate_capture_delay` resume 30 destellos
  (mediana/p95/sigma). `OpenCVCamera` importa `cv2` de forma perezosa y **no se ha probado
  con hardware**. `JOSVISION_FORBID_PROVIDER=1` bloquea la fuente.
* `lab02/distribution.py` (LAB02.2): `ConsumerMailbox` acotado (estado: reemplazar el más
  antiguo, descartes contados; episodios: sin pérdida silenciosa, rechazo explícito) y
  `SharedInferenceDistributor` (una inferencia por fotograma seleccionado por clave
  fuente/generación/fotograma/modelo/configuración/ámbito; instancias aisladas no
  comparten; reinicio de fuente = nueva generación sin recontar; desconexión/reconexión
  contadas). Sin cambios en la API de `Session` (ADR-0011).
* `lab02/filters.py` + `demos/pong/pong_demo.py` (LAB02.3): `DirectFilter`, `EmaFilter`,
  `OneEuroFilter` en el consumidor; `FilteredPaddleConsumer` registra entrada/salida con
  tiempos y se suspende con motivo visible al perder el dato fiable (no conserva el último
  valor); demo HTML local con pala por muñeca sin identidad ni reglas completas de juego.
  Oráculo analítico: EMA coincide con `1-(1-alpha)^k`; 1-euro(β=0) con EMA del corte
  (retrasos sintéticos: directo 0, EMA 99 999 µs, 1-euro(β=0) 33 333 µs con T=33 333 µs).
* `lab02/latency.py` (LAB02.4): análisis determinista de pares (evento físico, cambio en
  pantalla): p50/p95/máx por rango más cercano, muestras perdidas, pendiente y deriva del
  retraso. **`LATENCIA_FISICA` sigue SIN_MEDIR** (requiere segunda cámara).

Comando de repetición sintética:
`python3 -m josvision_lab lab02-synthetic` (en venv propio del laboratorio).
Evidencias: `evidencia/lab02-1.json` … `lab02-4.json` (nivel `demostracion_sintetica`).

**Conexión con `live-run` (M1/M2, 2026-12-20, `implementado_sin_verificar`):**
`josvision_lab live-run` (en `labs/josvision/src/josvision_lab/live/`) une OpenCVCamera +
proveedor RTMPose inyectable + `LiveCameraSource` + `Session(arm.episodes)` + HUD local
(`--hud html` en 127.0.0.1 o `--hud window` OpenCV) + `RunWriter`. Opciones M2:
`--flash-pairs-json` (retraso calibrado con destello), `--mailbox nombre:capacidad[:politica]`
(buzones LAB02.2), `--pong --filter direct|ema|one_euro` (LAB02.3, pala en consumidor) y
comandos `lab02-flash` (pares o traza de brillo) y `lab02-latency` (pares o trazas de ROI).
Modo `--synthetic` sin cámara ni pesos. Evidencia sintética: `evidencia/live-run-m1.json`,
`live-run-m2.json`; pruebas: `test_live_run.py`, `test_live_run_lab02.py`. Guía física:
[guia-demo-en-vivo.md](../guia-demo-en-vivo.md).

**Pendiente (no inventar):** cámara de laboratorio elegida por el operador, 5 min de
cadencia efectiva, 30 destellos reales, prueba negativa de desenchufe, 15 min con tres
consumidores, 2 min de Human Pong con voluntario, y medición física con segunda cámara
(100 eventos, p50/p95/máx reales). Nada de esto se ha ejecutado.

## Reversión y reanudación (fase)

La captura vive en un proceso aparte que se detiene con `stop()` sin efectos persistentes; revertir = detener el proceso y borrar `<DIR_PRIVADO>/…/lab02/`. Reanudar desde `estado.json`; repetir LAB02.1 si cambia cámara o decodificador.

<a id="lab021"></a>
### LAB02.1 · Entrada en directo

**Finalidad.** Una fuente en directo con tiempos honestos. Pregunta: ¿cuál es la cadencia efectiva y qué retraso oculto añaden cámara y decodificador?
**Requisitos JV.** JV-06, JV-09.
**Dependencias.** LAB01.2. Paralelo: preparar el montaje con destello y pitido. Decisión del operador: cuál es la cámara de laboratorio.
**Entradas y datos.** Cámara fija a 2,5 m, LED/pantalla de destello y zumbador con marca de tiempo propia (Arduino/teléfono con reloj conocido).
**Alcance.** `providers/live_camera.py` (propuesto): captura con último fotograma y descarte contado, inspirada en `LatestFrameCapture` (**sin importarla**). Sella `t_recv_us` (monotónico) y estima `t_origin_us = t_recv − retraso_calibrado`, con `t_err_us` medido. Exclusión: audio en tiempo real, varias cámaras.
**Integración.** Emite `Observation(origin="live")` por `Source`; el pose proviene de LAB01.
**Implementación.** Bucle de lectura en hilo propio; contadores `frames_read/dropped`; procedimiento de calibración: destello en un instante conocido → fotograma en que aparece → retraso de captura; repetir ×30.
**Comportamiento.** Cámara muda ⇒ `expired` por reloj; reconexión ⇒ nueva `generation`; señal congelada ⇒ detección por repetición de fotograma (hash) y aviso.
**Pruebas.** Automática (sin cámara): doble de prueba que simula congelación y reconexión con reloj virtual. Física: cadencia nominal vs efectiva sobre 5 min; 30 destellos para estimar el retraso y su dispersión. Negativo: desenchufar la cámara.
**Métricas.** FPS efectivos (fotogramas/s), retraso de captura (ms, mediana/p95/σ), `t_err_us` resultante.
**Entregables.** `evidencia/lab02-1.json` (sin imágenes), ficha del equipo.
**Cierre.** Error temporal acotado y documentado; si no se puede acotar, el perfil declara «no apto para decisiones temporales». Siguiente: LAB02.2. Repetible: destello visible en el informe con la edad medida.

<a id="lab022"></a>
### LAB02.2 · Distribución de muestras

**Finalidad.** Compartir captura e inferencia entre consumidores con colas acotadas. Pregunta: ¿se paga una sola inferencia por configuración compatible y un consumidor lento no acumula latencia?
**Requisitos JV.** JV-03, JV-05, JV-10.
**Dependencias.** LAB02.1.
**Entradas y datos.** Directo LAB02.1 y consumidores de LAB00.
**Alcance.** Plan de adquisición por fuente (qué fotogramas se infieren), colas por consumidor con política «reemplazar el más antiguo» para estado y «sin pérdida silenciosa» para episodios, contadores, reconexión de consumidores, compartición del resultado solo si coinciden fuente, fotograma, modelo, configuración y ámbito. Exclusiones: transporte entre procesos (LAB06.4).
**Integración.** Extensión de `Session` (colas) **sin cambiar la API pública**; si lo exige, se documenta migración.
**Implementación.** Cada consumidor recibe un buzón con límite; ante saturación descarta lo antiguo y lo cuenta; `state()` nunca rejuvenece; la etapa de postura se invoca por fotograma seleccionado, no por consumidor.
**Comportamiento.** Consumidor lento: cuenta descartes y avisa; reinicio de fuente: nueva generación sin recontar; señal congelada: caducidad.
**Pruebas.** Automáticas: consumidor que duerme 10× el periodo (descartes contados, edad acotada), reinicio de fuente, congelación, desconexión/reconexión de un consumidor. Negativo: dos instalaciones aisladas **no** comparten resultado. Física: 15 min con tres consumidores.
**Métricas.** Inferencias/fotograma seleccionado = 1; edad máx. de la cola (ms); descartes/emitidos por consumidor.
**Entregables.** `evidencia/lab02-2.json`; contadores en `summary()`.
**Cierre.** Distribución estable bajo carga. Riesgo: sobrecarga de CPU. Siguiente: LAB02.3. Repetible: pausar un consumidor y ver el contador de descartes.

<a id="lab023"></a>
### LAB02.3 · Demostración Human Pong

**Finalidad.** Una pala controlada por una mano sin identidad. Pregunta: ¿qué ruido, suavidad y retraso añade cada suavizado respecto de la señal directa?
**Requisitos JV.** JV-02, JV-06, JV-08.
**Dependencias.** LAB02.2, LAB01.3.
**Entradas y datos.** Un voluntario; `PaddleConsumer` con filtros opcionales (directo vs media exponencial vs 1-euro).
**Alcance.** Pantalla local con pala y bola mínima; indicador de suspensión. Exclusión: reglas de Human Pong completas, marcador (JosPlay).
**Integración.** Solo API pública; no modifica JosPlay.
**Implementación.** Filtros en el **consumidor** (el núcleo entrega la medición); registro de entrada y salida con tiempos.
**Comportamiento.** Sin dato fiable la pala se detiene con motivo visible (no conserva el último valor).
**Pruebas.** Automática: entrada escalonada sintética → retraso del filtro medido por cruce del 50 % (oráculo analítico). Manual: 2 minutos de uso, valoración de suavidad por Josué. Negativo: ocultar la mano.
**Métricas.** Retraso añadido (ms), σ del ruido en reposo (unidades normalizadas), tiempo en `suspended`/total.
**Entregables.** Aplicación demo en `labs/josvision/demos/pong/` (propuesto), `evidencia/lab02-3.json`.
**Cierre.** Compromiso suavidad/retraso documentado. Siguiente: LAB02.4. Repetible: alternar filtros y ver el retraso en el HUD.

<a id="lab024"></a>
### LAB02.4 · Medición física

**Finalidad.** Medir el retraso real físico→imagen. Pregunta: ¿se cumple p95 ≤ 100 ms sin retraso creciente?
**Requisitos JV.** JV-06.
**Dependencias.** LAB02.3.
**Entradas y datos.** Segunda cámara (teléfono 120/240 FPS) que ve a la vez el movimiento (mano pasando por un haz/LED) y la pantalla; ≥ 15 min.
**Alcance.** Extracción de pares (evento físico, cambio en pantalla) por revisión fotograma a fotograma o detección por brillo; análisis de percentiles. Exclusión: audio (LAB04.3).
**Integración.** Resultados alimentan el presupuesto de LAB04.3 y LAB06.4.
**Implementación.** Reloj común = fotogramas de la cámara externa; marcar t_físico y t_pantalla; histograma.
**Comportamiento.** Si falla, descomponer por etapa (captura, decodificación, inferencia, análisis, transporte, pantalla) con las marcas de LAB00.
**Pruebas.** Física: 100 eventos como mínimo repartidos en el periodo; repetir con carga extra (consumidor lento). Negativo: bloquear la CPU y ver crecer el retraso.
**Métricas.** p50, p95, máximo (ms); muestras perdidas/emitidas; CPU y memoria; pendiente del retraso en el tiempo.
**Entregables.** `evidencia/lab02-4.json`, tabla por etapa. Se rectifica el objetivo si el equipo lo exige, con constancia.
**Cierre.** `LATENCIA_FISICA` pasa de SIN_MEDIR a un valor declarado con equipo. Riesgo: el resultado no se transfiere a otro equipo. Siguiente: LAB03/LAB04.3. Repetible: ver el vídeo de la cámara externa con las marcas.
