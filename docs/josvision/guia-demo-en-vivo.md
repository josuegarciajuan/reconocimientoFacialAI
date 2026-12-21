# Guía de prueba física · demo en vivo (`live-run`) y laboratorios LAB03–LAB05

**Estado:** todo `implementado_sin_verificar`. Nada físico (cámara, pesos, latencia, suelo,
sincronía, voluntarios) está medido todavía. **No** se declara precisión de modelo ni latencia
con datos sintéticos: un resultado sintético prueba el software, no el rendimiento.

**Puerta 1 (pesos RTMPose): PENDIENTE** → la demo queda completa con backend inyectable y
modo `--synthetic` (sin pesos). Cuando apruebes URL/ruta/sha256 de los pesos se pasa a modo
real sin tocar código.

---

## 0. Preparación (una vez)

* **Entorno propio** (nunca `motor/venv` ni el Python del sistema):

  ```bash
  # base (sin pose): suficiente para --synthetic y todo LAB02–LAB05 sintético
  python3 -m venv /tmp/opencode/jv-live-venv
  /tmp/opencode/jv-live-venv/bin/python -m pip install --no-index --no-deps \
      --find-links <ruedas> josvision josvision-lab

  # con cámara/proveedor real (cuando la puerta 1 esté aprobada): instalar el extra [pose]
  #   onnxruntime CPU + numpy + opencv-python-headless SOLO en este venv
  /tmp/opencode/jv-live-venv/bin/python -m pip install --no-index --find-links <ruedas> \
      'josvision-lab[pose]'
  ```

  Sin ruedas, desde el checkout (desarrollo):

  ```bash
  export PYTHONPATH=/root/reconocimientoFacial/packages/josvision/src:/root/reconocimientoFacial/labs/josvision/src
  ```

* **CPU contenida**: lanzar SIEMPRE con `nice -n 19` y con `--intra-op-threads 2` (máximo 2
  hilos ONNX intra-op; el proveedor lo acota además en código).

* **Cámara**: USB (`--camera 0`) o RTSP de laboratorio (`--camera 'rtsp://...'`). NO usar las
  cámaras de producción ni las de las instancias. Montaje recomendado: trípode a ~2,5–3 m,
  cuerpo entero (cabeza a tobillos) con ≥10 % de margen, luz frontal difusa, fondo liso, una
  sola persona centrada.

* **Pantalla**: cualquiera de las dos, configurable por flag:
  * `--hud html` → servidor local `http://127.0.0.1:8765/` (solo loopback). Si `live-run`
    corre en `liveyourdre2` y miras desde tu PC: `ssh -L 8765:127.0.0.1:8765 root@92.113.151.136`
    y abre la URL en tu navegador.
  * `--hud window` → ventana OpenCV en la máquina donde corre (requiere `cv2` y display/X11;
    no existe en el servidor sin escritorio).
  * `--hud none` → solo consola/JSON y registro.

## 0-bis. Laboratorio visual en `/rf/lab` (catálogo A + banco de prueba C)

Interfaz local propia (NO toca el panel `admin/`, Apache ni el motor):

```bash
nice -n 19 python3 -m josvision_lab labui --port 8790 \
    [--camera 0 --profile labs/josvision/profiles/lab01.json --model <pesos.onnx>]
# URL: http://127.0.0.1:8790/rf/lab
# si corre en liveyourdre2 y miras desde tu PC:
#   ssh -L 8790:127.0.0.1:8790 root@92.113.151.136   ->  http://127.0.0.1:8790/rf/lab
```

`/rf/lab` es el **catálogo de capacidades observables** y el **banco de prueba visual** de
JosVision. Muestra 43 tarjetas agrupadas en gates G1–G16 más el gate bloqueante **GL**
(Latencia base), en el orden en que avanza el algoritmo. Cada tarjeta enseña qué debe
verse, qué hacer, casos negativos y el estado:
`planificada`, `bloqueada`, `lista_para_probar`, `en_revision`, `superada`, `fallida` u
`obsoleta`.

**Banco de pose en el navegador (G1 y GL).** Las tarjetas `source="camera"` ejecutan MediaPipe Pose
en el navegador con la copia local `labs/josvision/src/josvision_lab/labui-assets/` (sin CDN).
En lugar de la webcam del ordenador, el desplegable lista las **cámaras encendidas del
proyecto**, agrupadas en **RF · Laboral** y **Ojos · Personal** (nombre e id). Elige una,
pulsa **Iniciar prueba**: el banco pide a `rf-live` el **último fotograma** (`/live/latest`,
con `after=<secuencia>`) y descarta los intermedios, en lugar de acumular un MJPEG continuo.
Solo hay una petición y una inferencia activas; si MediaPipe va más lento que la cámara, se
salta fotogramas antiguos. **Detener** corta la lectura y libera el stream. También sigue
disponible **Esqueleto sintético** (bucle de 7 s sin cámara: de
pie, brazo derecho, brazo izquierdo, sin persona, dos personas, cuerpo cortado, baja
confianza), salvo en **LAT-01**, que exige cámara real. La selección se recuerda en la pestaña
(`sessionStorage`) y cada intento guarda la instancia, id y nombre de la cámara usada. Los
fotogramas **no** se suben ni se guardan.
En pantalla: `ESTADO: OK` o `SUSPENDIDO (<motivo>)` (`no_subject`, `multiple_persons`,
`low_quality`, `body_cut`), FPS y edad conocida; PER-01 «Personas detectadas», PER-02 «Puntos
fiables X/17» (los dudosos, q < 0,5, se dibujan gris hueco) y PER-03 rótulos `IZQ`/`DER`
anatómicos sobre la imagen de la cámara (sin espejo).

**Gate GL · Latencia base (obligatorio antes de G2).** La tarjeta única `LAT-01` mide la
edad conocida servidor→pantalla (cabeceras `X-Frame-Age-Ms`, `X-Wait-Ms`), la inferencia y los
fotogramas saltados; muestra p50, p95 y máximo, y avisa `LATENCIA ACUMULÁNDOSE` o
`LATENCIA ALTA`. Objetivo operativo: **p95 ≤ 100 ms en el tramo medido sin crecimiento**. El
tramo cámara→servidor no lo incluye esta medición y se valida con cámara externa en LAB02.4.
G2 (PER-04/PER-05) no puede prepararse hasta aprobar `LAT-01`; las tarjetas posteriores
heredan el mismo conducto de último fotograma. El banco de **PER-04** muestra brazo IZQ/DER,
estado `raised/lowered/neutral`, fase y episodios abiertos; **PER-05** muestra la cronología
`confirmado`/`cerrado` con motivo (`released`, `signal_lost`, `subject_lost`), usando los
umbrales de `josvision.arms` (150 ms para confirmar, 200 ms para cerrar, hueco máximo 250 ms).
Un gesto breve no se confirma y una pérdida de señal cierra el episodio como interrumpido. Ver
[ADR-0013](../adr/0013-josvision-pose-en-el-navegador-para-el-banco-visual.md),
[ADR-0014](../adr/0014-josvision-camaras-del-proyecto-en-el-banco-visual.md) y
[modelos/mediapipe-pose.md](modelos/mediapipe-pose.md). Es evidencia de interfaz y postura
observable, **no** de precisión de RTMPose (puerta 1 sigue pendiente).

El catálogo de cámaras de cada instancia sale de `admin/api_camaras_lab.php` (autenticado):
solo devuelve cámaras reales y encendidas con URL MJPEG relativa firmada; nunca RTSP ni
credenciales. RF conserva su login propio: si la pestaña no tiene sesión en el panel RF, ese
grupo aparece como no disponible hasta iniciar sesión en `/rf`. Este uso de cámaras de RF u
Ojos es **solo para el banco visual** (una cámara por prueba, inferencia local, sin grabación)
y no sustituye la validación física de LAB02 con cámara de laboratorio.

En `liveyourdre2` la UI corre como unit systemd `rf-labui` (`deploy/labui/`, solo
`127.0.0.1:8790`, estado persistente en `/var/lib/josvision-labui`); `deploy_ojos.sh` la
instala/reinicia cuando cambia el laboratorio y no toca el motor.

- Las pruebas técnicas (pytest, `verify_lab00.py`, build, regresión) **no** se lanzan desde
  `/rf/lab`: las ejecuta OpenCode tras cada cambio.
- Cuando OpenCode termina y verifica un lote, habilita el gate actual con
  `python3 -m josvision_lab labui-state --out-root <dir> ready --gate G1 --check "pytest -q" ...`.
  Esto activa **todas** las tarjetas de ese gate a la vez.
- El operador abre cada tarjeta disponible, realiza la prueba visual (cámara/vídeo/simulación),
  registra el intento y decide manualmente **Aprobar** o **Rechazar**.
- Un gate solo se supera cuando todas sus tarjetas bloqueantes están aprobadas. Si una se
  rechaza, se detiene todo el desarrollo posterior (`global_blocked`) hasta corregir y volver
  a preparar el gate con una revisión nueva.
- Cambios relevantes pueden invalidar una aprobación: la tarjeta pasa a `obsoleta` y exige
  repetir la prueba (`labui-state invalidate --card PER-02 --reason "..."`).

El estado se persiste en `<out-root>/lab-state.json` (por defecto
`/tmp/opencode/josvision-labui/lab-state.json`). La API es `GET /rf/lab/api/status`,
`GET /rf/lab/api/cards/<id>`, `POST /rf/lab/api/gates/<id>/ready`,
`POST /rf/lab/api/cards/<id>/attempts`, `POST /rf/lab/api/cards/<id>/decision` y
`POST /rf/lab/api/cards/<id>/invalidate`. El servidor sigue escuchando solo en `127.0.0.1`.

## 1. Prueba sintética primero (sin cámara, sin pesos) — debe dar valores conocidos

```bash
nice -n 19 python3 -m josvision_lab live-run --synthetic \
    --out /tmp/opencode/live-demo --run-id syn-1 --hud html
```

Qué debes ver en la salida JSON: `"ok": true`, `mode: "live-run-synthetic"`,
`synthetic: true`, `samples ≈ 466`, `effective_fps: 30.0`, `inference_calls == samples`,
`calls_per_emitted_frame: 1.0`, HUD estático en
`/tmp/opencode/live-demo/syn-1/live-hud.html` (abrirlo: eje de tiempo, esqueleto, brazo,
episodios y estado). Episodios esperados en `events.jsonl`: derecha arriba (~1 s), izquierda
arriba (~5 s), bilateral (~9–12 s, con la muñeca izquierda oculta 9,5–9,75 s →
`signal_lost` y re-confirmación), escena vacía al final → HUD `SUSPENDIDO (no_subject)`.

Reproducir **sin proveedor** y comparar:

```bash
JOSVISION_FORBID_PROVIDER=1 nice -n 19 python3 -m josvision_lab replay \
    --run-dir /tmp/opencode/live-demo/syn-1 --out /tmp/opencode/live-demo --run-id rep-1
nice -n 19 python3 -m josvision_lab compare \
    /tmp/opencode/live-demo/syn-1 /tmp/opencode/live-demo/rep-1   # exit 0 = equivalentes
```

Opcional M2 en sintético (pala filtrada + buzones + calibración de destello):

```bash
# pares destello de ejemplo: (t_evento_us, t_fotograma_us)
cat > /tmp/opencode/flash-pairs.json <<'JSON'
{"pairs": [[1000000,1042000],[1100000,1141000],[1200000,1242000],[1300000,1343000]]}
JSON
nice -n 19 python3 -m josvision_lab live-run --synthetic \
    --out /tmp/opencode/live-demo --run-id syn-m2 --hud html \
    --pong --filter ema --mailbox fast:4 --mailbox slow:2 \
    --flash-pairs-json /tmp/opencode/flash-pairs.json
```

Verás en el HUD `Pala [ema]: ...` y `Buzones: fast(drop=..,pend=..), slow(...)`; en el JSON
`delay_us` (mediana ≈ 42500), `delay_err_us > 0`, `mailboxes.slow.dropped == samples - 2`.

## 2. Prueba con cámara real (requiere puerta 1 resuelta: pesos con sha256 verificado)

```bash
# guarda las ejecuciones reales en <DIR_PRIVADO>, NUNCA en Git
nice -n 19 /tmp/opencode/jv-live-venv/bin/python -m josvision_lab live-run \
    --camera 0 \
    --model /ruta/a/rtmpose.onnx \
    --profile labs/josvision/profiles/lab01.json \
    --out <DIR_PRIVADO>/josvision/live --run-id live-1 \
    --hud html --hud-port 8765 \
    --delay-us 0 --delay-err-us 30000
# (o --hud window; si el modelo no carga: "ModelUnavailableError ..." => pesos/ruta)
```

### Qué hacer delante de la cámara (en este orden)

1. **De pie, brazos abajo** (5 s): HUD debe mostrar `ESTADO: OK`, FPS > 0, edad del dato
   pequeña (decenas de ms) y brazos en `idle`/`lowered`.
2. **Levantar el brazo derecho** anatómico (el que cae a la izquierda de la imagen si miras
   de frente) y mantenerlo > 1 s: en ~150 ms el HUD muestra `Brazo DER: raised` y
   `Episodios abiertos: arm.raised:right`; al bajarlo (~200 ms) pasa a `closed`.
3. **Levantar el brazo izquierdo** anatómico: ídem con `left`.
4. **Levantar ambos** a la vez: aparece `arms.raised_both:both` y los episodios individuales
   quedan absorbidos en la salida combinada.
5. **Mover las manos por debajo del hombro** (~15 s): no debe abrirse ningún episodio
   `arm.raised` (solo `neutral`/`lowered`).
6. **Ocultar una mano** detrás del cuerpo o fuera de cuadro: el lado muestra
   `no usable: wrist_missing`; si dura más que 250 ms se cierra el episodio con
   `closure_reason: signal_lost` (no se inventa un descenso).
7. **Taparse/salir del encuadre**: `degraded (body_cut/low_quality)` o `no_subject`; el HUD
   muestra `ESTADO: SUSPENDIDO (<motivo>)`. Al volver debe recuperarse.
8. **Destello** (LED/pantalla) para medir el retraso: anota el instante físico con reloj
   conocido y pasa los pares a `lab02-flash` (abajo). Repetir ~30 destellos.

### Qué significa cada discrepancia

| Lo que ves | Causa probable | Qué revisar |
|---|---|---|
| `FPS` bajo o `edad del dato` creciente | CPU/decodificador saturado o proveedor lento | confirma `nice -n 19`, `--intra-op-threads 1`, resolución de cámara; mira `effective_fps` |
| brazo invertido (dice right cuando es left) | espejo de presentación o `channel_order` | los lados son anatómicos; la imagen no se invierte. Revisa `channel_order` y la ficha del modelo |
| nunca confirma un brazo levantado | hombros/muñeca con `q < 0.5`, escala de hombros pequeña, o duración < 150 ms | iluminación/encuadre; `arm.scale_reason`; mantén el brazo > 0.5 s |
| `SUSPENDIDO (wrist_missing)` intermitente | mano fuera del encuadre o mala calidad | acerca/alarga el brazo o mejora la luz |
| baja `wrist_speed`/falso movimiento en LAB03 | cámara movida o ruido del detector | mira `camera_motion_suspected`; usa trípode |
| destello: `n < 3` o dispersión alta | eventos y fotogramas mal emparejados o cámara lenta | repite con destello de ≥ 1 fotograma y `--search-window-us` adecuado |

### Calibrar el retraso de captura (destello) y pasarlo a `live-run`

```bash
# 1) pares medidos: (t_evento_fisico_us, t_fotograma_que_muestra_el_destello_us)
cat > <DIR_PRIVADO>/josvision/flash-pairs.json <<'JSON'
{"pairs": [[1000000,1042000],[1500000,1541500]]}
JSON
nice -n 19 python3 -m josvision_lab lab02-flash \
    --pairs-json <DIR_PRIVADO>/josvision/flash-pairs.json \
    --out-json <DIR_PRIVADO>/josvision/flash-result.json
# salida: median_us (retraso), p95_us, sigma_us, t_err_us (declarable), usable (>=3 pares)

# también desde una traza de brillo: {"times_us":[...],"brightness":[...],"event_times_us":[...]}
nice -n 19 python3 -m josvision_lab lab02-flash --trace-json traza.json

# 2) usar el retraso en la demo (o --delay-us/--delay-err-us a mano)
nice -n 19 python3 -m josvision_lab live-run ... \
    --flash-pairs-json <DIR_PRIVADO>/josvision/flash-pairs.json
```

### Medir latencia física con la segunda cámara (LAB02.4)

Con un teléfono a 120/240 FPS que vea a la vez el movimiento y la pantalla:

```bash
# pares (t_fisico_us, t_pantalla_us) en el reloj de la cámara externa
nice -n 19 python3 -m josvision_lab lab02-latency \
    --pairs-json pares.json --expected-events 100 --out-json latencia.json
# o trazas de ROI: {"times_us":[...],"physical":[...],"screen":[...]} con --threshold
nice -n 19 python3 -m josvision_lab lab02-latency --trace-json traza-roi.json --threshold 20
```

Salida: `p50_us`, `p95_us`, `max_us`, `lost`, `slope_us_per_s`, `increasing`. El presupuesto
preliminar es p95 ≤ 100 ms sin retraso creciente; se confirma o rectifica con el equipo real.

## 3. Archivos que se guardan y dónde

* **Sintético**: se puede guardar en `/tmp/opencode/...` (desechable).
* **Real**: solo bajo `<DIR_PRIVADO>` (fuera de Git y de rutas web).
* En cada ejecución (`<out>/<run_id>/`):
  * `manifest.json` (config, fuente, reloj `mono:live`, calibración, huellas),
  * `samples.jsonl` (observaciones + ticks), `events.jsonl` (episodios `arm.raised`,
    `arms.raised_both`), `diagnostics.json`, `metrics.json`,
  * `consumers/live-hud.json` (+ `paddle.json`, `mailboxes.json` si se activan),
  * `live-hud.html` (HUD estático del modo sintético/sin servidor) y `report.html`.
* En Git solo entran **resúmenes JSON** en `docs/josvision/evidencia/`
  (`live-run-m1.json`, `live-run-m2.json`, `lab03-*.json` … `lab05-*.json`): sin imágenes.

## 4. Comprobar que el motor y los servicios no se han visto afectados

Antes y durante la prueba (en `liveyourdre2`):

```bash
hostname                       # debe ser el host de laboratorio declarado
uptime                         # carga media
systemctl is-active rf-capturador rf-detector rf-clasificador rf-clasificador-serve \
    rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-photo rf-stream
# marcas de arranque: no deben cambiar durante la prueba
systemctl show -p ActiveEnterTimestamp rf-capturador rf-live rf-detector
# proceso de laboratorio: prioridad nice 19 y CPU modesta
ps -eo pid,ni,pcpu,rss,etime,cmd | grep -E 'josvision_lab|live-run' | grep -v grep
```

Reglas que garantizan el aislamiento: venv propio (nunca `motor/venv`), `nice -n 19`,
`intra_op_threads <= 2`, sin `import motor` (`verify_lab00.py` paso `static`/`regress`), sin
puertos fuera de `127.0.0.1` y sin descargas salvo los pesos aprobados. Si algún servicio
cambia de estado o de `ActiveEnterTimestamp`, detén la prueba y repórtalo.

## 5. LAB03–LAB05 (sintético; físico cuando haya tomas reales)

```bash
nice -n 19 python3 -m josvision_lab lab03-synthetic   # body.motion, quietud, Dance Freeze
nice -n 19 python3 -m josvision_lab lab04-synthetic   # carriles, suelo, sincronía, rondas
nice -n 19 python3 -m josvision_lab lab05-synthetic   # coreografía, forma/amplitud, ritmo, validación
```

Pendientes de operador (no inventar): umbral de quietud (LAB03.2), umbral de cámara movida y
6 puntos de suelo (LAB04.2), retraso audio→vídeo real (LAB04.3), 30 rondas y dos
participantes (LAB04.4/LAB05).


## LAT-01 rediseñada (RT-10) — cómo probar cuando llegue el momento

La tarjeta LAT-01 de `/rf/lab` mantiene el gate GL (única tarjeta) y ejecuta el banco
con canvas atómico (imagen y esqueleto del mismo fotograma). Muestra: fuente, FPS
recibidos/analizados/mostrados, saltos del consumidor, `mismatches`, backend y modelo,
latencia conocida por tramos con **latencia física «SIN MEDIR»**, veredicto con umbrales
perceptibles y diagnósticos confirmados/sospechados. Botón «Exportar informe»: JSON sin
imágenes ni credenciales.

Reglas de aprobación (validadas en servidor): cámara real; sesión de runtime del servidor
(requiere `JOSVISION_LABUI_REALTIME=1` y proveedor real); ≥20 muestras; revisión vigente;
sin diagnósticos bloqueantes; perfil satisfecho; **latencia física medida**. Un resultado
negativo se puede registrar siempre. Detalle completo en
[realtime/INFORME-AUDITORIA.md](realtime/INFORME-AUDITORIA.md) (sección 13).
