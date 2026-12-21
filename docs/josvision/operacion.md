# JosVision · Operación

## 1. Verificación completa (un solo comando)

```bash
# desde la raíz del worktree/checkout; directorio de resultados NUEVO (no debe existir con contenido)
python3 labs/josvision/verify_lab00.py --out /tmp/opencode/josvision-lab00-$(date +%s) \
        --summary docs/josvision/evidencia/lab00-resumen.json   # --summary es opcional
```

Intérprete: `/usr/bin/python3` 3.10 (solo herramientas de construcción y pytest del sistema; **no** modifica paquetes ni el Python del sistema).
Devuelve `0` si todo pasa y `1` si falla un paso obligatorio; emite un resumen humano y `results.json`.
Pasos: `build · install · import · static · demo · replay · counts · ext · report · tests · plan · regress`.
Sin red ni descargas: `pip wheel --no-build-isolation --no-index`, `pip install --no-index --no-deps`.

Valores a ver en T01: episodio derecho `start=1 000 000 µs`, confirmación `1 150 000`, fin `31 000 000`, cierre confirmado `31 200 000`.

## 2. Instalación limpia a mano

```bash
python3 -m venv /tmp/opencode/jv-venv                      # sin --system-site-packages
python3 -m pip wheel --no-build-isolation --no-deps --no-index -w /tmp/opencode/jv-dist packages/josvision labs/josvision
/tmp/opencode/jv-venv/bin/python -m pip install --no-index --no-deps --find-links /tmp/opencode/jv-dist josvision josvision-lab
cd /tmp && /tmp/opencode/jv-venv/bin/python -I -c "import josvision; print(josvision.__file__)"   # debe estar bajo el venv
```
(`pip wheel` sobre los directorios del repo crea `build/` y `*.egg-info` dentro; el verificador compila desde una copia para no ensuciar el árbol.)

## 3. Primera demostración

```bash
cd /tmp/opencode/jv-host && /tmp/opencode/jv-venv/bin/python -I -m josvision_lab run --scenario T01 --out /tmp/opencode/jv-runs --run-id demo-T01
xdg-open /tmp/opencode/jv-runs/demo-T01/report.html        # o copiar el archivo y abrirlo en un navegador
```
El informe es un único HTML sin recursos remotos: brazos esquemáticos, pala, indicador de quietud, línea temporal, tabla de eventos, reloj y controles ▶ ⏸ ◀ ▶ + deslizador; inspector de la muestra (coordenadas, `t`, reloj, estado, `obs_id`). Banner **DATOS SINTÉTICOS**.
Qué ver en T01: a **1 150 ms** aparece «Episodios abiertos: arm.raised:right» (confirmado; el primer instante compatible fue 1 000); a **15 000 ms** el episodio sigue abierto, la pala `active` con posición 0,2 y la quietud `still`; a **31 200 ms** el episodio ya está cerrado (el brazo bajó a 31 000).

Localizar un episodio: `events.jsonl` (dos líneas por episodio) → `refs` da los `obs_id`; en el informe usar el deslizador o `jvGoto(<µs>)` en la consola.

Reproducir sin proveedor y comparar:
```bash
JOSVISION_FORBID_PROVIDER=1 python -I -m josvision_lab replay --run-dir <ejec> --out <raíz> --run-id replay-1
python -I -m josvision_lab compare <ejec> <raíz>/replay-1          # exit 0 = equivalentes
```
Una discrepancia imprime la ruta del campo (`consumers/paddle.json.trajectory[10][1]: 0.7 != 0.999`) y devuelve 1.

Tercer consumidor (diana) fuera del proyecto: `python -I target_zone_consumer.py --run-dir <ejecución T11>` (activaciones esperadas: 1 100 000 y 2 200 000 µs).

## 3-bis. LAB01 (vídeo real y postura) — cuando se superen las puertas 1–3

Venv propio de JosVision **sin** el Python del sistema ni `motor/venv` (regla R6):

```bash
python3 -m venv /tmp/opencode/jv-pose-venv
/tmp/opencode/jv-pose-venv/bin/python -m pip install --no-index --no-deps \
    --find-links <ruedas> josvision 'josvision-lab[pose]'   # instala onnxruntime CPU
```

Comandos (`<DIR_PRIVADO>` = ruta privada fuera de Git y de rutas web):

```bash
# 1) humo con un fotograma (10 fotogramas en la práctica)
python -m josvision_lab.provider_smoke --image <fotograma> --model <pesos.onnx> \
    --profile labs/josvision/profiles/lab01.json --out-json <DIR_PRIVADO>/humo.json

# 2) extracción A: observaciones + informe + video de revisión (fuera de Git)
python -m josvision_lab video-extract --video <DIR_PRIVADO>/josvision/lab01/A/A.mp4 \
    --model <pesos.onnx> --profile labs/josvision/profiles/lab01.json \
    --out <DIR_PRIVADO>/josvision/lab01/A/runs --run-id A-v1 \
    --review-video <DIR_PRIVADO>/josvision/lab01/A/revision-A.mp4

# 3) evaluación ciega B contra <toma>.intervalos.json
python -m josvision_lab evaluate --run-dir <DIR_PRIVADO>/josvision/lab01/B/runs/B-v1 \
    --reference <DIR_PRIVADO>/josvision/lab01/B/B.intervalos.json \
    --profile labs/josvision/profiles/lab01.json --out <DIR_PRIVADO>/josvision/lab01/B/eval-b.json

# 4) reproducción SIN proveedor en venv sin [pose] + recursos
JOSVISION_FORBID_PROVIDER=1 python -I -m josvision_lab no-provider \
    --run-dir <DIR_PRIVADO>/josvision/lab01/A/runs/A-v1 --out /tmp/opencode/replay \
    --run-id A-replay --out-json <DIR_PRIVADO>/josvision/lab01/A/no-provider.json
```

Formato de `<toma>.intervalos.json`: `{"intervalos": [{"side": "left|right|both",
"start_ms": 1000, "end_ms": 3000}], "duration_ms": ..., "control_window_ms": [a, b],
"sustained_window_ms": [a, b], "gaps_ms": [[a, b]]}`. Los intervalos detectados salen de
`events.jsonl` (`arm.raised`, `arms.raised_both`) y se emparejan 1:1 por lado con IoU ≥ 0,50.

## 3-ter. LAB02 (cámara de laboratorio y respuesta local) — software sintético

Todo vive en `labs/josvision`; `packages/josvision` no cambia. Sin cámara ni datos reales:

```bash
# desde la raíz del worktree/checkout, con el laboratorio importable (o en el venv propio)
PYTHONPATH=packages/josvision/src:labs/josvision/src \
  python3 -m josvision_lab lab02-synthetic --out-json /tmp/opencode/lab02-synthetic.json

# demo Human Pong (pala por muñeca, filtros en el consumidor) -> HTML autocontenido
PYTHONPATH=packages/josvision/src:labs/josvision/src \
  python3 labs/josvision/demos/pong/pong_demo.py --out /tmp/opencode/pong.html --filter ema
```

Valores esperados en `lab02-synthetic`: `inference_calls=9` sobre 10 fotogramas leídos
(1 congelado), `frozen_frames=1`, `reconnections=1`, `admitted=10`; reparto
`inferences_per_selected_frame=1.0`; filtros con `T=33 333 µs`, `alpha=0.2`: directo `0`,
EMA `99 999 µs`, 1-euro(β=0) `33 333 µs` (coinciden con su oráculo analítico).
Nada de esto mide una cámara real: la verificación física de LAB02.1–LAB02.4 está pendiente.

## 3-quater. Demo en vivo (`live-run`) y LAB03–LAB05 — software sintético

Guía física completa (montaje de cámara, qué hacer, discrepancias, comprobación del motor):
[guia-demo-en-vivo.md](guia-demo-en-vivo.md).

```bash
# M1/M2 sin cámara ni pesos (puerta 1 pendiente)
nice -n 19 python3 -m josvision_lab live-run --synthetic \
    --out /tmp/opencode/live-demo --run-id syn-1 --hud html
#   opciones M2: --pong --filter ema --mailbox fast:4 --flash-pairs-json pares.json
# reproducción sin proveedor
JOSVISION_FORBID_PROVIDER=1 python3 -m josvision_lab replay \
    --run-dir /tmp/opencode/live-demo/syn-1 --out /tmp/opencode/live-demo --run-id rep-1
python3 -m josvision_lab compare /tmp/opencode/live-demo/syn-1 /tmp/opencode/live-demo/rep-1

# con cámara + pesos (solo con puerta 1 aprobada; venv propio con [pose])
nice -n 19 <venv>/bin/python -m josvision_lab live-run --camera 0 --model <pesos.onnx> \
    --profile labs/josvision/profiles/lab01.json --out <DIR_PRIVADO>/josvision/live \
    --run-id live-1 --hud html --hud-port 8765        # o --hud window

# LAB02.1 destello y LAB02.4 latencia
python3 -m josvision_lab lab02-flash --pairs-json pares.json --out-json flash.json
python3 -m josvision_lab lab02-latency --pairs-json pares.json --expected-events 100

# LAB03–LAB05 sintéticos
python3 -m josvision_lab lab03-synthetic
python3 -m josvision_lab lab04-synthetic
python3 -m josvision_lab lab05-synthetic
```

### UI local en `/rf/lab` (solo 127.0.0.1, sin tocar el panel/Apache)

```bash
# en liveyourdre2 corre como unit systemd rf-labui (deploy/labui/), solo 127.0.0.1:8790
systemctl status rf-labui            # estado en /var/lib/josvision-labui/lab-state.json
# a mano, con estado en otro directorio:
nice -n 19 python3 -m josvision_lab labui --port 8790 --out-root /var/lib/josvision-labui
# abrir: http://127.0.0.1:8790/rf/lab  (público tras el patrón: https://josue.ink/rf/lab)
# desde tu PC si corre en liveyourdre2: ssh -L 8790:127.0.0.1:8790 root@92.113.151.136
#   y abrir http://127.0.0.1:8790/rf/lab
# opcional con cámara real (puerta 1): añadir --model <pesos.onnx> --camera 0 --profile labs/josvision/profiles/lab01.json
```

Desde G1 el banco de las tarjetas de cámara ejecuta **MediaPipe Pose en el navegador** (copia
local en `labs/josvision/src/josvision_lab/labui-assets/`, servida en `/rf/lab/assets/pose/`; el vídeo no sale
del navegador) y ofrece un **esqueleto sintético** sin cámara. El desplegable **Iniciar prueba**
lista las cámaras encendidas de **RF · Laboral** y **Ojos · Personal** (consulta autenticada a
`/<instancia>/admin/api_camaras_lab.php`, URL MJPEG firmada de `rf-live`; nunca RTSP), recuerda
la selección en la pestaña y adjunta instancia/id/nombre al intento. No se usa `getUserMedia`.
Si el grupo RF no carga, inicia sesión en `/rf` y recarga. La unit `rf-labui` se reinstala
con `bash deploy/labui/install.sh` (la llama `deploy_ojos.sh` cuando cambia el laboratorio).
Ver ADR-0013, ADR-0014 y `modelos/mediapipe-pose.md`.

La página es un **catálogo de 42 capacidades observables** con un **banco de prueba visual**
(A+C). Los gates G1–G16 siguen el orden del plan, con el gate bloqueante **GL** (latencia
base, tarjeta LAT-01) entre G1 y G2; las tarjetas se activan por lotes cuando
OpenCode termina y verifica cada parte del algoritmo. `/rf/lab` ya no lanza pytest ni
`verify_lab00.py`: esas comprobaciones técnicas se ejecutan desde OpenCode.

Flujo de un lote:

```bash
# 1) OpenCode verifica (pytest, verify_lab00.py, regresión) y habilita el gate actual
python3 -m josvision_lab labui-state --out-root /var/lib/josvision-labui \
    ready --gate G1 --revision <commit> --check "pytest -q labs/josvision/tests" \
    --check "verify_lab00.py PASS"
# 2) El operador prueba cada tarjeta en /rf/lab, registra el intento y aprueba/rechaza.
# 3) Un rechazo bloquea globalmente el desarrollo; corregir y volver a preparar el gate
#    con una revisión nueva. Una aprobación invalidada pasa a "obsoleta":
python3 -m josvision_lab labui-state invalidate --card PER-02 --reason "cambió el detector"
```

Estado persistente: `<out-root>/lab-state.json`. Rutas API: `GET /rf/lab/api/status`,
`GET /rf/lab/api/cards/<id>`, `POST /rf/lab/api/gates/<id>/ready`,
`POST /rf/lab/api/cards/<id>/attempts`, `POST /rf/lab/api/cards/<id>/decision`,
`POST /rf/lab/api/cards/<id>/invalidate`. El servidor solo acepta `--host 127.0.0.1` y no
sirve ficheros del repositorio ni toca el motor o servicios.

Valores esperados de `live-run --synthetic`: `samples ≈ 466`, `effective_fps = 30.0`,
`inference_calls == samples`, `calls_per_emitted_frame = 1.0`; episodios derecha (~1 s),
izquierda (~5 s), bilateral (~9–12 s, con ocultación que provoca `signal_lost`) y escena
vacía final (`SUSPENDIDO (no_subject)`). Con `--pong` y `--mailbox` aparecen `Pala` y
`Buzones` en el HUD; `--flash-pairs-json` fija `delay_us`/`delay_err_us`.
Evidencias: `evidencia/live-run-m1.json`, `live-run-m2.json`, `lab03-*.json`,
`lab04-*.json`, `lab05-*.json`. **Nada de esto mide cámara, modelo ni latencia reales.**

## 4. Tests

```bash
# contra las ruedas instaladas (lo hace el verificador); en desarrollo, contra el código fuente:
cd packages/josvision && PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
cd labs/josvision && PYTHONPATH=../../packages/josvision/src:src python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
python3 labs/josvision/tools/check_plan.py            # plan: ids, dependencias, enlaces, fichas
```
`--confcutdir` evita cargar el `conftest.py` de la raíz, que inserta el repositorio en `sys.path`.

## 5. Límites de recursos, privacidad y retención

* Ventana por pista: ≤ 256 muestras y ≤ 2 s (configurable); memoria del escritor constante (línea a línea). Registro de rechazos: ≤ 200 entradas.
* Sin red, hilos, servidores ni bases de datos. La captura de LAB02 será un proceso aparte y acotado (colas con límite por consumidor).
* Datos: **solo sintéticos** en LAB00. Nunca imágenes, rostros ni identificadores personales en el contrato; futuras grabaciones de voluntarios: carpeta privada fuera de Git y fuera de rutas web (LAB01.1), con permiso por escrito y borrado a petición.
* Retención: ejecuciones de laboratorio son desechables; Git guarda únicamente `evidencia/lab00-resumen.json` (resumen) y fixtures pequeños. `*.jsonl`, `runs/`, `*.mp4` están en `.gitignore`.

## 6. Limpieza segura

Borrar **solo** el directorio de resultados que creaste (`/tmp/opencode/josvision-lab00-*`, `/tmp/opencode/jv-*`) con `rm -r` sobre esa ruta exacta; nunca patrones amplios, nunca el repositorio, `data/`, `motor/` ni `admin/`. No hay estado global que reiniciar.

## 7. Diagnóstico

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| `IncompleteRunError not_complete` | ejecución interrumpida o sin cerrar | repetir; abrir con `RunReader(dir, require_complete=False)` solo para inspeccionar |
| `checksum_mismatch` | archivo alterado/truncado | restaurar la ejecución; no editar a mano |
| `compare` con diferencias | código o configuración distinta, o archivo manipulado | leer la primera ruta de campo; comprobar `manifest.config` |
| verificador `install` falla | pip sin ruedas, venv con herencia | revisar `results.json → steps.install.stderr` |
| `plan` falla | `estado.json` y fichas desacompasados | la salida lista cada error |
| informe no abre | navegador bloquea `file://` con JSON grande | usar otro navegador; el HTML no necesita red |

## 8. Reversión

Todo es aditivo y vive en `packages/josvision/`, `labs/josvision/`, `docs/josvision/`, `docs/adr/0005–0010`, `docs/specs/51-*` y dos líneas de enlace en `README.md` y `docs/specs/01-requisitos.md`. En LAB01 el núcleo `packages/josvision` **no** se modificó; el proveedor de pose vive en `labs/josvision` (ADR-0010).
Volver al estado anterior = no integrar la rama (o revertir sus commits con `git revert`); nada del sistema facial depende de ello.

## 9. Integración y publicación

* **LAB01** integrado en `main` (merge e82a104).
* **LAB02** (f599dcb, 1de6159, f77dd6c) integrado en `main` en 9f2bd62 con push y
  `deploy_all.sh`; el arreglo puntual de `deploy/deploy_prod.sh`, `deploy/ojos/deploy_all.sh`
  y `deploy/ojos/deploy_ojos.sh` (flags `--dry-run`/`--no-restart` y reinicios solo por diff)
  se incluyó autorizado y no reinició ningún servicio.
* **M1-M5** (`live-run`, LAB03–LAB05) están en la rama
  `work/20261220T211516Z-josvision-live-demo`; **no** se ha ejecutado `workflow_finish` final
  ni despliegue. La configuración vigente haría `push` y `deploy_all.sh` (ahora sin reiniciar
  servicios para diffs que solo tocan `labs/`, `docs/` o scripts de deploy).
* Efectos reales de integrar: añadir ficheros en `labs/josvision`, `docs/josvision` y
  `docs/adr`; el despliegue copiaría código sin referencias desde el motor.

**Prueba frente a despliegue:** una prueba JosVision usa directorios temporales y no toca servicios; un despliegue (futuro) instalaría la rueda en el entorno de cada instancia (laboral y `ojos` por separado) tras LAB06.5 y con aprobación expresa.


## Verificación y operación del JosVision Realtime Engine (RT)

```bash
python3 labs/josvision/verify_realtime.py --quick --out /tmp/opencode/jv-rt-quick
python3 labs/josvision/verify_realtime.py --full  --out /tmp/opencode/jv-rt-full --emit-evidence
python3 labs/josvision/verify_realtime.py --validate-evidence
# servicio autónomo opcional (solo loopback)
python3 -m josvision_runtime.server --source-kind synthetic --fps 30 --port 8795 --profile DIAGNOSTIC
# activar el runtime de laboratorio (controlado)
#   JOSVISION_LABUI_REALTIME=1 + (opcional) JOSVISION_MEDIAPIPE_MODEL=<ruta .task>
#   en un drop-in de rf-labui; ver realtime/despliegue.md
```

El runtime de laboratorio está **desactivado por defecto**; sin él LAT-01 no puede
aprobarse (correcto). El proveedor real (MediaPipe Pose Landmarker, modelo autorizado)
requiere un venv propio (`josvision-runtime[pose-mediapipe]`), nunca `motor/venv`.
Detalles: [realtime/despliegue.md](realtime/despliegue.md), [realtime/pendientes.md](realtime/pendientes.md).
