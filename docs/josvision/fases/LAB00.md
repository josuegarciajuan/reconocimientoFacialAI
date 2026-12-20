# LAB00 · Fundación y laboratorio sintético

**Estado:** implementada y verificada con datos sintéticos (ver [estado.json](../estado.json) y [evidencia](../evidencia/lab00-resumen.json)). Alcance: ocho subfases ejecutables en esta ejecución.
**Procedimiento compartido.** Preparación: worktree aislado, Python 3.10 del sistema solo para construir/ejecutar pytest; todo lo demás en venv desechable bajo `/tmp/opencode/`. Datos permitidos: únicamente sintéticos generados por semilla. Comandos de cada subfase = **ejecutados** salvo indicación. Resultado de un fallo: leer `results.json → steps.<paso>` y el `*.xml` JUnit del directorio de resultados.

## Reversión y reanudación (fase)

Todo es aditivo (ver [operación §8](../operacion.md#8-reversión)). Reanudar: `python3 labs/josvision/verify_lab00.py --out <nuevo>`; si pasa, LAB00 está intacta. Revertir = `git revert` de los commits de la rama o no integrarla; ningún servicio depende de ello.

<a id="lab000"></a>
### LAB00.0 · Línea base y plan vivo

**Finalidad.** Fijar la revisión efectiva, auditar las piezas citadas y dejar el plan completo *antes* de ampliar funcionalidad. Pregunta verificable: ¿existe una ruta desde la portada hasta cada subfase y están los requisitos del núcleo separados de los de cada aplicación?
**Requisitos JV.** JV-07, JV-10.
**Dependencias.** Ninguna. En paralelo: auditoría de símbolos y redacción de ADR. Decisiones del operador pendientes: ninguna.
**Entradas y datos.** `main@7d4563f`, `AGENTS.md`, `spec/git-workflow.md`, `.opencode-git-workflow.json`, `README.md`, `docs/specs/01-requisitos.md`, `.gitignore`. Sin datos de instancias.
**Alcance.** Auditoría ([auditoria.md](../auditoria.md)), 12 documentos, `estado.json`, ADR 0005–0009, matriz JV. Exclusiones: extraer o mover código de producción.
**Integración.** Enlaces discretos en `README.md` y `docs/specs/01-requisitos.md`; spec índice `docs/specs/51-josvision-motor-percepcion.md`. Rutas propuestas = `docs/josvision/`.
**Implementación.** (1) `git rev-parse`, `worktree list`, `status`. (2) `grep` de símbolos y lectura de `_publish`/`read_latest`. (3) `pytest` de 6 módulos puros (68 passed). (4) Escribir docs y `estado.json`. (5) `check_plan.py`.
**Comportamiento.** Si una pieza no coincide con la pista del encargo, prevalece lo verificado (p. ej. `motor/pose.py` es pose *facial*, no corporal).
**Pruebas.** `check_plan.py`: ids únicos, dependencias sin ciclos, 15/56 fichas, enlaces, requisito sin prueba (negativo: se probó con un id duplicado inyectado). Oráculo: el propio inventario del encargo (15 fases, 56 subfases).
**Métricas.** Fichas/subfases = 56/56; enlaces rotos = 0; errores del plan = 0.
**Entregables.** `docs/josvision/*`; resultados en `results.json → steps.plan`. Reanudar: leer [reanudar.md](../reanudar.md).
**Cierre.** Se cierra cuando `check_plan.py` devuelve `ok`. Riesgo: documentación sin revisión del operador. Siguiente: LAB00.1. Prueba repetible: abrir [README](../README.md) y llegar a cualquier ficha en dos clics.

<a id="lab001"></a>
### LAB00.1 · Paquete autónomo

**Finalidad.** Una distribución instalable sin el repositorio. Pregunta: ¿se puede instalar la rueda en un venv limpio y usarla desde otra carpeta, sin PHP, credenciales, MySQL, cámaras ni galería?
**Requisitos JV.** JV-01, JV-10.
**Dependencias.** LAB00.0. Paralelo: ninguno.
**Entradas y datos.** `packages/josvision/pyproject.toml` (setuptools, `dependencies = []`, Python ≥3.10). Sin datos.
**Alcance.** `josvision/__init__.py` con API pública, `errors`, `timebase`, `jsonio`, `types`, `session`, `store`, `sources`, `arms`. Exclusiones: `sys.path`, `os.environ`, `.env`, `import motor`, hilos, red.
**Integración.** Ninguna con el motor facial (aislamiento por construcción, sin registro en el arranque).
**Implementación.** `import josvision` no abre archivos ni crea hilos; todo parte de `SessionConfig`. El verificador compila desde una **copia** (`pip wheel --no-build-isolation --no-index`) para no ensuciar el árbol.
**Comportamiento.** Importar es inocuo; una `Session` cerrada rechaza más entradas (`SessionClosedError`).
**Pruebas.** `verify_lab00.py` pasos `build`, `install`, `import`, `static`. Negativo: la comprobación estática falla si aparece `sys.path`, `os.environ`, `subprocess`, `threading`, `socket`, `motor`. Referencia independiente: `python -I` + `pip list` del venv.
**Métricas.** Origen de importación bajo `<out>/venv/…/site-packages`; repo en `sys.path` = 0; `motor` importado = 0; hilos activos = 1; paquetes instalados = {josvision, josvision-lab, pip, setuptools}. Resultado: [evidencia](../evidencia/lab00-resumen.json).
**Entregables.** `*.whl` en `<out>/dist` (sha256 en `results.json`). Reversión: borrar el directorio de resultados.
**Cierre.** Instalación y uso fuera del checkout acreditados (una instalación editable o pytest con `sys.path` **no** lo acreditan). Riesgo: solo Python 3.10 probado. Siguiente: LAB00.2. Repetible: `python -I -c "import josvision; print(josvision.__file__)"` desde `/tmp`.

<a id="lab002"></a>
### LAB00.2 · Tipos, reloj y serialización

**Finalidad.** Contrato mínimo con validación y round-trip. Pregunta: ¿sobrevive una muestra a memoria→disco→memoria sin perder origen ni referencias, y se rechazan los datos inválidos con código?
**Requisitos JV.** JV-05, JV-07, JV-09.
**Dependencias.** LAB00.1.
**Entradas y datos.** Observaciones construidas a mano (`test_types.py`).
**Alcance.** `Observation`, `Event`, `Degradation`, `StateView`, `Tick`, `JOINTS`, `VirtualClock`, JSON estricto. Una observación genérica (`scalar.distance`, unidad `m`) sin articulaciones.
**Integración.** Contrato en [contratos.md](../contratos.md).
**Implementación.** Dataclass congelada con validación en `__post_init__` (siempre válida por construcción) y `from_dict` que comprueba `schema`; datos anidados congelados (`MappingProxyType`).
**Comportamiento.** Desconocido (`visible=false`) conserva `x,y=None`; campos aditivos de la misma mayor se ignoran; mayor desconocida → `UnsupportedVersion`.
**Pruebas.** 13 rechazos parametrizados con código esperado, JSON con `NaN`, aislamiento de dos sesiones con el mismo `track_id`, sesión nueva sin contaminación. Negativo: coordenada fuera de rango, recepción anterior al origen.
**Métricas.** Rechazos con código correcto = 13/13; round-trip idéntico (bytes canónicos).
**Entregables.** `packages/josvision/tests/test_types.py`, `test_session.py`. Reversión: no aplica.
**Cierre.** Todos los rechazos definidos son diagnosticables. Riesgo: los tipos de otras observaciones (objetos) se validan solo genéricamente. Siguiente: LAB00.3. Repetible: construir una muestra con `x=1.5` y leer el código del error.

<a id="lab003"></a>
### LAB00.3 · Fuente y escenarios sintéticos

**Finalidad.** Generar mediciones (no etiquetas) deterministas. Pregunta: ¿misma semilla ⇒ mismas muestras lógicas, con reloj virtual y sin dormir?
**Requisitos JV.** JV-04, JV-07.
**Dependencias.** LAB00.2.
**Entradas y datos.** `ScenarioSpec` + `Seg` (pose por tramos), semilla, `rate_hz`, jitter, huecos, ocultaciones, retrasos.
**Alcance.** `synthetic.py`, `scenarios.py`, `reference.py` (oráculo independiente). Exclusión: los nombres de escenario y los intervalos esperados **no** viajan en la observación.
**Integración.** Emite `Observation` por la interfaz `Source`.
**Implementación.** Rejilla `k·periodo` redondeada a µs; PRNG propio (splitmix64) estable entre versiones; anatomía con hombro izquierdo a la derecha de la imagen; coordenadas a 6 decimales.
**Comportamiento.** Cubre reposo, izquierda/derecha/bilateral, mantenimiento, descenso, oscilación, ocultación, pérdida total, escena vacía, repetición, retrasos, 16:9, cadencia irregular.
**Pruebas.** `test_determinism_same_seed…`, `test_source_input_contains_only_measurements`. Referencia: `reference.py` (declaraciones, no analizador).
**Métricas.** Igualdad de `to_dict()` entre dos generaciones = 100 %; semilla distinta ⇒ distinto.
**Entregables.** `labs/josvision/src/josvision_lab/{synthetic,scenarios,reference}.py`.
**Cierre.** Generador determinista y sin nombres de escenario. Riesgo: el cuerpo es rígido (no modela ruido de modelo). Siguiente: LAB00.4. Repetible: dos `run` iguales dan `samples.jsonl` idénticos.

<a id="lab004"></a>
### LAB00.4 · Procesamiento compartido y acontecimientos

**Finalidad.** Una etapa compartida por muestra y episodios con histéresis. Pregunta: ¿un gesto sostenido genera un único episodio, y una ocultación no produce un descenso ficticio?
**Requisitos JV.** JV-03, JV-05, JV-08.
**Dependencias.** LAB00.3.
**Entradas y datos.** Observaciones `body.pose2d`; parámetros `ArmConfig` (150/200 ms, margen 0,2×escala, hueco 250 ms).
**Alcance.** `ArmAnalyzer` (`arm.metrics`, `arm.episodes`), `summarize_gestures`. Exclusión: pistas múltiples en una sola alimentación sin `track_id`.
**Integración.** `Session.ingest` llama a `ArmAnalyzer.feed` solo si la capacidad está pedida.
**Implementación.** Máquina por brazo `idle→rising→raised→lowering`; clasificación `raised/lowered/neutral`; confirmación en la primera muestra con duración ≥ umbral; `start_observed=False` si el brazo ya estaba alto; cierre `signal_lost` por hueco, `subject_lost`, `stream_end`.
**Comportamiento.** Sin escala fiable (hombro oculto): `scale_unavailable`, sin episodios nuevos, sin invalidar las muñecas; elevación y desplazamiento independientes.
**Pruebas.** T01–T06, T08, T13 + variantes; `test_arms.py`. Negativo: T03 (bajo el hombro con movimiento) = 0 episodios; T04 (100 ms) = 0.
**Métricas.** T01: 1 episodio, 1 000/1 150/31 000/31 200 ms; T05: cierre `signal_lost` en 5 250 ms con `last_observed=4 950`.
**Entregables.** `arms.py`, `test_lab00_cases.py`, `test_arms.py`.
**Cierre.** Casos T01–T06, T08 verdes. Riesgo: umbrales no calibrados con modelos reales (LAB01.4). Siguiente: LAB00.5. Repetible: abrir el informe de T05 y ver el episodio naranja.

<a id="lab005"></a>
### LAB00.5 · Dos consumidores diferentes y visibles

**Finalidad.** Mostrar que la misma muestra alimenta dos políticas distintas y verlo en un informe local. Pregunta: ¿se paga una sola vez la fuente y la etapa al añadir el segundo consumidor?
**Requisitos JV.** JV-02, JV-03, JV-08.
**Dependencias.** LAB00.4.
**Entradas y datos.** T01; consumidores `PaddleConsumer` (altura de muñeca → [0,1], se suspende si falta dato) y `StillnessConsumer` (velocidad relativa de muñecas y codos, umbral 0,15 escala/s, 500 ms).
**Alcance.** `consumers.py`, `report.py` (HTML autocontenido con banner «DATOS SINTÉTICOS», inspector y controles). Exclusión: diseño de juego.
**Integración.** Se registran con `Session.add_consumer`; `StillnessConsumer` pide `arm.metrics`.
**Implementación.** Cada consumidor guarda su serie y cambios de estado; el informe incrusta un JSON (`#jv-data`) y dibuja en canvas.
**Comportamiento.** Quietud con la mano arriba: `still` mientras el episodio sigue abierto. Sin escala: `unevaluated`; la quietud de brazos no acredita inmovilidad corporal.
**Pruebas.** `test_counts_with_1_2_3…`, `test_consumers_are_independently_removable`, `test_report_contains_exact_samples_and_results`, humo JS en `node` (DOM simulado). Negativo: informe sin recursos remotos.
**Métricas.** Generador 641/641/641; etapa 0/641/641 con 1/2/3 consumidores; muestras del informe = 641 = `samples.jsonl`.
**Entregables.** `report.html` por ejecución. Apertura en navegador real: **no realizada**.
**Cierre.** Recuentos verificados; inspección visual humana pendiente. Siguiente: LAB00.6. Repetible: abrir `demo-T01/report.html` y pulsar ▶.

<a id="lab006"></a>
### LAB00.6 · Reproducción y prueba de extensión

**Finalidad.** Reproducir sin proveedor y añadir un tercer consumidor sin tocar el paquete. Pregunta: ¿se obtienen las mismas salidas y cambia la huella del paquete?
**Requisitos JV.** JV-02, JV-04, JV-07.
**Dependencias.** LAB00.5.
**Entradas y datos.** Ejecución T01/T11 guardada; diana x∈[0,60;0,80], y∈[0,30;0,50]; 500 ms de permanencia, rearme al salir; muestras cada 50 ms.
**Alcance.** `RunReplaySource`, `replay_run`, `compare_runs`, `target_zone_consumer.py`. Exclusión: ejecutar el proveedor original (variable `JOSVISION_FORBID_PROVIDER`).
**Integración.** La diana usa solo la API pública; se ejecuta con la rueda ya construida desde otro directorio con `python -I`.
**Implementación.** Reproducir lee manifiesto+muestras (verificando huellas) con la cronología original (`t_recv_us` y `Tick`). El comparador excluye únicamente campos volátiles documentados.
**Comportamiento.** Se registra la huella (sha256 del árbol del paquete y de las ruedas) antes y después. No hizo falta ampliar la API: ninguna capacidad necesaria faltaba; por eso **no hubo segunda línea base**.
**Pruebas.** T10 (proceso nuevo, proveedor prohibido, igualdad), T11 (1 100 y 2 200 ms; ocultación → 1 500 y 2 200 ms), comparador con discrepancia deliberada, pala/quietud idénticas con y sin diana.
**Métricas.** Discrepancias en reproducción = 0; invocaciones al proveedor = 0; archivos del paquete cambiados = 0; huella antes = después.
**Entregables.** `examples/target_zone_consumer.py`, `test_target_and_counts.py`. Commits: paquete+lab (A) y diana (B); `git diff A B -- packages/` vacío.
**Cierre.** Extensión aceptada sin cambios en el núcleo. Riesgo: política de rearme es del consumidor (documentada en el ejemplo). Siguiente: LAB00.7. Repetible: `python -I target_zone_consumer.py --run-dir <T11>`.

<a id="lab007"></a>
### LAB00.7 · Verificación, manual y cierre local

**Finalidad.** Una orden reproducible y un cierre honesto. Pregunta: ¿pasan, desde un directorio de resultados nuevo, empaquetado, instalación aislada, tests, informe, plan y regresión?
**Requisitos JV.** JV-01, JV-02, JV-03, JV-05, JV-07, JV-10.
**Dependencias.** LAB00.6.
**Entradas y datos.** Sintéticos. Estado inicial: ninguna carpeta de resultados previa.
**Alcance.** `verify_lab00.py`, `check_plan.py`, `check_report_js.js`, guía [operacion.md](../operacion.md), resumen versionado.
**Integración.** Comprueba además que el diff queda dentro de `packages/ labs/ docs/josvision docs/adr docs/specs/51-* README.md docs/specs/01-requisitos.md` y que 68 tests previos del motor siguen pasando.
**Implementación.** Pasos `build, install, import, static, demo, replay, counts, ext, report, tests, plan, regress`; código de salida ≠ 0 ante cualquier fallo.
**Comportamiento.** Separa pruebas de contrato, integración local, reproducción, empaquetado y presentación; tiempos y rutas en `volatile`.
**Pruebas.** Ejecutada la batería completa (ver evidencia). Negativo: directorio de resultados no vacío → error 2; copia alterada → comparador la detecta.
**Métricas.** Pasos OK = 12/12; tests paquete + laboratorio verdes; `regress` 68 passed.
**Entregables.** `evidencia/lab00-resumen.json` (revisión probada, pasos, huellas).
**Cierre.** LAB00 = VERIFICADA_CON_DATOS_SINTETICOS; LAB01.1 recomendada y **no iniciada**. Pendiente: revisión visual humana, integración en `main` (externa). Repetible: [operacion.md](../operacion.md#1-verificación-completa-un-solo-comando).
