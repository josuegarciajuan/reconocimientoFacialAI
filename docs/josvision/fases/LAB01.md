# LAB01 · Vídeo local y postura real

**Estado:** planificada (todo **propuesto**, nada ejecutado). Cierra el primer ciclo de investigación junto con LAB00.
**Procedimiento compartido.** Entorno: venv propio de JosVision con `onnxruntime` CPU (NO el `motor/venv` ni el Python del sistema; regla R6); los pesos se descargan **solo en esta fase** y con licencia comprobada. Datos: grabaciones propias de un voluntario con consentimiento escrito, almacenadas en `<DIR_PRIVADO>/josvision/lab01/` **fuera de Git y de rutas web**; cada toma lleva `toma.json` (cámara, resolución, FPS declarado, fecha, sala, voluntario anónimo). Etiquetas de referencia en `<toma>.intervalos.json` (inicio/fin de cada elevación en ms del vídeo, lado). Comandos: **propuestos**.

## Estado de ejecución (2026-12-20, sesión manual)

**Parcial, bloqueada por puertas de parada 1–3.** Implementado y probado **con datos
sintéticos** (sin tocar `packages/josvision`, que sigue solo biblioteca estándar):

* `providers/geometry.py` (geometría recorte/escala/relleno invertible < 1 px),
  `providers/pose_onnx.py` (mapeo COCO-17→`JOINTS` con lados anatómicos, contador de
  inferencias, rechazo de escena `multiple_persons`/`body_cut`/`low_quality`,
  `no_subject`, modelo ausente explícito, `JOSVISION_FORBID_PROVIDER`),
  `providers/video_pose.py` (PTS o índice/FPS con `t_err_us`, `every_n`, huecos
  declarados, copia de revisión con esqueleto/puntos no fiables/tiempo).
* `labs/josvision/profiles/lab01.json` (versión `lab01-v1`, **no congelado**).
* `labs/josvision/src/josvision_lab/lab01/evaluate.py` (emparejamiento 1:1 por lado,
  IoU ≥ 0,50, desempate por inicio más temprano, denominador 0 = «no calculable»,
  criterio piloto y proporción sin evaluar).
* Ficha del modelo: [modelos/rtmpose.md](../modelos/rtmpose.md) (licencia y sha256
  pendientes de la puerta 1); ADR-0010 (proveedor fuera del núcleo, extra
  `josvision-lab[pose]`).
* CLI: `josvision_lab video-extract`, `evaluate`, `no-provider`,
  `josvision_lab.provider_smoke`.
* Evidencias: `evidencia/lab01-1.json` … `lab01-5.json`. La mecánica sin proveedor se
  verificó en un venv limpio sin `onnxruntime` sobre una ejecución sintética.

**Pendiente (no inventar):** puerta 1 (licencia y descarga de pesos RTMPose), puerta 2
(`<DIR_PRIVADO>`, voluntario, sala, consentimiento escrito) y puerta 3 (umbral de
cobertura que fija el operador antes de ver A). Hasta entonces no hay grabaciones, ni
toma A/B, ni métricas de modelo sobre vídeo real. No se ha ejecutado LAB02.1.

## Reversión y reanudación (fase)

Nada de LAB01 toca `main` salvo documentación y código bajo `packages/josvision` (adaptador) y `labs/josvision`. Revertir = borrar el entorno propio y las tomas del directorio privado; los commits se revierten con `git revert`. Reanudar: leer `estado.json`, ejecutar `verify_lab00.py` y continuar en la primera subfase no verificada.

**Ficha «qué necesito para la siguiente prueba» (LAB01.1).** Encuadre: cámara fija a ~2,5–3 m, trípode, cuerpo entero (cabeza a tobillos) con ≥10 % de margen en todos los bordes, luz frontal difusa, fondo liso, manga corta o ajustada, una sola persona centrada. Tomas: **A** (desarrollo) y **B** (reservada, no se mira hasta congelar parámetros); cada una con reposo inicial de 3 s, elevaciones con separación en reposo de ≥2 s. Etiquetado: dos personas anotan inicio y fin de cada intervalo en un editor con rejilla de fotogramas, sin ver resultados; discrepancias > 100 ms se resuelven por consenso y se registra. Depósito: `<DIR_PRIVADO>/josvision/lab01/{A,B}/` (Josué elige la ruta; **decisión del operador**). Esta ejecución no requiere que el usuario grabe nada.

<a id="lab011"></a>
### LAB01.1 · Proveedor y toma de referencia

**Finalidad.** Elegir y cualificar el primer proveedor de postura y fijar la toma de referencia. Pregunta: ¿RTMPose (ONNX, CPU) produce 17 puntos COCO utilizables con la licencia y procedencia de pesos declaradas, y rechazamos escenas inadecuadas?
**Requisitos JV.** JV-04, JV-05.
**Dependencias.** LAB00.7. Paralelo: preparar el protocolo de grabación y el entorno. Decisión del operador: voluntario, sala, ubicación privada, **aprobación de licencia de pesos**.
**Entradas y datos.** Toma A (≥ 3 min, 1 080p/30 FPS, cámara fija); modelo RTMPose-m (u otro de la misma familia) en ONNX; `onnxruntime` CPU en venv propio. Sin datos de instancias.
**Alcance.** Ficha del modelo (`docs/josvision/modelos/rtmpose.md`: licencia, hash de pesos, origen, versión de runtime, tamaño de entrada, orden de canales BGR/RGB, media/desviación, recorte con relleno, mapeo de 17 puntos a `JOINTS`), prueba de humo sobre 10 fotogramas, criterio de rechazo (más de una persona, cuerpo < 30 % del alto, persona cortada, q media < 0,5). Exclusiones: comparar modelos «por si acaso» (solo si hay necesidad medida), multiusuario.
**Integración.** Futuro `packages/josvision/src/josvision/providers/pose_onnx.py` (opcional, dependencia **opcional** `josvision[pose]`) tras la interfaz `Source`; el núcleo no importa `onnxruntime`.
**Implementación.** Descargar pesos (única descarga permitida del proyecto), verificar sha256 y licencia, cargar en CPU, inferir 10 fotogramas, mapear puntos, comparar visualmente con la toma. Definir `PoseProvider.infer(frame) -> list[Joint] + quality`.
**Comportamiento.** Escena inadecuada ⇒ observación `status="degraded"` con motivo (`multiple_persons`, `body_cut`, `low_quality`), nunca coordenadas inventadas. Modelo ausente ⇒ error explícito al abrir, no fallo silencioso.
**Pruebas.** Automática: el mapeo cubre los 17 nombres y respeta izquierda/derecha anatómica con una imagen sintética de referencia dibujada a mano (oráculo independiente: puntos pintados con coordenadas conocidas). Manual: 10 fotogramas revisados por Josué. Negativo: foto con dos personas ⇒ rechazada.
**Métricas.** Cobertura de 17 puntos con q ≥ 0,5 en fotogramas con cuerpo entero (numerador: puntos con q≥0,5; denominador: 17×fotogramas) — el umbral de aceptación se fija **antes** de ver la toma A (propone Josué); tiempo de inferencia CPU por fotograma (ms, p50/p95).
**Entregables.** Ficha del modelo, `toma.json`, informe de humo en `<DIR_PRIVADO>`; resumen sin imágenes en `docs/josvision/evidencia/lab01-1.json`. Primer comando útil: `python -m josvision_lab.provider_smoke --image <fotograma>` (propuesto).
**Cierre.** Modelo cualificado o descartado con motivo. Riesgos: licencia de pesos, orden de canales. Siguiente: LAB01.2. Repetible: dibujar el esqueleto sobre un fotograma y comprobar que la muñeca *derecha anatómica* está en el lado izquierdo de la imagen (persona de frente).

<a id="lab012"></a>
### LAB01.2 · Extracción de pose

**Finalidad.** Recorrer el vídeo una sola vez y producir observaciones del contrato. Pregunta: ¿cada fotograma seleccionado cuesta exactamente una inferencia y los tiempos de origen son fiables?
**Requisitos JV.** JV-03, JV-04, JV-09.
**Dependencias.** LAB01.1.
**Entradas y datos.** Toma A completa con PTS (`ffprobe -show_frames`); si faltan PTS, índice/FPS con `t_err_us` ≥ 1 periodo y declarado.
**Alcance.** Adaptador de vídeo→`Observation(origin="recorded")`; geometría de recorte/escala/relleno invertible (modelo: `motor/core/stream_buffer.py::compose_geometry`); copia de revisión con esqueleto, puntos no fiables, orientación y tiempo. Exclusión: tiempo real; reconocimiento facial.
**Integración.** `providers/video_pose.py` (propuesto) y `josvision_lab video-extract` (propuesto). No usa `LatestFrameCapture`.
**Implementación.** Decodificar con OpenCV/ffmpeg en entorno propio; para cada fotograma elegido por la política (`every_n`): preprocesar, inferir, deshacer geometría, emitir observación con `t_origin_us = PTS`, `clock="pts:<toma>"`, `t_err_us` según PTS/índice. Contar llamadas.
**Comportamiento.** Fotograma ilegible ⇒ hueco declarado; cuerpo ausente ⇒ `no_subject`; puntos ocultos ⇒ `visible=false` sin coordenadas.
**Pruebas.** Automáticas: llamadas de inferencia = fotogramas seleccionados (contador); ida y vuelta de geometría con puntos conocidos (error < 1 px); lado izquierdo/derecho. Manuales: revisar el vídeo de revisión a distinta distancia, iluminación y ocultación; ausencia de cara reconocida no afecta. Referencia: puntos anotados a mano en 20 fotogramas.
**Métricas.** Error medio por articulación en 20 fotogramas anotados (px normalizados; numerador suma de errores, denominador puntos anotados); proporción de fotogramas sin sujeto; llamadas/fotograma = 1.
**Entregables.** `<DIR_PRIVADO>/…/A/observaciones/` (ejecución JosVision), vídeo de revisión, `evidencia/lab01-2.json` (sin imágenes). Falla ⇒ comparar el recorte por fotograma.
**Cierre.** Ejecución válida de la toma A. Riesgo: PTS ausentes. Siguiente: LAB01.3. Repetible: reproducir la ejecución sin el modelo y obtener el mismo esqueleto.

<a id="lab013"></a>
### LAB01.3 · Reconocimiento temporal

**Finalidad.** Aplicar las reglas `arm.*` a observaciones reales. Pregunta: ¿qué cobertura y errores por articulación aparecen y cómo se comporta sin cruce de línea?
**Requisitos JV.** JV-05, JV-07.
**Dependencias.** LAB01.2.
**Entradas y datos.** Ejecución A; intervalos de referencia de A (se **pueden** ver para ajustar).
**Alcance.** Parámetros por **perfil** (`profiles/lab01.json`) separados del código; informe de cobertura por articulación; casos: movimiento sin cruce, postura quieta, pérdida de manos por salir del encuadre.
**Integración.** Reutiliza `ArmAnalyzer`; **sin cambios en el núcleo** (si hace falta cambiar la API, se declara fallo de contrato).
**Implementación.** Reproducir A; calcular episodios; comparar con referencia; ajustar márgenes e histéresis (no los tiempos de contrato); registrar cada cambio con su motivo.
**Comportamiento.** Salida del encuadre ⇒ `signal_lost`, no descenso; punto de baja calidad ⇒ no utilizable.
**Pruebas.** Automáticas: regresión T01–T14 intactas. Manuales: revisar cada fallo por intervalo. Negativo: 1 minuto de movimientos bajo el hombro ⇒ 0 episodios (objetivo piloto).
**Métricas.** Cobertura temporal evaluable (tiempo con escala fiable / tiempo total); IoU de intervalos; falsos positivos y omisiones (absolutos).
**Entregables.** `profiles/lab01.json`, informe por intervalo, `evidencia/lab01-3.json`.
**Cierre.** Parámetros congelados con versión. Riesgo: sobreajuste a A. Siguiente: LAB01.4. Repetible: ver en el informe un episodio con sus observaciones `prev/start/confirm/end/close`.

<a id="lab014"></a>
### LAB01.4 · Validación ciega

**Finalidad.** Medir sin sesgo con una toma que no se usó para ajustar. Pregunta: ¿se cumple el criterio piloto en la toma reservada?
**Requisitos JV.** JV-05, JV-07.
**Dependencias.** LAB01.3 (parámetros **congelados** y versionados antes de grabar B).
**Entradas y datos.** Toma B: 10 elevaciones izquierdas, 10 derechas, 10 bilaterales separadas por reposo; 30 s de postura sostenida; 1 min de movimientos bajo el hombro; oclusiones y salidas. Anotación manual de intervalos **antes** de consultar resultados (dos anotadores).
**Alcance.** Evaluador (`labs/josvision/lab01/evaluate.py`, propuesto): empareja 1:1 por lado maximizando IoU de intervalos con desempate determinista por inicio más temprano; informe por tipo. Exclusión: ajustar sobre B (si se ajusta, se reserva una toma C).
**Integración.** Usa `compare` en modo referencia; no cambia el paquete.
**Implementación.** Congelar → ejecutar → evaluar → informar. Criterio piloto: ≥ 9/10 por tipo con IoU ≥ 0,50; 0 duplicados en la postura sostenida; 0 episodios en el minuto de control; 0 penalizaciones por datos ausentes.
**Comportamiento.** Denominador cero ⇒ «no calculable». Las abstenciones se informan (proporción sin evaluar).
**Pruebas.** Automática: el evaluador con referencias sintéticas conocidas (oráculo propio) reproduce aciertos/FP/omisiones esperados incluido un empate. Manual: Josué revisa las discrepancias.
**Métricas.** Aciertos, falsos positivos, omisiones, precisión (aciertos/detecciones), sensibilidad (aciertos/referencias), error de límites (ms), proporción sin evaluar. No extrapolable a otras cámaras ni a producción.
**Entregables.** `evidencia/lab01-4.json` + informe humano. Falla ⇒ no se retoca B: se documenta y se graba C.
**Cierre.** Criterio piloto cumplido o fallo documentado. Riesgo: un voluntario. Siguiente: LAB01.5. Repetible: reproducir B con parámetros congelados y obtener la misma tabla.

<a id="lab015"></a>
### LAB01.5 · Reutilización con proveedor desactivado

**Finalidad.** Probar que lo guardado basta. Pregunta: ¿pala, quietud y diana funcionan con las observaciones de la toma y el modelo ausente?
**Requisitos JV.** JV-02, JV-03, JV-04.
**Dependencias.** LAB01.4.
**Entradas y datos.** Ejecuciones A y B guardadas.
**Alcance.** Reproducir con `JOSVISION_FORBID_PROVIDER=1` y sin `onnxruntime` instalado; medir CPU, memoria y duración; mostrar fallos por intervalo.
**Integración.** Mismos consumidores de LAB00.
**Implementación.** Reproducción en venv *sin* `[pose]`; comparar con la ejecución original (`compare`); perfilar con `/usr/bin/time -v`.
**Comportamiento.** Cero importaciones del proveedor; si algo lo intenta, falla.
**Pruebas.** Automática: `pip list` sin `onnxruntime` + reproducción + `compare` vacío. Negativo: invocar el proveedor ⇒ error.
**Métricas.** Llamadas al proveedor = 0; CPU s y memoria pico por minuto de vídeo; discrepancias = 0.
**Entregables.** `evidencia/lab01-5.json`.
**Cierre.** Cierra LAB01 y el primer ciclo. Riesgo: ninguno nuevo. Siguiente: LAB02.1. Repetible: desinstalar el extra y reproducir.
