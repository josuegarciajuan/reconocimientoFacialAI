# ADR-0013: Pose en el navegador para el banco visual de `/rf/lab` (G1)

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Revisar:** si se aprueba la puerta 1
(pesos RTMPose) o si `packages/josvision` debe aportar pose real propia.

## Contexto
El catálogo de `/rf/lab` (LABUI) ya tiene tarjetas, gates, intentos y decisión manual, pero el
banco de las tarjetas `source="camera"` solo mostraba el vídeo crudo: no había postura real que
dibujar. La ruta del plan (RTMPose ONNX en servidor, ADR-0010) está **bloqueada por la puerta 1**
(licencia y descarga de pesos sin aprobar) y además obligaría a subir fotogramas al servidor.
Sin una fuente de postura, habilitar G1 (PER-01 presencia, PER-02 esqueleto, PER-03 lados
anatómicos) haría aprobar tarjetas sin que se viera nada de lo que describen.

## Decisión
1. La pose real de G1 se calcula **en el navegador** con MediaPipe Pose (`@mediapipe/tasks-vision`
   1.5.0, Apache-2.0) y el modelo `pose_landmarker_lite` (task float16, 1). El vídeo **no sale
   del navegador**: solo se envían al servidor los intentos y decisiones que ya existían.
2. Librería y modelo se **alojan en el propio repositorio/servidor**
   (`labs/josvision/src/josvision_lab/labui-assets/`, ~20 MB con licencia, tamaños y sha256 en
   `manifest.json`). No hay CDN ni descargas en tiempo de ejecución. El servidor `labui` solo
   sirve la lista cerrada `POSE_ASSETS` bajo `/rf/lab/assets/pose/...` y `bench.js`.
3. Las reglas observables viven en un módulo **puro** sin DOM
   (`labs/josvision/src/josvision_lab/labui/bench.js`, patrón UMD): índices de MediaPipe, lados
   anatómicos, esqueleto, `reliable(q>=0.5)`, `classifyScene` (`no_subject`,
   `multiple_persons`, `low_quality`, `body_cut`) y un esqueleto **sintético** determinista de
   7 s para probar el banco sin cámara. Las pruebas se ejecutan en node
   (`labs/josvision/tools/check_bench_js.js`), sin navegador.
4. Los umbrales replican la ficha de pose del proyecto (hoy `modelos/mediapipe-pose.md`): q
   fiable 0.5, cuerpo visible < 30 % del alto o punto visible a ≤ 2 % del borde ⇒ `body_cut`,
   calidad media < 0.5 ⇒ `low_quality`; persona detectada sin puntos fiables ⇒ `low_quality`
   (nunca coordenadas inventadas). El estado visible es `OK` o `SUSPENDIDO (<motivo>)`.
5. La imagen se muestra **en espejo**; los rótulos de PER-03 (`IZQ`/`DER`) son el lado
   anatómico de la persona (el `left_*` de MediaPipe) y se dibujan contra-volteados para ser
   legibles. PER-01 muestra el recuento de personas; PER-02 marca en gris hueco los puntos
   dudosos (q < 0.5) y muestra «puntos fiables X/17»; siempre se ven FPS y edad del dato.
6. Operación: `deploy/labui/rf-labui.service` + `deploy/labui/install.sh` instalan la UI como
   unit systemd `rf-labui` en `liveyourdre2` (solo `127.0.0.1:8790`, `Nice=19`,
   `--out-root /var/lib/josvision-labui` persistente). `deploy/ojos/deploy_ojos.sh` la instala
   o reinicia cuando cambia `labs/josvision/`, `packages/josvision/` o `deploy/labui/`; **no**
   entra en la lista de servicios del motor ni reinicia el motor.
7. `packages/josvision` no cambia; `motor/`, `admin/`, Apache y los datos de producción no se
   tocan.

## Alternativas
* RTMPose en servidor (puerta 1): bloqueada y con subida de fotogramas. Se mantiene como ruta
  documentada para la verificación de precisión del modelo, no para el banco visual.
* Cargar MediaPipe desde un CDN: dependencia externa en producción. Descartada.
* Servir el vídeo al servidor Python para inferir: contradice «el vídeo no sale del navegador»
  y comparte CPU con el motor. Descartada.

## Consecuencias
* G1 se puede habilitar y probar sin esperar a la puerta 1: PER-01/02/03 tienen esqueleto real
  (o sintético) en su tarjeta. La evidencia de G1 es **de interfaz y de postura observable**, no
  de precisión de RTMPose; `VISION_SOBRE_VIDEO_REAL` y `LATENCIA_FISICA` siguen `SIN_VALIDAR` /
  `SIN_MEDIR`.
* Se añaden ~20 MB de binarios versionados (una vez). Su sha256 está en `manifest.json` y lo
  comprueba `tests/test_labui_pose.py`.
* El estado del catálogo pasa de `/tmp/opencode/josvision-labui` (manual) a
  `/var/lib/josvision-labui` en la unit; el CLI `labui-state` debe usar el mismo `--out-root`.
* Si el navegador no tiene GPU, el modelo cae a CPU; el rendimiento depende del equipo (los
  FPS se muestran en pantalla).
