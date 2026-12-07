# Ajustes de UI y evidencia del panel (2026-12-07)

Cambio integral del panel que agrupa navegación, previews, filtros, listados,
evidencia de caras y recuperación histórica. Esta spec resume el comportamiento
esperado y las operaciones asociadas.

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
- `estado_ajax.php` devuelve `mtime` (compat) y `estado` (existe/fresco/edad).
- Live muestra la última imagen disponible; si no llega ninguna, tras ~20 s pasa
  de “Cargando…” a “Sin señal”.
- El trazador de líneas y su selector usan `.jpg` (antes `.png`, inexistente) y
  muestran un mensaje dentro del canvas si no hay imagen.

## 3. Plano del local

- `PLANO_ACTIVO_URL` se carga con cache-buster `?v=<mtime>`.
- Si falta o falla, el canvas muestra un aviso visible con instrucciones.
- Recuperación desde Git sin sobrescribir:
  `bash deploy/restaurar_plano.sh <local_id>` (dry-run) y `--apply` para aplicar.
  Solo restaura el último blob del mismo `local_id`.

## 4. Filtros

`admin/files/filterbar.js` mejora progresivamente `.filter-bar`:

- filtros principales visibles; los marcados con `data-advance="1"` se agrupan en
  “Más filtros”;
- chips de filtros activos con borrado individual;
- “Limpiar filtros”;
- panel y disposición responsiva en móvil;
- conserva los ids y las funciones `buscar()` existentes.

## 5. Presencias y Personas

- Presencias incluye primera y última detección, persona, cámara, miniaturas,
  vídeo, duración y acciones.
- La ficha de persona usa una cabecera compacta (`.rf-persona-hero`) con métricas
  y muestra la cámara de origen de cada foto.
- La auditoría técnica y “Mover imagen” quedan en bloques plegables.

## 6. Cara / Foto completa

- `libs/face_thumb.php` → `rf_face_thumb($foto_id, ...)` genera la miniatura con
  dos acciones.
- En escritorio aparecen con hover/foco; en táctil quedan visibles.
- “Foto completa” usa `admin/fotos_originales/<id>.jpg`; si no existe, el botón se
  sustituye por “Sin foto completa”.
- Aplicado en Personas (listado), ficha de persona, Presencias y Fichajes.

## 7. Evidencia y recuperación

- `clasificadorV2.php` registra en log cuando el frame completo no se publica.
- `tools/backfill_frames.php` recupera frames desde
  `motor/photo_evidence/<local>/<camara>/<correlation_id>.jpg`:
  - `--report` cobertura; `--dry-run` simula; `--apply` escribe;
  - nunca sobrescribe, valida JPEG y usa rename atómico;
  - admite `--local=N` y `--limit=N`.

## 8. Pruebas

- `tests/panel_helpers_test.php` (snapshots y face_thumb).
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
