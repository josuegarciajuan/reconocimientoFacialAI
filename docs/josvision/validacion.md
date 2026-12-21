# JosVision · Validación

## 1. Niveles de evidencia (no se mezclan)

| Nivel | Qué prueba | Qué **no** prueba |
|---|---|---|
| **Demostración sintética** | El *software* hace lo que dice con datos generados (contratos, reglas, aislamiento, reproducción) | Precisión de un modelo, rendimiento de una cámara, latencia física |
| **Vídeo anotado** (LAB01+) | Calidad de un proveedor sobre una toma etiquetada a mano, con cámara y escena declaradas | Otra cámara, otra sala, producción |
| **Laboratorio físico** (LAB02+) | Latencia y estabilidad medidas con referencia externa en el equipo declarado | Otros equipos |
| **Validación de operación** | Comportamiento en uso real durante un periodo | — |

LAB00 solo aporta el primer nivel. Los otros tres figuran como `sin_validar` / `sin_medir` en `estado.json`.

## 2. Banco de pruebas de LAB00

| Banco | Dónde | Qué ejercita |
|---|---|---|
| Contrato y tipos | `packages/josvision/tests/test_types.py` | Ida y vuelta, inmutabilidad, aspecto, 13 rechazos, JSON estricto, compat. aditiva |
| Sesión | `…/test_session.py` | Duplicados/orden/gaps, aislamiento, caducidad sin fotograma, no rejuvenecer, capacidades, consumidor defectuoso, cierre ante fallo |
| Analizador | `…/test_arms.py` | Independencia elevación/movimiento, invariancia de escala, hombro oculto, huecos cortos/largos |
| Persistencia | `…/test_store.py` | Escritor incremental, no sobrescritura, interrupción, alteración, JSON inválido/NaN, versiones, ventana acotada |
| Casos T01–T14 y variantes | `labs/josvision/tests/test_lab00_cases.py` | Valores literales + oráculo independiente (`reference.py`) |
| Diana, recuentos, reproducción | `…/test_target_and_counts.py` | T10, T11, 1/2/3 consumidores, comparador con discrepancia deliberada |
| Tiempo de «pared» e informe | `…/test_wall_and_report.py` | 8 casos de tiempo + límites + abstenciones; contenido del informe |
| Verificador integral | `labs/josvision/verify_lab00.py` | Empaquetado, instalación aislada, independencia, ext., informe, plan, regresión |

### Oráculos
1. **Literales escritos de antemano** (T01: 1 000 / 1 150 / 31 000 / 31 200 ms; T11: 1 100 y 2 200 ms; tabla de «pared»).
2. **`reference.py`**: calcula intervalos esperados solo desde las declaraciones del escenario (`Seg`) y el rejilla de muestreo; no importa el analizador. Se usa en T13 y las variantes (otra escala, 16:9, cadencia irregular) para descartar constantes ajustadas.
3. Para degradaciones (T05, T06) los esperados son literales.

### Tolerancias
* Instantes de la serie regular: **exactos** (µs). Series con otra cadencia: límites dentro de **un periodo de muestreo (+ la fluctuación declarada)** del valor teórico; la confirmación en `[150 ms, 150 ms + periodo]` desde el inicio.
* Coordenadas: redondeo a 6 decimales en el generador; el comparador no usa tolerancia en campos deterministas.

## 3. Comparación de ejecuciones

`josvision_lab.compare.compare_runs(a, b)` compara `samples.jsonl`, `events.jsonl`, `consumers/*.json`, `diagnostics.json` (sin `stage_time_ns`), `manifest.source` y `manifest.config`.
Excluidos y por qué: `run_id`, `mode`, `replay_of`, `diagnostic` (identifican la ejecución, no su resultado); `metrics.json` (tiempos de pared y consumo, diagnóstico); `diagnostics.stage_time_ns` (tiempo de CPU).
Nunca se excluyen: tiempos de evento, calidad, procedencia, pista, motivo de cierre, resultado.
El comparador **se prueba a sí mismo**: una copia con un valor alterado debe producir diferencias (`test_comparator_detects_deliberate_discrepancy` y paso `replay` del verificador).

## 4. Matriz JV-01 … JV-10

Nivel actual: **S** = demostración sintética verificada; **P** = parcial; **—** = sin hacer. Las pruebas «propuesta» no se han ejecutado.

| JV | Capacidad | Fases / subfases | Componente | Pruebas ejecutadas (LAB00) | Pruebas propuestas | Métrica | Evidencia actual |
|---|---|---|---|---|---|---|---|
| JV-01 | Portabilidad | LAB00.1, LAB00.7, LAB06.5, VAL01.1 | `packages/josvision/pyproject.toml` | verificador: `build`, `install`, `import` | VAL01.1 en otra sesión limpia | origen de importación bajo el venv; repo fuera de `sys.path`; `motor` no importado | **S** |
| JV-02 | Reutilización | LAB00.5/.6, LAB02.3, LAB06, VAL01.1/.3 | `session.py`, `examples/target_zone_consumer.py`, `demos/pong/pong_demo.py`, `lab05/choreo.py` | `test_target_and_counts`, paso `ext`; **demo Human Pong con filtros en el consumidor (sintético, `test_lab02_filters_pong`)**; **coreografía como datos y validación por componente (`test_lab05`)** | LAB02.3 manual con voluntario; VAL01.1 | archivos del paquete cambiados = 0; salidas pala/quietud idénticas | **S** |
| JV-03 | Procesamiento compartido | LAB00.4/.5, LAB01.2, LAB02.2, LAB06.5 | `session.py`, `arms.py`, `providers/video_pose.py`, `lab02/distribution.py` | recuentos 1/2/3; reproducción con 0 llamadas; **una inferencia por fotograma seleccionado (vídeo sintético y reparto con buzones acotados, `test_lab02_distribution`)**; **live-run con 1 inferencia/fotograma y buzones (`test_live_run_lab02`)** | LAB02.2 con inferencia real | llamadas generador/etapa por muestra; inferencias/fotograma = 1 | **S** (sin inferencia real) |
| JV-04 | Sustitución | LAB00.3/.6, LAB01, LAB06.3, VAL01.2 | `sources.py`, `synthetic.py`, `providers/pose_onnx.py`, `live/run.py` | fuente sintética → grabación (T10); **mapeo 17 puntos, rechazo de escena y adaptador vídeo con backend falso**; **live-run con backend/pose inyectables y `--synthetic` (`test_live_run`)** | proveedor 1 → proveedor 2 sobre vídeo real | discrepancias = 0; error por articulación | **P** (sin vídeo real; puertas 1–3) |
| JV-05 | Continuidad y prudencia | LAB00.2/.4, LAB01.3/.4, LAB02.1, LAB03, LAB04 | `arms.py`, `session.py`, `lab01/evaluate.py`, `lab02/live_camera.py`, `lab03/*` | T04–T06, T12, hombro oculto; **evaluador ciego con oráculo sintético (empate, no calculable)**; **congelación/silencio/reconexión sin datos inventados (`test_lab02_live_camera`)**; **quietud y cobertura con abstención (`test_lab03`)** | LAB01.4 ciego con toma B, LAB04.4 rondas | episodios inventados = 0; sin evaluar visible | **S** (sintético) |
| JV-06 | Respuesta interactiva | LAB02, LAB04.3, LAB06.4 | `wall_timing.py`, `lab02/latency.py`, `lab02/filters.py`, `lab04/sync.py` | tabla de tiempo; **análisis de latencia con oráculo sintético (`test_lab02_latency`)**; **retraso de filtros EMA/1-euro (`test_lab02_filters_pong`)**; **sincronía audible y rondas con límites del contrato (`test_lab04`)** | LAB02.4 medición física | p50/p95/máx (ms) — SIN MEDIR en físico | **— (SIN_MEDIR físicamente; S en análisis sintético)** |
| JV-07 | Evidencia y repetibilidad | LAB00.2/.6/.7, LAB01.3/.4/.5, EXT01 | `store.py`, `compare.py`, `lab01/evaluate.py`, `live/run.py` | T10, T14, huellas; **evaluador determinista y reproducción sin proveedor en venv limpio**; **live-run reproducible sin proveedor (`test_live_run`)** | reproducción de un episodio real A/B | discrepancias = 0; refs 100 % | **S** (vídeo real pendiente) |
| JV-08 | Independencia del dominio | LAB00.4/.5, LAB06, MOV03.2 | todo el paquete | paso `static`; consumidores con política propia; proveedor fuera del paquete (ADR-0010); **coreografía en datos sin tocar código (`test_lab05`)** | adaptadores reales | símbolos de dominio en el paquete = 0 | **S** |
| JV-09 | Entorno y contexto | LAB00.2, LAB01.2, LAB02.1, LAB04.2, LAB08, MOV01 | `types.py`, `providers/geometry.py`, `lab02/live_camera.py`, `lab03/body_motion.py`, `lab04/floor.py` | aspecto, unidades, invariancia; **geometría recorte/escala/relleno invertible (< 1 px)**; **reloj monótono y retraso calibrado en directo sintético**; **movimiento relativo por región y homografía de suelo/cámara movida (`test_lab03`, `test_lab04`)** | suelo y multicámara | error espacial; error de reproyección | **P** (solo imagen normalizada; tiempos sintéticos) |
| JV-10 | Aislamiento y mantenimiento | LAB00.1/.4, LAB02.2, LAB06 | `session.py`, `lab02/distribution.py` | consumidor defectuoso; capacidades; `regress`; **instalaciones aisladas no comparten resultado (`test_lab02_distribution`)**; **buzones por consumidor sin afectar al resto (`test_live_run_lab02`)** | LAB06.5 | consumidores sanos afectados = 0; archivos operativos tocados = 0 | **S** |

La versión estructurada (con rutas y estado de cada prueba) está en `estado.json → requisitos`.

## 5. Límites contractuales, objetivos piloto y pendientes de calibración

| Tipo | Valor | Quién lo fija / cuándo |
|---|---|---|
| **Contractual (LAB00)** | TTL 300 ms; reacción 150 ms; error ±30 ms; confirmación 150/200 ms; hueco máx. 250 ms; márgenes 0,2×escala | Encargo; fijado en el código y en los tests |
| **Piloto (LAB01.4)** | ≥ 9/10 episodios por tipo; IoU ≥ 0,50; 0 duplicados en postura sostenida; 0 episodios en 1 min bajo el hombro; 0 penalizaciones por datos ausentes | Encargo; se congela antes de la toma reservada |
| **Preliminar (LAB02.4)** | latencia física→imagen p95 ≤ 100 ms sin retardo creciente | Encargo; se confirma o se rectifica tras medir el cuello de botella |
| **Pendiente de calibración** | umbral de quietud corporal (LAB03.2), presupuesto de frenado (MOV02.2), tolerancia de sincronía de audio (LAB04.3), frecuencia efectiva mínima por perfil | **Josué** decide el criterio; datos de calibración **distintos** de los de prueba; antes del ensayo de la fase; si falla: se documenta, no se baja el listón sin dejar constancia |

Reglas: separar calibración, desarrollo y prueba reservada; congelar versiones y parámetros antes de una toma de validación; una mejora declara qué corrigió y qué regresiones se buscaron; un denominador cero se informa como *no calculable*; precisión = aciertos/detecciones; sensibilidad = aciertos/referencias; emparejamiento uno a uno con IoU de intervalos; las abstenciones permanecen visibles y **un sistema que siempre se abstiene no aprueba**.

## 6. Procedimientos humanos y fallos conocidos

| Procedimiento | Estado |
|---|---|
| Abrir `report.html` en un navegador y comparar con T01 (1 150 / 15 000 / 31 200 ms) | **no realizado** (no hay navegador en el servidor; hay comprobación automática del contenido y humo de JS en `node` con DOM simulado) |
| Revisión del operador de esta documentación | **no realizada** |
| Grabación de voluntario (LAB01) | **no iniciada** (bloqueada por puertas 1–3: licencia de pesos, `<DIR_PRIVADO>`/consentimiento y umbral de cobertura) |
| Pruebas offline LAB01 (geometría, proveedor con backend falso, vídeo sintético, evaluador, reproducción sin proveedor) | **PASS** (`labs/josvision/tests/test_lab01_*.py`, 88 tests de laboratorio) |
| Pruebas sintéticas LAB02 (cámara doble, buzones acotados, filtros/pala, análisis de latencia) | **PASS** (`labs/josvision/tests/test_lab02_*.py`, 24 tests; `python3 -m josvision_lab lab02-synthetic`) |
| Verificación física LAB02 (cámara real, 15 min con 3 consumidores, Human Pong manual, segunda cámara) | **no iniciada** (requiere equipo del laboratorio y voluntario; `LATENCIA_FISICA` SIN_MEDIR) |
| Pruebas sintéticas M1/M2 (`test_live_run`, `test_live_run_lab02`) | **PASS** (live-run con HUD local, registro reproducible, destello, buzones, pala filtrada y latencia) |
| Pruebas sintéticas LAB03–LAB05 (`test_lab03`, `test_lab04`, `test_lab05`) | **PASS** (movimiento/quietud/freeze, carriles/suelo/sincronía/rondas, coreografía/forma/ritmo/validación) |
| Prueba física de `live-run` (cámara, pesos, navegador/ventana) | **no iniciada** (puerta 1 PENDIENTE; guía en [guia-demo-en-vivo.md](guia-demo-en-vivo.md)) |

**Límites conocidos añadidos en LAB01 (parcial):** el proveedor ONNX no se ha ejecutado
con pesos reales (licencia/sha256 pendientes); el decodificador SimCC/keypoints está
preparado pero no contrastado con la salida real; el criterio `body_cut` se apoya en
puntos visibles (no hay detector de personas salvo que el backend aporte cajas); la
copia de revisión requiere OpenCV y se escribe solo fuera de Git.

**Límites conocidos añadidos en LAB02 (software sintético):** `OpenCVCamera` no se ha
probado con hardware; el presupuesto p95 ≤ 100 ms no se ha medido; la captura por hilo
(`LatestFrameCapture`) solo se ha ejercitado con dobles y reloj virtual; el reparto con
buzones acotados es síncrono y determinista (sin hilos por consumidor); los filtros se han
medido con señales sintéticas, no con la mano de una persona; el análisis de latencia
supone un reloj común (fotogramas de la cámara externa).

**Límites conocidos añadidos en M1-M5 (software sintético):** el HUD HTML se sirve solo en
`127.0.0.1` y no se ha probado aún con cámara real ni navegador remoto; la ventana OpenCV
(`--hud window`) y el proveedor ONNX real no se han ejecutado con hardware/pesos (puerta 1
PENDIENTE); la calibración de destello y la latencia usan pares/trazas provistos por el
operador (sin adquisición automática de segunda cámara); LAB03.1 sin puntos de fondo usa un
heurístico de traslación coherente; LAB04.1 usa permutaciones para ≤6 pistas; la homografía
es de laboratorio (supone 4+ puntos coplanares); LAB05.3 mide contra pulsos esperados o el
pulso más cercano (con BPM fijo declarado).

**Fallos / límites conocidos de LAB00:** el generador sintético usa un cuerpo rígido sin ruido (salvo escenarios con jitter); el analizador no maneja varias pistas simultáneas en un mismo informe; la ventana de memoria se acota por muestras y tiempo pero el escritor de consumidores del laboratorio sí acumula series (aceptable en sintético, no en directo); el reloj de la sesión solo avanza por muestras y `advance_clock`.


## Matriz de pruebas RT (tiempo real)

La validación del motor en tiempo real (RT-00 a RT-12) se rige por la matriz
[realtime/matriz-pruebas.md](realtime/matriz-pruebas.md) y el
[informe de auditoría](realtime/INFORME-AUDITORIA.md). Niveles de evidencia usados:

`UNIT_TEST` · `SYNTHETIC_CLOCK` · `SYNTHETIC_VIDEO` · `REAL_CODEC` · `REAL_MODEL` ·
`BROWSER_E2E` · `LOCAL_NETWORK_SIMULATION` · `DEPLOYED_SERVICE` · `PHYSICAL_CAMERA` ·
`PHYSICAL_LATENCY`.

Un PASS en un nivel sintético **no** equivale a PASS físico: la latencia física y la
webcam real siguen `SIN MEDIR`/`BLOCKED`. La matriz JV-01…JV-10 sigue siendo la de este
documento; la matriz RT es adicional y trazable a las pruebas de
`verify_realtime.py`, `packages/josvision-runtime/tests` y `labs/josvision/tests`.
