# JosVision · Auditoría del código vigente (LAB00.0)

Revisión auditada: `7d4563f39c021e0ceff45101e2eeb839f41a9d3f` (rama `main` al abrir el trabajo; el encargo citaba
`f6f17ea…` como contexto histórico y no se retrocedió). Método: lectura estática de símbolos y de los
puntos de uso, sin importar módulos con efectos secundarios, sin abrir lectores reales y sin tocar datos.
Las rutas son relativas a la raíz del repositorio; `símbolo@7d4563f` significa «tal como está en esa revisión».

## 1. Estado de partida y reconciliación

| Pregunta | Resultado |
|---|---|
| ¿Existía una iniciativa JosVision equivalente? | No. `grep -ri josvision` en `docs/`, `README.md`, `motor/` no devolvió nada. No hay fase en curso, ADR ni evidencia reutilizable. |
| Modo de ejecución | Sesión manual con `workflow_start`: worktree aislado `work/20261220T193416Z-josvision-motor-de-percepcion-y-plan-de`, mismo HEAD que `main`. |
| Cambios previos del usuario | `git status` del checkout principal mostraba sin seguir `ev1.json`, `face_enc_v2`, `motor/audit_queue/`, `motor/dedup/`, `motor/portraits/`. No se tocaron ni se leyeron. |
| Configuración de publicación | `.opencode-git-workflow.json`: `push: true`, `deploy: bash deploy/ojos/deploy_all.sh`, sin gates. **`workflow_finish` no se ejecuta** (ver [operacion.md](operacion.md#9-integración-y-publicación)). |
| Regresión previa ejecutable sin datos | `pytest` de 6 módulos puros del motor: **68 passed** (ver `evidencia/lab00-resumen.json`, paso `regress`). Sin fallos previos. |

## 2. Inventario por pieza

Veredictos: **reutilizar** · **adaptar después** · **mantener en reconocimientoFacial** · **crear**.

| Pieza (ruta · símbolo) | Qué hace | Qué asume | Dónde se usa | Reutilización y acoplamientos | Veredicto |
|---|---|---|---|---|---|
| `motor/core/stream_capture.py` · `LatestFrameCapture` (`_step`, `_publish`, `read_latest`) | Un hilo lee el RTSP con `cv2.VideoCapture`, conserva **solo el último fotograma**, reconecta con backoff. | `ts = float(self._clock())` se ejecuta en `_publish`, **después** de que `cap.read()` ha devuelto el fotograma decodificado; reloj por defecto `time.time` (hora de pared). | `motor/stream_camera_worker.py`, `motor/audit/probar_rtsp.py`; encapsulado por `stream_capture_isolated.py`. | Patrón «último fotograma + descarte contado» reutilizable como idea. El código está acoplado a `cv2`, variables de entorno RTSP (`_apply_env`) y `CaptureMetrics`. | **adaptar después** (LAB02.1) |
| `motor/stream_capture_isolated.py` · `IsolatedFrameCapture` | Mueve la captura a un proceso hijo; los fotogramas viajan por `SharedMemory` en dos ranuras y por una `Pipe` solo el mensaje `{"t":"frame","seq","slot","ts"}`. | El `ts` lo sella el hijo (mismo `LatestFrameCapture`) y se reenvía sin cambios; el padre calcula `capture_lag_s = time.time() − ts` en `read_latest`. | Intercambiable con `LatestFrameCapture` (misma interfaz `read_latest/stats/stop`, según su docstring). | **Patrón de memoria compartida validado** (ADR transporte): el coste de mover imágenes ya está resuelto aquí. Acoplado a `multiprocessing` y a `CaptureMetrics`. | **mantener en reconocimientoFacial**; el diseño se cita en ADR-0008 |
| `motor/stream_camera_worker.py` · `CameraWorker` | Una lectura por cámara, búfer circular, movimiento, eventos y candidatos. No carga modelos de reconocimiento. | `frame_ts` = `ts` de captura (comentado como «instante REAL de captura»); `last_frame_ts` en reloj de pared. | Servicio de stream. | Distingue cuatro niveles: **recibida** (cada `read_latest`), **procesada** (muestreada por estrategia), **candidata** (`FrameCandidate`) y **retenida** (`StreamRingBuffer` con `pins`). Es la separación que JosVision necesita; no se copia código. | **mantener** |
| `motor/core/stream_buffer.py` · `StreamRingBuffer`, `BufferedFrame`, `transform_*`, `compose_geometry`, `analysis_image` | Ventana acotada de JPEG (45 s / 64 MiB por defecto), con fijación de evidencia y transformaciones caja/puntos entre resolución de análisis y original. | Un `frame_idx` por fotograma; JPEG en RAM. | Worker, evidencia, reintentos retrospectivos. | `transform_points_to_original` y `compose_geometry` resuelven «deshacer recorte/escala/relleno»: **modelo a copiar en el contrato de LAB01.2** (sin importarlo). | **adaptar después** (geometría), **mantener** (búfer) |
| `motor/core/stream_sampling.py` · `SamplingStrategy` (A–E), `AdaptiveFpsController`, `AdaptiveMotionDetector` | Decide qué fotogramas pasan al detector de caras (cada N, dos etapas, seguimiento, calidad, mejor de ventana) y adapta los FPS por movimiento. | Se optimiza **la detección facial**; un fotograma no muestreado no se analiza. | Worker de stream y banco `scripts/stream_bench`. | **Riesgo para posturas quietas y gestos breves**: un gesto de <1 s entre dos muestras faciales no existe para el motor, y los controladores adaptativos (`AdaptiveFpsController`, `AdaptiveMotionDetector`) existen precisamente para *reducir* la cadencia cuando no hay movimiento facial. El motor corporal necesita su propia política de muestreo (JV-03: *una* inferencia por fotograma *seleccionado*, seleccionado por el plan de adquisición, no por la cara). | **crear** (plan de adquisición, LAB02.2); reutilizar solo contadores `detector_calls` |
| `motor/core/pipeline_contracts.py` · `FrameCandidate`, `BodyDetection`, `BoundingBox`, `AnalysisUnit`, `UnitResult`, `InstanceRef`, `CameraRef` | Contratos serializables del pipeline facial (sin imágenes). | `frame_ts: float` sin dominio de reloj; `InstanceRef`/`CameraRef` atan a la instancia; `BodyDetection` solo trae caja + confianza, **sin articulaciones**; `body_tracks: tuple[dict]` (`track_key`, `bbox`, `ts`). | Todo el pipeline de stream. | Módulo **puro** (sin `cv2`/`numpy`/`motor.*` importados, comprobado). No se importa en JosVision: la correspondencia futura es un adaptador (LAB06.2): `frame_idx`/`frame_ts`↔`obs_id`/`t_origin_us`, `track_key`↔`track_id`. | **mantener**; adaptador en LAB06.2 |
| `motor/cruces.py` · `PersonDetector`, `CrossingEngine`, `CrossingDetector`, `Line` | `PersonDetector`: MOG2 + filtro de área y de relación de aspecto; devuelve cajas de **objetos en movimiento**. `CrossingEngine`: un MOG2 y un seguimiento por cámara y evaluación de líneas. | La persona se detecta **por movimiento**: una persona quieta se absorbe en el fondo tras `history` fotogramas. No hay articulaciones. | Cruces de línea, `body_tracks`. | Sirve de **fuente de región corporal** barata, no de postura. Para LAB01 la extracción de postura corre **sin líneas ni desplazamiento global** (RTMPose sobre recorte o fotograma completo). | **mantener**; opcional como pista de recorte |
| `motor/core/stream_crossings.py` · `CameraCrossingTracker`, `CrossingWriter`, `load_lineas_from_ws` | Orquesta cruces por cámara, lee líneas vía PHP (`_php_ws`) y persiste. | Acceso a PHP/BD/sistema de ficheros. | Stream. | Totalmente acoplado al sistema facial. | **mantener** |
| `motor/core/face_body_association.py` · `Region`, `associate_faces_to_regions`, `select_person_regions` | Asocia cara↔región corporal (normalizada [0,1]); «nunca se inventan personas». | Regiones y caras ya detectadas. | Búsqueda de caras no resueltas (F7). | Módulo puro y determinista. **El reconocimiento facial es opcional para JosVision**: se reutiliza como *concepto* (asociación como evidencia con confianza propia). | **mantener**; patrón citado en contratos |
| `motor/pose.py` | **No es postura corporal**: valida la pose de la *cara* (yaw/pitch/roll) por daemon sobre `admin/files/videos_registro`. Importa `motor.core.model` y modifica `sys.path`. | Directorio de producción. | Enrolamiento multi-pose. | Nombre engañoso: no hay articulaciones corporales en el repositorio. Cualquier capacidad de cuerpo es **nueva**. | **mantener**; no tocar |
| `motor/core/plano3d_geometry.py` · `pixel_to_floor`, `calibrar_homografia`, `imagen_a_suelo`, `punto_en_poligono`, `fit_plan_affine` | Geometría pura de plano: lienzo 750×562, homografía imagen→suelo con residuos, polígonos. | **Cámara fija** y calibración por cámara; `aspecto_de_camara` y cotas; no hay seguimiento de movimiento de cámara ni invalidación automática. | Plano 3D, trayectos. | Reutilizable en LAB04.2/LAB08.1 (funciones puras sin `cv2`). Hay que añadir identificación explícita de «calibración vigente / invalidada» que aquí no existe. | **reutilizar** (LAB04.2) |
| `motor/core/object_registry.py` · `add`, `match_object`, `revoke` | Registro de **regiones estáticas confirmadas a mano** (foto, cartel) con quién/cuándo/por qué; JSON + `filelock`. | Instancia + cámara; si la cámara se mueve la región debe revocarse. | Evitar identidades de una fotografía inmóvil. | Dato diferente de «detección general de objetos móviles»: JosVision debe mantener `object.region.manual` y `object.detection` como tipos distintos (LAB07.1). | **mantener**; contrato de LAB07.1 lo distingue |
| `motor/scripts/stream_bench/` (`bench.py`, `build_bench.py`, …), `motor/eval_cruces.py`, `motor/eval_cruces_suite.py`, `motor/tests/synth_cruces.py` | Reproducción offline por estrategia, métricas de pase, suite de cruces con secuencias sintéticas (`generate_sequence`, `iter_sequence`). | Datos en `motor/sandbox_stream/` (ignorados). | Calibración y evaluación. | Idea reutilizable: **referencia automática + comparación por estrategia + sintéticos deterministas**. JosVision replica el estilo en `labs/josvision/` sin importarlo. | **adaptar** (metodología) |
| `motor/requirements.txt`, `conftest.py`, `docs/adr/` | `numpy==1.26.4`, `opencv-python-headless==4.9.0.80`, `onnxruntime-openvino==1.16.0`, `scipy`, `insightface==0.7.3`…; regla R6: instalar solo en `motor/venv`. `conftest.py` raíz **inserta la raíz del repo en `sys.path`**. ADR 0001–0004. | Python 3.10 + venv dedicado. | Todo. | Efecto relevante: cualquier pytest bajo la raíz carga `conftest.py` y altera `sys.path`; las pruebas de JosVision usan `--confcutdir` y `--rootdir` propios y **la prueba de independencia no es pytest** (ver [validacion.md](validacion.md)). | **mantener**; ADR nuevos 0005–0009 |

## 3. Conclusión crítica para BodyArena (tiempo de origen)

**Afirmación verificada.** En `LatestFrameCapture._step` el orden es `ok, frame = self._cap.read()` y *después*
`self._publish(frame)`, que ejecuta `ts = float(self._clock())` con `clock=time.time`. La marca es, por tanto, la
**hora de pared a la que el lector recibió el fotograma ya decodificado**, no el instante en que el sensor lo captó.
No hay lectura de `CAP_PROP_POS_MSEC`/PTS en ninguno de los cuatro módulos de captura (`grep` vacío). El comentario
«instante REAL de captura» describe el sellado local, no el físico. En el modo aislado el hijo sella igual y el padre
solo mide `time.time() − ts` (`capture_lag_s`), que **cuantifica el trayecto hijo→padre, no el retraso cámara→lector**.

**Consecuencia.** Latencia de sensor, codificación H.264/H.265, red RTSP, *jitter buffer* de FFmpeg y decodificación
quedan **antes** del sello y son desconocidas. Para juzgar «¿se movió antes o después de la señal audible?» hace
falta el instante de origen o una **estimación calibrada de su error** (`t_err_us`); con los datos actuales esa
incertidumbre es *no acotada*. Regla de JosVision: una fuente sin origen calibrado declara
`t_err_us` grande o `clock` distinto del reloj de audio, y los consumidores de tiempo (LAB04.3) **se abstienen**
(`clocks_incomparable`). La calibración (LAB02.1/LAB02.4: destello+pitido) es requisito previo de «1, 2, 3, pared».

## 4. Riesgos y oportunidades

| Riesgo | Efecto | Mitigación |
|---|---|---|
| Muestreo orientado a caras | Gestos breves y posturas quietas perdidos | Plan de adquisición propio por perfil (LAB02.2); contadores de descarte |
| Sello tras decodificar | Decisiones temporales falsas | `t_err_us` explícito; abstención; calibración física |
| MOG2 absorbe a quien está quieto | Un jugador inmóvil desaparece de `PersonDetector` | La postura no depende de MOG2 (LAB01.2) |
| Calibración 3D sin invalidación | Cámara movida → suelo erróneo | LAB04.2 añade estado de vigencia |
| `conftest.py` raíz | `sys.path` alterado en pytest | `--confcutdir`; independencia acreditada fuera de pytest |
| Efectos de la publicación automática | `workflow_finish` haría push y despliegue a las instancias | No se ejecuta; ver operación |

**Oportunidades:** (1) el patrón de memoria compartida de dos ranuras ya existe y está probado; (2) los contratos
facial y de cuerpo pueden mapearse sin importarse; (3) `plano3d_geometry` es pura y reutilizable;
(4) el banco de estrategias ofrece metodología de referencia automática.
