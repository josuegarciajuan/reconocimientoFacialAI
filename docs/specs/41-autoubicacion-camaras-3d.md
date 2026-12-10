# 41 · Autoubicación de cámaras del plano 3D

> Estado: implementado (2026-12-10). Continúa la spec
> [35 · Plano 3D](35-plano-3d.md), que cubre la maqueta, las líneas y el
> visor. Aquí vive lo que coloca **la cámara** en su sitio real a partir de su
> propio directo.

## El problema

Las líneas seguían saliendo «desordenadas» en el plano. Las causas medidas:

1. La pose de cada cámara (`x`, `z`, `rumbo`, `fov`, `alcance`) era una
   estimación manual de la maqueta. Un error de 5° en la inclinación desplaza
   el punto del suelo varios metros.
2. El lienzo del trazador es 4:3 (750×562) y las cámaras no, así que el FOV
   vertical estaba mal derivado (corregido en la v3 de la spec 35).
3. La verificación en directo solo miraba si el encuadre se había movido
   (ORB contra un fotograma de referencia): nunca corregía la geometría.

Conclusión: el problema no era el orden de las líneas sino **la pose de las
cámaras**. Esta spec resuelve eso.

## Idea

La maqueta ya sabe dónde están los muros, las puertas y el mobiliario. Se
proyecta la maqueta como **alambre** sobre el fotograma real y se busca la pose
que mejor encaja con los bordes de la imagen. Nada de «buscar la línea»: se
ajusta **la cámara**, y con ella se recolocan todas sus líneas.

## Pipeline (`motor/core/plano3d_autocalib.py`)

1. **Mapa real** (`preparar_mapa`): mediana + gaussiano para quitar ruido,
   Canny con umbrales derivados de la energía del gradiente, transformada de
   distancia y orientación del gradiente.
2. **Semilla** (`semilla_de_fuga`): segmentos con LSD (Hough de reserva) →
   punto de fuga vertical → `pitch` y `roll` aproximados. El `rumbo` parte del
   declarado.
3. **Búsqueda**: rejilla gruesa (rumbo ±10°, pitch ±8°, fov ×0,9/1/1,1) y
   refinamiento **Nelder-Mead acotado** (implementado sin dependencias) sobre
   (rumbo, pitch, roll, fov, dx, dz, altura) con regularización al prior.
4. **Coste**: chamfer truncado alambre→bordes reales, penalización por
   orientación discordante y término de cobertura. Una sola dirección (no
   simétrica) para ser robusto a la textura y a lo que no está en la maqueta.
5. **Detección de lente**: se compite con rectilínea, gran angular y ojo de pez;
   se cambia de modelo solo si la mejora supera el 15 %.
6. **Oclusión exacta**: los muros se tratan como planos 3D y se descarta el
   alambre que queda detrás (test baricéntrico, no profundidad de esquinas).

### Límites (prior)

| Parámetro | Rango |
|---|---|
| rumbo | ±25° |
| pitch | ±15° |
| roll | ±5° |
| FOV | ±18 % del declarado |
| x, z | ±0,60 m |
| altura | ±0,35 m |

## Módulos

| Archivo | Responsabilidad |
|---|---|
| `motor/core/plano3d_lente.py` | Lentes: rectilínea, gran angular (k1/k2), ojo de pez equidistante y equisólida. Ida y vuelta píxel↔rayo. |
| `motor/core/plano3d_pose.py` | Pose de cámara: píxel→rayo, punto→píxel, roll, corte con el suelo. Mismo modelo que `plano3d_geometry._cam_dir`. |
| `motor/core/plano3d_wireframe.py` | Aristas 3D con peso, muestreo, proyección, oclusión exacta. |
| `motor/core/plano3d_autocalib.py` | Mapa de bordes, puntos de fuga, Nelder-Mead, coste, métricas, previsualizaciones y CLI. |
| `motor/capturar_frames.py` | Captura N fotogramas (RTSP/MJPEG o bridge) a `planos/lineas3d/cam<id>_auto_<k>.jpg`. |
| `libs/lineas3d_geo.php` | Puente PHP↔Python: ejecutar módulos, recalcular líneas, analizar/aplicar/revertir una cámara. |
| `libs/lineas3d.php` | Datos: borradores, ajustes por local, snapshots de líneas, calibración v3. |
| `admin/pages/config/plano3d/autocalib_run.php` | Ejecutor en segundo plano (un trabajo por local, con `flock`). |
| `admin/pages/config/plano3d/lineas_ajax.php` | Endpoints `a=autocalib_*`. |
| `admin/pages/config/tabs/tab_plano.php` | Panel «🧭 Autoubicar cámaras» con tarjetas y comparador. |

## Métricas (honestas)

- `residuo_px`: distancia media del alambre al borde real más cercano.
- `cobertura`: fracción (ponderada) de alambre con soporte real a ≤3 px.
- `ambiguedad`: cuánto mejora el mejor coste frente al segundo candidato.
- `confianza`: combinación de las tres más la orientación.
- `desplazamiento_m`: cuánto se mueve la cámara respecto a la maqueta.

Si hay poca señal se devuelve **confianza baja**, no una pose inventada.
Motivos posibles: `poca señal`, `cobertura baja`, `pose ambigua`.

## Modos de aplicación (por local)

| Modo | Comportamiento |
|---|---|
| `revisar` (por defecto) | Todo pasa por la tarjeta: aplicar / ajustar a mano / descartar. |
| `auto` | Se aplica solo si pasa los umbrales (residuo ≤6 px, cobertura ≥0,55, ambigüedad ≤0,12, confianza ≥0,60). Queda marcado como `auto` y se puede revertir. |
| `avisar` | Nunca aplica; solo avisa cuando detecta deriva. |

Ajuste en `plano3d_ajustes` (tabla nueva) con umbrales configurables.

## Flujo de usuario

1. **🧭 Autoubicar cámaras** en la barra del visor.
2. Progreso por cámara (capturando → analizando → listo) en un `aria-live`.
3. Tarjeta por cámara:
   - comparador con deslizador entre **pose actual** (rojo) y **propuesta**
     (verde), con el alambre y las líneas sobre el fotograma real;
   - métricas en texto y semáforo con icono y palabra (no solo color);
   - botones **Aplicar**, **Ajustar a mano** (abre la calibración de 4 puntos),
     **Descartar** y, en las aplicadas, **Revertir**.
4. **Aplicar** guarda la pose en `plano3d_camara_calib`
   (`metodo='auto'`, `pose_auto=1`), recalcula las líneas de esa cámara
   (nunca las `manual`) y guarda el antes/después en `plano3d_autocalib`.
5. **Revertir** restaura la pose y las líneas anteriores.

## Precedencia al proyectar una línea

1. Homografía manual (`calibrada`) — lo más fiable si existe.
2. **Pose autoubicada aplicada** (`pose_auto`).
3. Ancla del plano 2D (`plano2d`).
4. Proyección con la pose declarada en la maqueta.

En los cuatro casos se aplica después la capa C de la spec 35 (encaje a muros
y vanos de puerta).

## Verificación en directo (capa D)

`a=verificar` añade, además de ORB, un **reencaje barato** de la pose guardada
(`accion: "evaluar"`, sin optimizar). Si el residuo empeora respecto al
guardado más de 2,2× (mínimo 8 px), la cámara pasa a `deriva` y sus líneas se
marcan para revisar. Las líneas `auto` solo se ascienden a `verificada` si la
pose sigue encajando.

## Datos (migración `sql/2026-12-10-plano3d-autocalib.sql`)

- `plano3d_camara_calib`: + `lente`, `k1`, `k2`, `aspecto`, `residuo_px`,
  `cobertura`, `metodo`, `pose_auto`, `autocalib_en`.
- `plano3d_autocalib`: borradores y auditoría (`pose`, métricas, imágenes,
  `pose_anterior`, `lineas_antes`, `lineas_despues`, estado, decisión).
- `plano3d_ajustes`: `autocalib_modo` (`revisar|auto|avisar`) y umbrales JSON.

Los ficheros de trabajo (`cam<id>_auto_*.jpg`, previsualizaciones, estado y
log) viven en `admin/pages/config/planos/lineas3d/` (runtime, gitignored).

## Endpoints (`lineas_ajax.php`)

| Acción | Uso |
|---|---|
| `a=autocalib_lanzar` (POST) | `{camaras:[]}` (vacío = todas las colocadas). |
| `a=autocalib_estado` | Progreso, borradores, ajustes y resumen. |
| `a=autocalib_cancelar` (POST) | Cancelación cooperativa entre cámaras. |
| `a=autocalib_borradores` | Borradores y aplicadas. |
| `a=autocalib_img&id&tipo` | JPEG de previsualización (`actual`/`propuesta`). |
| `a=autocalib_aplicar` (POST) | Aplica y recalcula las líneas de la cámara. |
| `a=autocalib_descartar` (POST) | Descarta el borrador y borra sus imágenes. |
| `a=autocalib_revertir` (POST) | Vuelve a la calibración y líneas previas. |
| `a=autocalib_ajustes` (GET/POST) | Modo y umbrales del local. |

Todo se acota al `local_id` de la sesión; nunca se expone la URL RTSP.

## Rendimiento

El ajuste es vectorizado con numpy (una sola proyección de todo el alambre por
evaluación) y usa un solo hilo de OpenCV. Presupuesto: ~1–3 s por cámara en
dev; en producción con el motor a plena carga se limita a una cámara cada vez
y a 180 s por cámara. Un trabajo por local (`flock`).

## Tests

- `motor/tests/test_plano3d_lente.py` — ida y vuelta en las cuatro lentes.
- `motor/tests/test_plano3d_pose.py` — equivalencia con la geometría, roll,
  proyección vectorizada vs. escalar.
- `motor/tests/test_plano3d_wireframe.py` — aristas, pesos, oclusión, recorte.
- `motor/tests/test_plano3d_autocalib.py` — recupera la pose de un render
  sintético (con y sin ruido), no inventa pose con imagen negra, Nelder-Mead.
- `motor/tests/test_plano3d_geometry.py` — encaje a muros/puertas y precedencia
  de fuentes.
- `tests/plano3d_lineas_contrato_test.php` — guardas estáticas de todo lo
  anterior (migración, funciones, endpoints, UI accesible, lock).

## Limitaciones conocidas

- Cámara que solo ve pared lisa o suelo sin bordes: poca señal → confianza baja
  y flujo manual.
- Maqueta imprecisa (muro mal puesto): la pose se ajusta a la maqueta, no a la
  realidad. La tarjeta muestra el alambre para verlo.
- El ajuste no mueve la cámara **en la maqueta**; solo cambia su calibración
  óptica. Corregir la maqueta es un cambio de dato aparte.

## Calibración manual contra la maqueta 3D (2026-12-11)

El ajuste automático resuelve la mayoría de cámaras, pero hay casos en los que
la escena no da bordes fiables (pared lisa, mucha gente, cámara muy picada).
Para esos casos, la calibración manual ya no se hace contra el croquis 2D sino
**contra la maqueta**: el usuario marca el mismo punto en la imagen y en el 3D,
y el 3D devuelve metros directamente (sin pasar por la afinidad croquis→metros,
que era una fuente de error).

### Fotograma de calibración

`a=frame&camara=N[&fresco=1]` sirve un JPEG acotado al local (nunca la URL
RTSP), con `Cache-Control: no-store` y cabeceras `X-Frame-Origen`
(`fresco|snapshot`), `X-Frame-Edad`, `X-Frame-Ancho` y `X-Frame-Alto`.

- Reutiliza el último fotograma de trabajo si tiene <20 s.
- Si no, captura con `motor/capturar_frames.py` (1280 px, `flock` por cámara,
  timeout 15 s).
- Si la captura falla, cae al snapshot de la rejilla y luego a `dofoto.py`.
- El cliente lo carga con `fetch` + `blob`, así que **los errores se ven**: si
  no hay imagen, la interfaz dice el motivo y ofrece «Recargar imagen». Antes
  la imagen se cargaba con `<img src>` y un `onerror` silencioso, de ahí el
  «no aparece» sin más pistas.

### Dos modos de marcado

| Modo | Cómo funciona |
|---|---|
| **Marcar en 3D** | Un clic en la imagen + un clic en la maqueta = un par. La maqueta pasa a vista cenital de la planta de la cámara. |
| **Arrastrar el alambre** | Se proyectan puntos de referencia de la maqueta sobre la foto (esquinas de muro, jambas, rodapié, mobiliario): el usuario los arrastra a su sitio real y la pose se ajusta sola. |

En ambos modos:

- **Imán**: `plano3d/snap.js` (puro, con tests en Node) devuelve los vértices
  referenciables de la planta y pega el clic al más cercano a menos de 0,30 m
  (se prefiere jamba > muro > mobiliario). Se puede evitar con `Alt`.
- **Residuos por par** en la lista, con semáforo y texto (no solo color).
- **Fantasma**: las líneas de esa cámara se redibujan ya reproyectadas con la
  calibración provisional.
- **Advertencias** que evitan calibraciones falsamente buenas: puntos
  agrupados, área cubierta pequeña, error alto y par atípico.
- **Accesibilidad**: `aria-live` con el paso actual, pines movibles con flechas
  (Shift = 5 px) y botón de texto para descartar cada punto.

### Ajuste

`motor/core/plano3d_puntos.py`:

- `sugerir()` elige hasta 16 hitos visibles con **máxima dispersión** en la
  imagen (evita puntos amontonados, que dan error pequeño y calibración mala).
  Si hay menos de 6 esquinas a la vista añade puntos del rodapié.
- `ajustar()` minimiza el error de reproyección con **el mismo modelo de
  cámara** que proyecta las líneas (no PnP de OpenCV, que introduciría una
  discrepancia de convenciones): rejilla gruesa + multiarranque + Nelder-Mead
  sobre (x, z, alto, rumbo, pitch, roll, fov), con pérdida Huber y recorte.
  Devuelve `residuos` por punto, `atipico`, `fiable` y la `proyeccion` de los
  puntos que se le pidan (para recolocar las asas no arrastradas).

Con un punto mal marcado la pose sigue saliendo bien y el punto se señala como
atípico.

### Guardado

- **Solo puntos de suelo** → homografía (camino existente, `metodo=homografia`).
- **Algún punto con altura** (dintel, mesa, techo) → pose completa
  (`pose_auto=1`, `metodo=asistida`), que entra en la precedencia normal: manda
  sobre el ancla del croquis.
- Los pares se guardan en `plano3d_camara_calib.puntos` (migración
  `2026-12-11-plano3d-calib-puntos.sql`), así que la calibración se puede
  **reabrir y retocar** en vez de empezar de cero.
- Tras guardar se recalculan las líneas de esa cámara.

### Endpoints nuevos

| Acción | Uso |
|---|---|
| `a=frame&camara=N[&fresco=1]` | JPEG para marcar puntos. |
| `a=calibrar_vista_previa` (POST) | Homografía provisional, residuos, atípico, advertencias y líneas reproyectadas. |
| `a=calibrar_sugerir&camara=N` | Puntos de referencia visibles con su proyección. |
| `a=calibrar_resolver` (POST) | Pose por ajuste de puntos + reproyección para recolocar asas. |

### Pruebas

- `motor/tests/test_plano3d_puntos.py` — hitos, dispersión, residuo cero con la
  pose exacta, recuperación de la pose, tolerancia a un punto malo, solo suelo.
- `tests/js/plano3d_snap.test.mjs` — imán: candidatos, empates por peso,
  tolerancia, planta vacía (`node --test tests/js/`).
- `tests/plano3d_lineas_contrato_test.php` — guardas estáticas de todo lo
  anterior (endpoints, cabeceras del fotograma, módulos, accesibilidad).
