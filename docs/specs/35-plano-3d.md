# 35 · Plano 3D del local (maqueta y generador)

Estado: implementado (2026-12-07). Sustituye el uso "decorativo" del plano 2D por una
**maqueta 3D navegable** en `admin/index.php?page=config&tab=plano`, que pasa a ser la
vista por defecto. El croquis original sigue disponible en una pestaña nueva.

## Piezas

| Pieza | Ruta | Qué hace |
|---|---|---|
| Librería | `libs/plano3d.php` | Esquema, validación, guardado atómico (historial), estado del trabajo. |
| Visor | `admin/pages/config/plano3d/viewer.js` | three.js 0.187 (vendor local en `admin/files/three/`): plantas, salas, muros, puertas, escaleras, mobiliario y cámaras. |
| Pestaña | `admin/pages/config/tabs/tab_plano.php` | Conmutador 3D/2D, botón «Generar plano 3D», modal de descripción, progreso y editor de JSON. |
| Endpoints | `admin/pages/config/acciones_ajax.php` | `a=23` maqueta+texto+estado · `a=24` generar · `a=25` estado · `a=26` guardar JSON · `a=27` cancelar. |
| Generador | `tools/plano3d/generar.py` | Pipeline VLM local: croquis (+ snapshots) → descripción → JSON de maqueta. |
| Estilos | `admin/files/sections.css` (bloque `p3d-*`) | Barra, lienzo, etiquetas, tarjeta de cámara y barra de progreso. |

## Ficheros de datos (no van en git)

Todo vive en `admin/pages/config/planos/`:

- `plano3d_<local>.json` — la maqueta (metros). Única fuente de verdad del visor.
- `plano3d_<local>.texto.txt` — última descripción escrita (se precarga en el modal).
- `plano3d_<local>.camaras.json` — inventario de cámaras enviado al generador.
- `plano3d_<local>.estado.json` — progreso (`nada|generando|listo|error`).
- `plano3d_<local>.log` — salida del proceso Python.
- `historial/plano3d_<local>_<fecha>.json` — copia de la maqueta anterior en cada guardado.

## Formato de la maqueta

Unidades: metros. Ejes como en el croquis: `x` derecha, `z` abajo, `y` altura.
`rumbo` de una cámara: grados horarios vistos desde arriba (0 = +x, 90 = +z).

```json
{
  "version": 1, "local_id": 1, "nombre": "Oficina", "unidades": "m",
  "escala_px_m": 0.0132,
  "plano2d": { "archivo": "plano_1.jpg", "ancho": 2000, "alto": 1506 },
  "fuente": { "tipo": "manual", "texto": "", "descripcion": "", "modelo": "" },
  "plantas": [{
    "id": 1, "nombre": "Oficina", "cota": 3.0, "alto": 2.7,
    "contorno": [[0,0],[24,0],[24,16.5],[0,16.5]],
    "salas":      [{ "codigo":"SA","nombre":"Archivo","color":"#cfd8e3","contorno":[[0,0],[5.2,0],[5.2,4.2],[0,4.2]] }],
    "muros":      [{ "x1":0,"z1":0,"x2":24,"z2":0,"alto":2.7,"grosor":0.14 }],
    "puertas":    [{ "x":15,"z":16.5,"ancho":1.05,"eje":"x" }],
    "escaleras":  [{ "x0":16.7,"z0":12.2,"x1":18.3,"z1":6.2,"cota_ini":0,"cota_fin":3.0,"peldaños":16 }],
    "mobiliario": [{ "tipo":"mesa","x":7.2,"z":7,"w":0.85,"d":1.7,"alto":0.74,"giro":0,
                     "sillas":[{"x":6.38,"z":7,"giro":270}] }],
    "camaras":    [{ "id":20,"num":1,"nombre":"Archivo","x":2.84,"z":0.3,"alto":2.45,
                     "rumbo":100,"fov":70,"alcance":4.8,"plano_px":[300,80],"vista":"" }]
  }]
}
```

`mobiliario.tipo` ∈ `mesa | armario | estanteria | mostrador | fotocopiadora | cafetera | nevera | planta`.
`camaras.id` es **el id de la tabla `camaras`** (así el clic abre su snapshot).

## Generación automática

1. Se escribe la descripción en el modal (texto libre) y se pulsa «Generar maqueta».
2. `acciones_ajax.php?a=24` guarda el texto, refresca los snapshots y lanza
   `tools/plano3d/generar.py` en segundo plano (`nohup`, PID en el estado).
3. El script: describe el croquis con el VLM local → (opcional) describe lo que ve
   cada cámara → pide al modelo de texto el JSON con `format=json` → normaliza y
   asegura que no falta ninguna cámara → escribe la maqueta.
4. El modal consulta `a=25` cada 2 s y, al terminar, redibuja el visor.

Variables de entorno (`.env`, nunca en git):

| Variable | Uso |
|---|---|
| `RF_VLM_BASE_URL` | Ollama local (por defecto `http://localhost:11434`). |
| `RF_VLM_MODEL` | Modelo de visión (por defecto `qwen2.5vl:3b`). |
| `RF_PLANO3D_MODEL` | Modelo de texto para el JSON (por defecto `qwen3.5:9b`). |
| `RF_PLANO3D_IMG_MAX` | Lado máximo de la imagen enviada al VLM (por defecto 1024). |
| `RF_PLANO3D_VLM_TIMEOUT` / `RF_PLANO3D_TXT_TIMEOUT` | Timeouts en segundos. |

### Caché

- La **descripción del croquis** se guarda en `<maqueta>.json.desc.txt` junto con el
  hash de la imagen: mientras el plano no cambie, no se vuelve a llamar al modelo de
  visión (ahorra los ~5 min del paso más caro).
- Las **vistas de cada cámara** se cachean en `<maqueta>.json.vistas.json` por
  `id: mtime` del snapshot; solo se recalculan si la imagen cambia.

### Requisito de permisos

`admin/pages/config/planos/` (y `historial/`) deben ser escribibles por el usuario
web: `chgrp www-data` + `chmod 775`. `deploy/deploy_prod.sh` ya lo aplica en cada
despliegue (antes solo se hacía con `admin/fotos_camara/`).

### Coste real medido

En `liveyourdre2`/`mail` (CPU, sin GPU y con el motor de reconocimiento a plena
carga) una sola llamada de visión tarda **~5-15 min** y una de texto (9B) **~15-25 min**
para ~2.500 tokens. Por eso:

- la descripción del croquis se hace **siempre** una sola vez;
- «leer lo que ve cada cámara» está **desactivado por defecto** (añade una llamada
  por cámara);
- el JSON es editable a mano desde el propio modal: es la vía rápida y fiable.

## Edición manual

El modal incluye «Ver / editar el JSON de la maqueta»: pegar, corregir y «Guardar JSON».
`plano3d_validar()` normaliza números, recorta rangos y rechaza maquetas sin plantas,
sin contorno o con cámaras duplicadas/sin id.

## Instancia de oficina (local 1)

La primera maqueta se construyó a mano a partir del croquis (`escala_px_m = 0.0132`,
origen px `(85,65)`), con dos plantas:

- **Planta baja** (cota 0): entrada, puerta entre los baños y tramo bajo de la escalera.
- **Oficina** (cota 3.0): SA Archivo, SC Cocina, SD administración (mostrador y
  fotocopiadora), despachos Laura/Lorenzo/Pepe, SJ Juntas, WCG/WCB, almacén y oficina
  abierta con las mesas.

Cámaras (número del croquis → id de BD): 1 Archivo→20, 2 Escaleras→22, 3 Fichar→19,
4 Fran2→16, 5 Juntas→24, 6 Laura→18, 7 Lorenzo→17, 8 Oscar→21, 9 Paco→15, 10 Pepe→23,
11 Puerta→14 (planta baja), 12 «tests»/Fran→13.

La numeración se resuelve por nombre en `plano3d_nums_por_nombre()`; se puede cambiar
por cámara en el JSON (`num`) sin tocar código.

## Líneas de vigilancia en el 3D (2026-12-09)

Botón **📏 Ver líneas** en la barra del visor: al pulsarlo se dibujan las líneas
de vigilancia de las cámaras sobre la maqueta (trazo en el suelo + cortina
vertical translúcida) y comienza una verificación en directo. Volver a pulsarlo
solo oculta la capa; no borra nada.

### Cómo se coloca cada línea (híbrido y explicable)

1. **Ancla del plano 2D** (máxima fiabilidad): si la línea está vinculada a
   `lineas_plano`, su dibujo en el croquis se transforma a metros. La afinidad
   px→metros se ajusta con las posiciones conocidas de las cámaras
   (`plano_px` ↔ `x/z` de la maqueta), así que no depende de un origen perfecto.
   Estado `sin_verificar`, confianza ~0,85, origen `plano2d`.
2. **Proyección por cámara** (sin vínculo): cada extremo se proyecta como rayo
   (posición, altura, rumbo, FOV horizontal/vertical e inclinación estimada) y se
   corta con el suelo de su planta. Confianza menor → estado `pendiente`.

El cálculo vive en `motor/core/plano3d_geometry.py` (puro, testeable).

### Verificación en directo

Una línea virtual no existe en la imagen: es un trazo dibujado. Por eso la
verificación **no busca la línea**, comprueba que el encuadre de la cámara no se
ha movido respecto al fotograma de referencia (ORB + homografía, con degradado a
miniatura si no hay OpenCV). Vive en `motor/core/plano3d_frame_verify.py`.

- Encuadre estable → `verificada` (verde).
- Sin referencia o sin señal → `sin_verificar` (ámbar), se conserva la posición.
- Deriva del encuadre → `deriva` (naranja), se ofrece recalibrar.

### Corrección cenital

Las líneas en `pendiente`/`deriva` aparecen como botones «✎ …» bajo el visor.
Al pulsarlos, el visor pasa a vista cenital y muestra dos tiradores en el suelo;
arrástralos y pulsa **Guardar posición**. Se guarda como `verificada` (origen
`manual`, confianza 1).

### Datos (migración `sql/2026-12-09-plano3d-lineas.sql`)

- `plano3d_camara_calib`: inclinación, FOV h/v, roll y pose de la cámara.
  Independiente de `camaras.calib` (esa es de reconocimiento facial).
- `plano3d_lineas`: extremos 3D, cota, altura de cortina, confianza, estado y
  origen por `linea_id` (UNIQUE).
- `admin/pages/config/planos/lineas3d/cam<id>.ref.jpg`: fotograma de referencia
  para la verificación (runtime, gitignored).

Endpoint: `admin/pages/config/plano3d/lineas_ajax.php` (`listar`, `preparar`,
`verificar`, `guardar`, `recalibrar`), siempre acotado al `local_id` de sesión.
Tests: `tests/plano3d_lineas_contrato_test.php`,
`motor/tests/test_plano3d_geometry.py`, `motor/tests/test_plano3d_frame_verify.py`.

### Corrección v2 (2026-12-09) — precisión y estabilidad

Tras las primeras pruebas reales se corrigieron fallos de fondo:

- **Altura de cámara**: ahora `cota_de_planta + alto_de_montaje`. Antes una cámara de
  la planta 1 quedaba por debajo del suelo y el rayo nunca cortaba.
- **Escala de croquis**: las líneas del plano (750×562) se escalan a la resolución real
  del croquis (`plano2d.ancho/alto`) antes de aplicar la afinidad.
- **Afinidad completa**: `plano_px → (x,z)` con 6 parámetros (rotación + escala +
  traslación), ajustada por mínimos cuadrados con las cámaras colocadas.
- **Pitch por defecto correcto**: se apunta al suelo a la distancia `alcance`; `fov_v`
  derivado del horizontal y la relación de aspecto.
- **Polilínea** (`plano3d_lineas.puntos`) recortada al contorno/huecos de la planta.
- **Versionado**: `algoritmo_version` invalida y recalcula filas antiguas la próxima vez
  que se abre; `origen='manual'` nunca se sobrescribe.
- **Calibración asistida** (`a=calibrar_camara`): con 4+ pares imagen↔plano se calcula
  una homografía suelo↔imagen (`plano3d_camara_calib.homografia`) y las líneas de esa
  cámara se resuelven invirtiéndola (mucho más fiable que suponer la inclinación).
- **Verificación honesta**: comprobar el directo ya NO asciende una geometría automática
  dudosa a «verificada» ni reescribe la confianza; solo ajusta el estado de líneas ya
  fiables (plano2d/calibrada/manual) entre `verificada` y `deriva`.
- **Interfaz**: mostrar/ocultar reutiliza la capa (no recalcula); se añaden botones
  «Recalcular» y «Calibrar cámara». Las líneas y etiquetas son **negras** (etiqueta con
  texto blanco), y al ocultar se retiran también las etiquetas DOM (fin de duplicados).

## Corrección de la cámara Laura (2026-12-10)

La maqueta del local 1 tenía la cámara **Laura** (id 18) desfasada respecto al croquis:
estaba pegada a la pared norte (x 12,55 / z 0,32, `plano_px` [1328,58]) cuando su marcador
(6) está en la **esquina sureste del recinto de administración (SD)**, justo debajo del de
Oscar (8). El plano 2D de la BD sí la tenía bien (722,203 sobre el lienzo 750×562).

Posición corregida en `plano3d_1.json`:

| Campo | Antes | Ahora |
|---|---|---|
| `x` / `z` | 12,55 / 0,32 | 15,15 / 3,30 |
| `plano_px` | [1328,58] | [1444,406] |
| `rumbo` | 165 | 190 (mira al oeste, a la oficina abierta) |
| `num` | 11 (duplicaba «Puerta») | 6 |

Notas:

- Es un **cambio de dato, no de código**: la librería, el generador y el visor ya estaban
  bien. Se aplicó con `plano3d_cargar()` + `plano3d_guardar()` como `www-data`, así que la
  validación y la copia en `historial/` se hicieron por el camino normal.
- Se borró la fila de `plano3d_camara_calib` de la cámara 18: su pose cacheada era la
  vieja y `preparar` no la regenera sola (ya tenía `algoritmo_version` actual). Se
  recreará por defecto la próxima vez que se abra «Ver líneas».
- `plano_px` se cambia junto con la posición porque el ajuste afín croquis→metros usa los
  pares `plano_px` ↔ `(x,z)` de **todas** las cámaras.
- Queda pendiente de revisar, si se acomete, el desajuste equivalente de **Oscar** (21):
  su marcador está en la pared norte del SD y la maqueta lo pone en z 1,71 con
  `plano_px` [1440,200].

## v3 — lentes, aspecto real y encaje al local (2026-12-10)

Las líneas seguían saliendo «desordenadas» en el plano por tres motivos
concretos, no por la posición de las cámaras:

1. **El lienzo del trazador es 4:3 (750×562) pero las cámaras no.** El FOV
   vertical se derivaba con `562/750` fijo, así que el rayo caía antes o
   después de lo que toca. Ahora `preparar` calcula el FOV vertical con el
   aspecto **real** de un fotograma (`getimagesize` del snapshot; si no hay
   imagen, se mantiene 4:3). El módulo Python acepta además `cam.aspecto`.
2. **Solo existía lente rectilínea.** Nuevo `motor/core/plano3d_lente.py` con
   `rectilinea`, `gran_angular` (k1, k2), `ojo_de_pez` y `equisolida`. La
   cámara de la maqueta puede fijar `lente`, `k1` y `k2`; por defecto
   rectilínea, que reproduce exactamente el cálculo anterior. La conversión
   píxel→rayo está invertida (`angulos_a_pixel`) y testeada en ida y vuelta.
3. **Cada extremo caía donde caía.** Nueva **capa C**: `encajar_a_geometria()`
   ajusta la línea a la geometría del local:
   - si atraviesa un vano de puerta, la línea se ancla al vano completo;
   - si sus extremos caen en el mismo muro, se alinea sobre el muro;
   - si caen en muros distintos casi paralelos, se gira a la dirección media;
   - si solo cae un extremo, solo ese se mueve;
   - se simplifica la polilínea (Douglas–Peucker) y se guarda el original en
     `puntos_originales` con el motivo en `snap`/`motivo`.
   Se puede desactivar o ajustar por petición: `?snap=0`,
   `?snap_tol=0.5`, `?snap_angulo=10`. Nunca toca líneas `manual`.

`ALGORITMO_VERSION` pasa a **3**, así que «Ver líneas» recalcula lo antiguo
(salvo `manual`) y refresca el FOV vertical de cada cámara.

Tests: `motor/tests/test_plano3d_lente.py` (nuevo), casos de encaje en
`motor/tests/test_plano3d_geometry.py`, y guardas estáticas en
`tests/plano3d_lineas_contrato_test.php`.

Lo siguiente (fase A del plan) es la autoubicación de cámaras por render y
comparación contra el directo.

## Autoubicación de cámaras (2026-12-10)

La v3 (lentes + aspecto + encaje) ordenó las líneas, pero el problema de fondo
era la **pose** de algunas cámaras: proyectaban suelo que no existe («fuera del
contorno»). Eso lo resuelve la autocalibración contra el directo: alambre de la
maqueta vs. bordes reales, con puntos de fuga como semilla, Nelder-Mead acotado
y detección de lente; vista previa con tarjeta por cámara y modos
`revisar|auto|avisar`.

Ver **[41 · Autoubicación de cámaras del plano 3D](41-autoubicacion-camaras-3d.md)**.

Resumen de la precedencia al proyectar una línea:

1. homografía manual (`calibrada`);
2. pose autoubicada aplicada (`pose_auto`);
3. ancla del plano 2D;
4. proyección con la pose declarada en la maqueta.

Y en todos los casos, después, la capa C (encaje a muros y vanos de puerta).

---

## Trayectos y reproductor 3D (2026-12-10)

Las rutas de personas se pueden dibujar como trayectos sobre la maqueta y reproducir
con un monigote 3D. Ver **[45 · Trayectos y reproductor 3D](45-trayectos-3d.md)**.
