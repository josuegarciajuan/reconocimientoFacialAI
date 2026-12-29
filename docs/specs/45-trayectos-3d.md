# 45 · Trayectos y reproductor 3D

Estado: implementado (2026-12-10). Complementa `04-spec-rutas.md` (rutas en 2D) y
`35-plano-3d.md` (maqueta 3D) sin sustituirlos.

> Nota (2026-12-29): el reproductor vigente para las rutas como sesiones de
> actividad se describe en la sección final
> **[Reproductor de sesiones de actividad (2026-12-29)](#reproductor-de-sesiones-de-actividad-2026-12-29)**;
> el monigote ya no lleva avatar en la cabeza.

## Objetivo

1. Dibujar **trayectos** (por dónde pasa una persona por el local) sobre la maqueta 3D,
   no solo en el croquis 2D.
2. Reproducir la ruta de una persona con un **monigote 3D** que sigue el trayecto real,
   en base a las cámaras y líneas que ha cruzado, en orden cronológico.

Decisiones de producto:

- Los senderos 2D existentes se **migran** a metros con vista previa y se pueden borrar
  sin perder el dibujo 2D.
- Los cruces de línea **complementan** a las estancias (no las sustituyen).
- Monigote **sencillo** (cápsulas) con la cara del avatar en la cabeza.
- El editor **2D de El Yunque sigue editable** junto al 3D; ambos comparten datos.

## Piezas

| Pieza | Ruta | Qué hace |
|---|---|---|
| Geometría pura | `libs/trayectos_geo.php` | Afinidad croquis↔mundo, lienzo↔croquis, punto en polígono. |
| Datos + migración | `libs/trayectos.php` | Nodos y grafo en metros, migración preview/aplicar/borrar, tramo métrico. |
| Ruta 3D | `libs/rutas3d.php` | Adjunta `ruta3d` a la ruta 2D: eventos (estancias+cruces) y camino denso con tiempos. |
| Endpoint trayectos | `admin/pages/config/plano3d/trayectos_ajax.php` | listar, migrar_*, guardar, borrar, invertir, renombrar, cobertura. |
| Visor 3D | `admin/pages/config/plano3d/viewer.js` | Capa de trayectos + nodos + editor (unir nodos, mover/borrar puntos). |
| Reproductor 3D | `admin/pages/config/plano3d/reproductor_ruta.js` + `ruta_tiempo.js` | Monigote + estela; interpolación temporal pura. |
| UI Disposición | `admin/pages/config/tabs/tab_plano.php` | Bloque «Trayectos (3D)»: ver, dibujar, migrar, cobertura, lista. |
| Player Caminos | `admin/pages/rutas/{list,javascript}.php` | Conmutador 2D/3D; el 3D reutiliza play/velocidad/scrub del 2D. |
| Migración SQL | `sql/2026-12-10-trayectos-3d.sql` | Columnas métricas (idempotente). |

## Coordenadas

Tres sistemas, con conversión en `trayectos_geo.php`:

- **Lienzo 2D**: píxeles 750×562 (`camaras.x/y`, `lineas_plano`, `senderos_puntos.x/y`).
- **Croquis**: píxeles reales (`maqueta.plano2d.ancho/alto`, `cam.plano_px`).
- **Mundo**: metros de la maqueta (`x` derecha, `z` abajo).

La afinidad croquis→mundo (6 parámetros) se ajusta por mínimos cuadrados con los pares
`plano_px ↔ (x,z)` de las cámaras, igual que el motor Python (`plano3d_geometry.py`).

## Datos (columnas añadidas, aditivas)

- `senderos_puntos`: `x_m`, `z_m`, `planta_id`.
- `senderos`: `origen` (`manual|migrado_2d|manual_3d`), `lote_migracion`, `longitud_m`,
  `planta_ini`, `planta_fin`, índice `idx_senderos_lote`.

Las columnas en píxeles se conservan; al guardar en 3D se rellenan también las de px
(conversión inversa) para que 2D y 3D vean lo mismo.

## Migración 2D → metros

1. `migrar_preview`: calcula la conversión y lista avisos (puntos fuera de contorno,
   longitudes sospechosas). **No escribe nada.**
2. `migrar_aplicar`: escribe `x_m/z_m/planta_id`, marca `origen=migrado_2d` con un
   `lote_migracion`.
3. `migrar_borrar`: limpia las columnas métricas y devuelve `origen=manual`. **Nunca
   borra** el sendero ni sus puntos en píxeles: el dibujo 2D se conserva.

## Ruta 3D (complemento de la 2D)

`rutas3d_adjuntar()` añade `ruta3d` al resultado de `obtener_ruta()`:

- **Eventos**: estancias (cámaras) + cruces de línea fiables
  (`identificado_auto|manual`), ordenados por tiempo. Un cruce dentro de una estancia de
  su misma cámara (±30 s) se **fusiona** (refinamiento, no paso nuevo).
- **Camino**: entre cada par de eventos sigue el grafo métrico (`trayectos_tramo_metros`).
  Sin camino → recta marcada y contador `sin_trazar`.
- **Tiempos**: reparto por distancia acumulada entre los tiempos de los eventos.
- **Cotas**: interpoladas a lo largo del sendero (escaleras: 0→cota alta de forma continua).

El contrato 2D (`puntos`, `segmentos`) no cambia; `ruta3d` es un campo nuevo. Si no hay
maqueta, `ruta3d = null` y el reproductor 2D sigue igual.

## Reproductor 3D

- `posicionEnRuta(camino, t)` (en `ruta_tiempo.js`) es pura y testeable.
- `crearReproductorRuta(visor)` monta un monigote (cuerpo/brazos/piernas con cápsulas,
  cabeza con textura del avatar) y una estela del trayecto. Se acopla al `visor.raiz`.
- En `?page=rutas` un conmutador **2D/3D**; en 3D el bucle `PlayerRender` del 2D empuja
  `Player.tReal` al reproductor 3D, así play/velocidad/scrub/«jornada en X min» se
  reutilizan sin duplicar lógica.
- Ventaja: `reset` de la maqueta en `admin/pages/rutas/acciones_ajax.php?a=5` (maqueta del
  local de la sesión).

## Editor de trayectos (pestaña Disposición)

- Botón «🛤️ Trayectos» en la barra del visor y bloque lateral «Trayectos (3D)».
- «✏️ Dibujar trayecto»: vista cenital; clic en dos nodos (cámaras o líneas) → crea el
  sendero.
- Lista de trayectos: editar puntos (arrastrar), insertar punto (＋), invertir (⇄),
  borrar (🗑).
- Migración: Previsualizar / Aplicar / Borrar migrados.
- Aviso de cobertura: pares de nodos sin camino y nodos aislados.

## Tests

- `tests/trayectos_geo_test.php` — afinidad, inversa, lienzo↔croquis, punto en polígono,
  tramo métrico (16 casos, sin BD).
- `tests/rutas3d_test.php` — densificación, tiempos, escaleras, sin_trazar (10 casos).
- `tests/trayectos_migracion_test.php` — preview/aplicar/borrar sobre local aislado
  (999999) con maqueta temporal; no toca datos reales (13 casos).
- `tests/js/reproductor_ruta.test.mjs` — interpolación temporal (9 casos).

## Operación

- Aplicar la migración (idempotente) en cada BD:
  `mysql -uroot reconocimientofacial < sql/2026-12-10-trayectos-3d.sql`
  (en `ojos`: `reconocimientofacial_ojos`). `deploy_prod.sh` y `deploy_ojos.sh` la
  aplican solos al detectar el fichero nuevo.
- Borrar la migración desde la UI no afecta al dibujo 2D.

---

## Reproductor de sesiones de actividad (2026-12-29)

Nueva versión del reproductor 3D para **rutas = sesiones de actividad**
(spec `04-spec-rutas.md` vigente). Sustituye, para el reproductor 3D, la
decision de "cara del avatar en la cabeza" de la seccion anterior: ahora el
monigote es **totalmente negro** y sin avatar.

### Datos: `rutas3d_desde_eventos()`

`libs/rutas3d.php` incorpora `rutas3d_desde_eventos($local_id, $eventos)` que
construye el `ruta3d` directamente desde los eventos ya normalizados de la
sesión (sin depender de la ruta 2D de `libs/rutas.php`):

- **Estancias** → dos marcas temporales (`inicio` y `fin`) en el nodo de su
  cámara, para que el monigote permanezca parado durante toda la parada.
- **Cruces** → una marca instantánea en el nodo de su línea (si existe). Los
  cruces anidados dentro de una estancia y los cruces sin nodo no crean
  movimiento.
- **Camino**: `rutas3d_densificar()` reutiliza el grafo métrico y las cotas; si
  no hay camino dibujado entre dos nodos, se traza una recta con contador
  `sin_trazar`.
- Orden estable `(t, tipo, id)` con estancia antes que cruce.

### Reglas de animación

- Durante una estancia el monigote **queda quieto** (la fase de brazos/piernas
  se congela).
- Entre evidencias recorre el trayecto usando **todo el tiempo disponible**:
  la velocidad visual es variable según el hueco real, sin acelerar ni recortar
  la espera.
- Con eventos solapados nunca se retrocede en el tiempo.

### Vista y monigote

- El monigote 3D es una figura de cápsulas **íntegramente negra/grafito**, sin
  cara ni textura de avatar.
- **Vista 3D por defecto** si el local tiene maqueta; si no hay maqueta (o la
  ruta no tiene camino 3D), se hace **fallback a 2D** con aviso. El visor 2D
  usa la misma silueta negra sin avatar.
- Marcadores de eventos: estancias en azul (disco) y cruces en ámbar (rombo),
  etiquetados y seleccionables; los tramos `sin_trazar` se dibujan con línea
  discontinua y leyenda.

### Panel de cronología y deep-links

- Panel lateral de cronología con paradas (horario, duración, cámara), fotos
  con enlace a la captura
  (`?page=visitantes&mode=editar&id=<persona>&foto_id=<foto>#foto-<foto>`),
  cruces anidados y cruces de primer nivel.
- Al pulsar un evento se pausa y se salta a su instante; enlaces directos
  `?page=rutas&ruta_id=N`, `?page=rutas&estancia_id=N` y
  `?page=rutas&cruce_id=N` (resueltos vía `a=6`/`a=7`).

### La geometría no valida la ruta

La maqueta 3D, el grafo de trayectos y las cotas se usan **solo para dibujar e
interpolar** el movimiento. No se validan distancias ni velocidades: todos los
eventos fiables se muestran en orden y no existe «ubicación desconocida». Las
rectas discontinuas «sin trazar» son una ayuda visual, no un descarte.
