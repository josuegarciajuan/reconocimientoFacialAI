# Ajustes de UI y evidencia del panel (2026-12-07)

Cambio integral del panel: navegación, previews, filtros, listados, evidencia de
caras, overlay de líneas en Live y recuperación histórica. Esta spec resume el
comportamiento implementado y las operaciones asociadas.

## 1. Navegación y nombres

Orden del menú (escritorio, móvil y Anillo):

1. Panel (`?page=dash`)
2. Live (`?page=camaras`)
3. Presencias (`?page=accesos`)
4. Cruces (`?page=lineas`)
5. Personas (`?page=visitantes`)
6. Rutas (`?page=rutas`)
7. Alarmas (`?page=alarmas`)
8. Configuración (`?page=config`)
9. Ayuda (`?page=ayuda`)

- “Sin clasificar” y “Diagnóstico” ya no aparecen en el menú; sus páginas siguen
  existiendo para acceso directo.
- Las rutas internas (`?page=...`) **no** cambian: solo las etiquetas visibles.
- Los términos se centralizan en `admin/includes/terminos.php`.

## 2. Snapshots y Live

`libs/snapshots.php` es la fuente única de rutas y estado de snapshot
(`admin/fotos_camara/<id>.jpg`).

- `snapshot_info($id)` → `existe`, `mtime`, `edad`, `url`, `abs`.
- `snapshot_refrescar($id, $url)` lanza `dofoto.py` con `flock` por cámara.
- `estado_ajax.php` devuelve `mtime` (compat) y `estado`
  (`existe`/`fresco`/`edad`).
- Estados de tarjeta:
  - **Cargando**: sin snapshot y dentro de los primeros 20 s.
  - **En vivo**: snapshot con edad ≤ 30 s.
  - **Última imagen**: snapshot existente pero antiguo.
  - **Sin señal**: sin snapshot pasados los 20 s; muestra **Reintentar**.
  - **Offline**: el bridge declara el dispositivo desconectado (manda sobre el
    sondeo).
- El sondeo común (`rfRefrescarSnapshots` en `ui-common.js`) consume `estado` y
  solo recarga la imagen cuyo `mtime` cambió.
- `refrescar_ajax.php` valida el local y relanza la captura al pulsar Reintentar.

### 2.1 Overlay de líneas en el modal de Live

- El modal de cámara (`rfCamModal`) incluye un botón **Líneas** en una esquina.
- Al activarlo, consulta `pages/camaras/lineas_ajax.php?camara=<id>` y dibuja las
  líneas activas sobre un canvas superpuesto a la imagen.
- Las coordenadas de `lineas` están en el espacio `CANVAS_WIDTH × CANVAS_HEIGHT`
  (750×562); el overlay las escala por fracción al recuadro real de la imagen
  (respetando `object-fit: contain`).
- El botón arranca apagado, tiene `aria-pressed`, y el canvas no intercepta clics.
- El endpoint valida que la cámara pertenezca al local de la sesión.

## 3. Plano del local

- `PLANO_ACTIVO_URL` se carga con cache-buster `?v=<mtime>`.
- Si falta o falla, el canvas muestra un aviso visible con instrucciones.
- Recuperación desde Git sin sobrescribir:
  `bash deploy/restaurar_plano.sh <local_id>` (dry-run) y `--apply` para aplicar.
  Solo restaura el último blob del mismo `local_id`.

## 4. Filtros

`admin/files/filterbar.js` mejora progresivamente `.filter-bar`:

- filtros principales visibles; los marcados con `data-advance="1"` se agrupan en
  “Más filtros” (con `aria-expanded` y foco gestionado);
- chips de filtros activos **construidos con `textContent`** (sin reinyectar HTML
  de datos almacenados);
- “Limpiar filtros” restaura los valores iniciales y vuelve a los valores por
  defecto del servidor;
- envío con Enter y persistencia en la URL (respeta `window.buscar()` si existe);
- disposición responsiva, sin scroll horizontal.

## 5. Presencias y Personas

- **Presencias** (server-side): primera y última detección, persona + código
  interno, cámara, hasta dos miniaturas, calidad de la evidencia, vídeo,
  duración y acciones. Si la estancia sigue abierta, la última columna muestra
  **Abierta** y la duración “en curso”. **Una estancia solo está abierta si
  `fecha_fin` es NULL/vacía o fecha cero** (`estancia_abierta()` en
  `libs/fechas.php`): una detección única se guarda con `fecha_ini = fecha_fin`
  y se muestra como cerrada (1 s), no como “en curso”. En móvil las filas se convierten en
  tarjetas con etiqueta de columna (`rf-cards-mobile`).
- **Ficha de persona**: cabecera compacta (`.rf-persona-hero`) con métricas
  (presencias, cámaras, vídeos, cruces), cámara de origen por foto, auditoría y
  “Mover imagen” plegables, edición inmediata con confirmación (toast).
- Aislamiento por local: la ficha rechaza personas de otro local y todas sus
  consultas se acotan a las cámaras de la sesión.
- Rendimiento: los conteos por cámara y las fotos de todas las estancias se
  resuelven con consultas agregadas (sin N+1 por cámara/estancia).

## 6. Cara / Foto completa

- `libs/face_thumb.php` → `rf_face_thumb($foto_id, ...)` genera la miniatura con
  dos acciones.
- En escritorio aparecen con hover/foco; en táctil quedan visibles.
- “Foto completa” usa `admin/fotos_originales/<id>.jpg`; si no existe, el botón se
  sustituye por “Sin foto completa”.
- Aplicado en: Personas (listado server-side), ficha de Persona, Presencias y
  **Fichajes (server-side)**. Dashboard, Rutas y Revisión mantienen su visor
  propio cuando la imagen no procede de una fila `fotos`.

## 7. Evidencia y recuperación

- `clasificadorV2.php` registra en log cuando el frame completo no se publica.
- `tools/backfill_frames.php` recupera frames con estas fuentes, en orden:
  1. `motor/photo_evidence/<local>/<camara>/<correlation_id>.jpg`;
  2. frame compañero `motor/caras/sinclasificar/<local>/<cam>_frame/<base>.jpg`;
  3. vídeo vinculado a la estancia (`estancias.video_id`);
  4. vídeo de la misma cámara cuyo intervalo contiene la estancia, solo si es
     único (varios candidatos ⇒ `ambiguo_video`).
- Regla temporal: offset = sufijo `<segs>` del identificador del crop; si no,
  `estancia.fecha_ini - video.fecha_ini`. Se rechaza si es ambiguo.
- Garantías: no sobrescribe, valida JPEG, escritura temporal + rename atómico,
  comprueba espacio libre, idempotente y reanudable.
- Opciones: `--report`, `--dry-run`, `--apply`, `--local`, `--limit`,
  `--foto-desde`, `--foto-hasta`, `--min-free-mb`, `--log`.

## 8. Pruebas

- `tests/panel_helpers_test.php` (snapshots y face_thumb).
- `tests/panel_plan_contract_test.php` (contratos del plan: filtros seguros,
  estados Live, overlay de líneas, Fichajes, aislamiento de Persona, fuentes del
  backfill).
- `php tests/datatables_column_consistency_test.php`.
- `php tests/datatables_initialization_test.php`.

## 9. Despliegue

Desde el árbol principal:

```bash
bash deploy/ojos/deploy_all.sh
```

Recuperación operativa (por instancia, tras desplegar):

```bash
bash deploy/restaurar_plano.sh <local_id>          # dry-run
bash deploy/restaurar_plano.sh <local_id> --apply  # restaurar
php tools/backfill_frames.php --report             # cobertura
php tools/backfill_frames.php --dry-run --limit=50
php tools/backfill_frames.php --apply --limit=50
```
