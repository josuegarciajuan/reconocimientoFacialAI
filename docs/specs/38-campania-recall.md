# 38 — Campaña de recall: evidencia independiente, oráculo y correlación

Estado: **implementado** (2026-12-07). Herramienta operativa, apagada por
defecto. Acompaña a la spec 34 (cero pases perdidos / cero infiltraciones).

## Objetivo

Demostrar, con una fuente de verdad **independiente del propio pipeline**, que:

1. **no se pierde ningún pase facial exigible** por delante de ninguna cámara;
2. la **clasificación** no crea duplicados, infiltraciones ni falsas fusiones;
3. los **cruces de línea** se registran exactamente una vez, con la dirección
   correcta y dentro del segmento dibujado.

Un pase es **exigible** cuando la evidencia independiente confirma **cara
visible y utilizable** (frontal/oblicua, tamaño mínimo). Nucas y oclusiones
totales se reportan aparte (`SIN_CARA`) y no entran en el denominador.

## Por qué hace falta

`motor/audit/oraculo_pases.py` reconstruye pases **desde los clips que genera
`rf-stream`**. Si el pipeline no abre evento o no guarda clip, el mismo sistema
que se audita oculta la pérdida. Esta campaña graba **antes** de cualquier
decisión del motor y analiza después.

## Arquitectura

```
PRODUCCIÓN (mail)                          DESARROLLO (liveyourdre2)
┌───────────────────────────┐   rsync     ┌──────────────────────────────┐
│ rf-campania-record         │ ──────────▶ │ anillo 12 h (motor/campania) │
│  · 1 hilo por cámara       │  (puller)   │ rf-campania-pull.timer       │
│  · substream RTSP (fallback│             │ rf-campania-oracle.timer     │
│    al principal)           │             │  · detector + agrupado pases │
│  · 3 fps, MJPG 60 s        │             │  · correlación con BD        │
│  · manifiesto recv_ts      │             │  · informe PASS/FAIL/N-E     │
└───────────────────────────┘             └──────────────────────────────┘
```

- **Independiente**: no lee frames del broker, no comparte capturador con
  `rf-stream`, no reutiliza sus decisiones. Aunque `rf-stream` esté parado,
  sigue grabando (y esa ausencia será visible en la correlación).
- **Aislado por cámara**: un hilo por cámara; la caída de una no afecta a las
  demás ni reinicia el servicio.
- **Barato**: en `mail` la lectura a 3 fps sobre el substream (704×576) se midió
  en ~0,4–0,9 núcleos para las 11 cámaras; la codificación XVID a ese ritmo es
  despreciable frente a ella. La cámara 19 no expone substream y
  cae al stream principal automáticamente.

### Formato en disco

```
motor/campania/spool/<cam>/<YYYYmmddTHHMMSSZ>.avi   MJPG (atómico vía .part)
motor/campania/spool/<cam>/<YYYYmmddTHHMMSSZ>.json  manifiesto
```

El manifiesto es la **fuente de verdad temporal**: cada fotograma guarda su
`recv_ts` (epoch). El AVI se escribe con `fps` nominal; el oráculo usa
`recv_ts`, nunca índice/fps. Los segmentos incompletos (`.part.avi` o sin
`.json`) no cuentan.

## Métricas y gates

| Métrica | Fuente | Gate |
|---|---|---|
| Cobertura técnica | manifiestos por cámara/minuto | sin huecos > 2 s evaluables |
| Recall de pases | referencia `PASS` / exigibles | **100 %** en rondas controladas |
| Recall final | `PASS` tras drenar colas | **100 %** |
| Infiltraciones (conocidos) | rondas + revisión | **0** |
| Duplicados activos | personas por individuo | **0** extra |
| Falsas fusiones | historial + revisión | **0** |
| Cruces perdidos | esperados vs `cruces_lineas` | **0** |
| Cruces espurios | guardados dentro de cobertura | **0** |
| Duplicados de cruce | 1 por paso | **0** |

Estados por pase: `PASS`, `FAIL`, `NO_EVALUABLE` (hueco de cobertura),
`SIN_CARA`. **Nunca** se convierte falta de evidencia en éxito.

### Correlación

- **Pases**: cada pase de referencia se cruza con **evidencia registrada** de la
  misma cámara que solapa en `±RF_CAMPANIA_MATCH_WINDOW_S`. La evidencia es la
  unión de `avistamientos` (F4, preferente) y `estancias` (lo que hoy escribe el
  clasificador mientras el stream no publique sidecars de avistamiento).
- **Cruces**: la trayectoria del pase (centros de cara) se proyecta sobre cada
  segmento de línea en coordenadas canónicas (750×562) y se compara con
  `cruces_lineas` (`linea_id`, epoch) en `±RF_CAMPANIA_CROSSING_WINDOW_S`.
  Los guardados sin esperado cuentan como **espurios** solo si caen dentro de
  cobertura de referencia.

## Operación

```bash
# Producción (mail)
python3 -m tools.campania record          # o: systemctl start rf-campania-record
python3 -m tools.campania status
python3 -m tools.campania stop            # parada ordenada (cierra segmento)

# Desarrollo (liveyourdre2)
python3 -m tools.campania pull            # segmentos + snapshot BD (rsync/ssh)
python3 -m tools.campania oracle          # detector resumible sobre pendientes
python3 -m tools.campania report          # informe PASS/FAIL/N-E + gates
python3 -m tools.campania doctor          # disco, anillo, cobertura
```

Instalación:

```bash
sudo bash deploy/campania/install.sh        # detecta host (mail / liveyourdre2)
sudo bash deploy/campania/install.sh --dry-run
```

### Arranque y parada de la campaña

1. `install.sh` en producción (record) y en desarrollo (pull + oracle).
2. Comprobar `doctor` y `status`: 11 cámaras, `fps_15s ≈ 3`, huecos acotados.
3. **Reset de `mail`** (ver abajo) y arranque de `rf-stream` en `authority`.
4. Arrancar `record`; iniciar rondas controladas.
5. Al avisar el operador: `stop` en producción; el `pull` drena lo último y el
   `report` queda congelado.

## Reset de identidad (arreglado en esta campaña)

`deploy/reset_datos.sh` no contemplaba las tablas de F4 ni el ledger de
evidencia de identidad. Ahora borra también, en orden seguro y con
`FOREIGN_KEY_CHECKS=0`:

- `avistamientos`, `asignaciones_historial`, `restricciones_identidad`;
- `motor/identity_evidence` y las cachés runtime añadidas recientemente
  (`quality_probe`, `sandbox_stream`, `clasificador`, `pool_bridge`,
  `procesa_video`, `reprocesar`, `archiva_video`).

**Conserva** cámaras, líneas, planos, nodos, usuarios y `calibraciones`
(incluye `motor/calib/` con las zonas de cara). La huella de configuración
antes/después sigue verificándose.

Guarda de cobertura: `motor/tests/test_campania_reset_coverage.py` falla si una
tabla o ruta de identidad reciente deja de estar en el reset.

## Retención, disco y parada

| Parámetro | Defecto |
|---|---|
| `RF_CAMPANIA_FPS` | 3 |
| `RF_CAMPANIA_SEGMENT_S` | 60 |
| `RF_CAMPANIA_FOURCC` | XVID |
| `RF_CAMPANIA_MAX_LONG_SIDE` | 1280 |
| `RF_CAMPANIA_RETENTION_H` | 12 |
| `RF_CAMPANIA_MIN_FREE_GB` | 20 |
| `RF_CAMPANIA_SPOOL_MAX_GB` | 2 |
| `RF_CAMPANIA_DRAIN_FRAMES` | 1 |

Consumo medido a 3 fps y 704×576: **~14 KB/fotograma** con el códec por defecto
**XVID (MPEG-4)** → ≈0,46 MB/s para 11 cámaras, ≈**20 GB por anillo de 12 h**
(compatible con los 156 GB libres de `liveyourdre2`). `RF_CAMPANIA_FOURCC=MJPG`
da mejor calidad intra-fotograma a ~6× disco (≈110 GB/12 h). El puller se **detiene** si el disco libre baja de
`MIN_FREE_GB` y registra `low_disk`; el spool de producción se autolimita y deja
constancia (`spool_pruned`) si el puller se retrasa.

## Fallos y manejo

- **Cámara caída**: reconexión con backoff; el resto sigue; el hueco queda en
  `coverage` y se marca `NO_EVALUABLE`.
- **Rsync/SSH caído**: el spool retiene hasta `SPOOL_MAX_GB`; el estado lo
  registra; no se toca `rf-stream`.
- **Disco bajo en dev**: se deja de traer (`low_disk`), no se borra evidencia
  reciente ni se llena el servidor.
- **Cambio de commit/configuración**: el informe lleva el `commit`; el operador
  separa periodos al revisar.
- **Parada**: `stop` es idempotente, cierra el segmento en curso y conserva los
  huecos y discrepancias.

## Revisión posterior (cuando el operador avise)

1. `stop` en producción y `pull` final; `oracle` sobre lo pendiente; `report`.
2. Revisar cada `FAIL`: cámara, ventana, tamaño de cara, pose, clip interno,
   avistamiento/ingesta y motivo (captura, cola, detector, identidad, escritor).
3. Revisar cada cruce perdido/espurio/duplicado con su trayectoria.
4. Revisar duplicados/infiltraciones con la evidencia conservada; separar
   diagnóstico de reparación (no se reescribe identidad durante la auditoría).

## Pruebas

- `motor/tests/test_campania_segments.py`: nombres/epochs, segmentos completos,
  huecos, retención y tamaño.
- `motor/tests/test_campania_oracle.py`: cara utilizable, agrupado por IoU y
  hueco temporal, movimiento.
- `motor/tests/test_campania_correlate.py`: geometría de cruces (dirección,
  fuera de segmento), dedup, estados de pase y cruces perdidos/espurios.
- `motor/tests/test_campania_reset_coverage.py`: el reset cubre F4 y las rutas
  de identidad recientes.

## Limitaciones conocidas

- La referencia son **fotogramas**, no vídeo continuo: a 3 fps un pase muy
  rápido puede dejar 2–3 muestras. El gate por cámara y las rondas controladas
  validan que esa densidad basta; si una cámara muestra fallos por muestreo, se
  sube `RF_CAMPANIA_FPS` solo para ella.
- Los cruces de referencia usan el **centro de la cara**, no el cuerpo completo;
  para líneas muy bajas puede requerir revisión manual.
- El oráculo es intensivo en CPU; por eso es resumible (caché por segmento),
  usa `det_size` 640 sobre los segmentos de ≤1400 px, limita hilos
  (`RF_ORT_THREADS=2`) y corre en baja prioridad. Puede ir por detrás del
  directo: el **recall final** se evalúa cuando la campaña se para y el oráculo
  drena los segmentos pendientes.
