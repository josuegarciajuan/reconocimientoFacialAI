# Spec 48 — Correcciones manuales de identidad: unir y mover fotos

> Estado: implementado (2026-12-15). Sustituye en el panel a la unión heredada
> (`juntar_personas_v2.py` con `DELETE FROM personas`) y al movimiento antiguo
> de fotos (`mover_foto_db` / `separar_personas.py`). Ver también spec 13
> (proveniencia de encodings) y spec 41 (fusiones que no borran).

## Objetivo

Dar al operador dos herramientas para subsanar a mano los dos errores que
produce la clasificación de caras:

1. **Duplicados**: dos fichas que son la misma persona.
2. **Infiltradas**: fotos de otra persona en el álbum de una ficha.

Ambas se hacen desde el panel, con vista previa, confirmación, resultado visible
y botón **Deshacer** (journal reversible en el servidor).

## Diseño

### Núcleo único (`motor/core/manual_identity.py` + CLI `motor/identidad_manual.py`)

`motor/identidad_manual.py` expone 4 subcomandos y siempre imprime **una línea
JSON** en stdout (los prints de las librerías van a stderr):

```
identidad_manual.py unir     <local> <dst_id> <src_id> [--forzar]
identidad_manual.py mover    <local> <origen_id> <destino_id|0> <fotos_csv>
identidad_manual.py deshacer <local> <backup_dir_name>
identidad_manual.py encodings <local> <cod> [<cod> ...]
```

#### UNIR (`unir`)

La persona **destino (`dst`) sobrevive**; el operador elige cuál (botón ⇄ en la
vista previa). Orden de la unidad:

1. Validaciones: ambas del local de la sesión, vivas (no `fusionada`),
   distintas, con código interno. Si hay restricción `nunca_unir` entre ambas
   se exige confirmación explícita (`--forzar`).
2. Snapshot en `motor/backups/<ts>_unir_manual/` (`face_enc_v2.bak` +
   `db_snapshot.sql`) y journal.
3. Captura del estado previo: avistamientos (id, estado), estancias (ids),
   restricciones de identidad, cruces manuales, evidencia de la origen y
   fotos. Ambos snapshots de galería (`src_person`, `dst_person`).
4. **BD** con `IdentityDB.fusionar(src, dst, fuente="humano")`: mueve
   avistamientos/estancias, traslada restricciones, deja historial y marca
   `src.estado='fusionada'`, `fusionada_en=dst`. **No hay `DELETE FROM personas`.**
   También reasigna `cruces_lineas.persona_id` de la origen.
5. **Galería**: `FaceStore.merge_undoable(dst, src)` (conserva `sources`) +
   `_enrich_gallery_from_evidence` (lo que solo vivía en la evidencia entra en
   la galería con las reglas de admisión del stream).
6. **Evidencia** (ledger de identidad) re-etiquetada de src a dst.
7. **Carpetas** (`motor/caras/<local>/<cam>/<cod>` y `motor/portraits`) movidas
   y anotadas para poder devolverlas.
8. **Feedback** `label_merge(dst, src)` (par genuino para calibración).

Funciona aunque la ficha origen no tenga encodings en galería (caso típico de
los duplicados sin `face_enc_v2`): se fusiona igualmente en BD y evidencia.

#### MOVER FOTOS (`mover_fotos`)

1. Validaciones: origen vivo del local; destino vivo y distinto o `0`
   (= persona NUEVA). Todas las fotos deben pertenecer al origen.
2. **Persona nueva una sola vez por lote** (antes se creaba una por foto).
3. Snapshot (`<ts>_mover_manual`) y estado previo: fotos (estancia y
   avistamiento previos), estancias de origen (filas completas), avistamientos.
4. **BD en una transacción** (un solo script `START TRANSACTION … COMMIT`):
   - reutiliza la estancia del destino con el mismo `avistamiento_id` o la
     misma cámara con rango temporal solapado; si no hay, crea una por pase y
     comparten UNA estancia las fotos del mismo pase (slots);
   - `UPDATE fotos` (estancia destino + `avistamiento_id` enlazado);
   - reasigna el avistamiento a la persona destino (`persona_id`, `estado='asignado'`)
     y deja fila en `asignaciones_historial` (`fuente='humano'`);
   - evento en `foto_audit_events` (`event_type='move'`);
   - crea la restricción `nunca_unir` dura (origen ↔ destino, si no existía);
   - elimina las estancias de origen que quedan sin fotos.
5. **Galería** con `provenance.move_foto` por foto (proveniencia exacta
   `move_by_source`; fallback coseno/re-embed), snapshot previo de origen y
   destino.
6. **Feedback** `label_move` por embedding movido (impostor de la origen).
7. Si falla la galería se **compensa** la BD y se devuelve error (antes la BD
   quedaba movida y la galería no, en silencio).

#### DESHACER (`deshacer`)

Invierte la última operación manual pendiente de una copia de backup usando su
journal (`motor/backups/<ts>_*/journal.jsonl`):

- **Unión**: restaura estados de `personas` (`fusionada_en=NULL`), devuelve
  avistamientos y estancias a la origen, restaura cruces y restricciones por
  id, restaura la galería de ambas fichas (`restore_person`), devuelve las
  filas de evidencia y mueve de vuelta las carpetas. Añade entrada `op=undo`.
- **Movimiento**: devuelve las fotos a su estancia/avistamiento previos, borra
  las estancias creadas, reinserta las eliminadas (fila completa), restaura
  los avistamientos, retira la restricción `nunca_unir` creada y, si se creó
  una persona nueva, la marca `fusionada_en=origen` (no se borra). Restaura la
  galería de origen y destino.

Una operación solo puede deshacerse una vez (la entrada `undo` lo registra).

### Panel

- `admin/pages/visitantes/acciones_ajax.php`:
  `a=candidatos`, `a=preview_unir`, `a=unir`, `a=mover_fotos`, `a=deshacer`.
  Las tres mutantes exigen **POST + CSRF**. Ejecutan el CLI y devuelven su JSON.
- `admin/datatables.php` (listado de visitantes): casilla de selección en la
  celda de imagen y enlace **Unir** en acciones, con datos de la persona.
- `admin/pages/visitantes/list.php`: barra «Unir seleccionadas» (se activa con
  exactamente 2 marcadas). Se elimina el bloque muerto `if(false)` y el modal
  GET antiguo.
- `admin/pages/visitantes/edit.php`: botón **Unir con otra persona…** en la
  cabecera; «Mover fotos seleccionadas…» y «Mover a otra persona…» por foto,
  ambos con el selector con buscador (ya no un desplegable con todas las
  personas).
- `admin/files/identidad-manual.js` (sin jQuery): selector de persona con
  búsqueda por nombre/código y miniaturas; vista previa de unión con dos
  tarjetas (fotos, estancias, cámaras, encodings), botón ⇄ para elegir la
  superviviente, aviso de `nunca_unir`; resultado en banner con **Deshacer**
  (persiste tras recargar vía `sessionStorage`); `MutationObserver` para
  refrescar la barra cuando DataTables repinta.
- `admin/pages/visitantes/javascript.php`: renderiza el modal compartido
  `#rf-im-modal`, define `window.RF_IM` (CSRF, URL) y carga el JS.
- `admin/files/sections.css`: estilos `.rf-im-*`.

### Permisos en producción (panel como www-data)

El panel (Apache/PHP) corre como `www-data`, pero los datos que toca el núcleo
(`motor/backups`, `motor/bbdd_reconocimiento/*/face_enc_v2`,
`motor/identity_evidence`, `motor/caras`, `motor/portraits`) son de `root`.
Ejecutar `motor/identidad_manual.py` como `www-data` fallaba con `EACCES` al
crear la copia de seguridad.

Solución (mismo patrón que `rf_power.sh`):
- `deploy/rf_identidad.sh`: wrapper root con subcomando whitelisted
  (`unir|mover|deshacer|encodings`) y `--ruta` fija al proyecto (ignora
  cualquier `--ruta` del llamador).
- `deploy/sudoers/rf-identidad`: `www-data ALL=(root) NOPASSWD:` solo para ese
  wrapper.
- `deploy/install_identity_ctl.sh`: instala wrapper + regla (valida con
  `visudo -cf` en temporal y prueba el acceso de www-data con `encodings`).
- `deploy_prod.sh` y `deploy/ojos/deploy_ojos.sh` lo instalan cuando cambian
  esos ficheros o falta `/etc/sudoers.d/rf-identidad`.
- `acciones_ajax.php::rf_im_cli` usa `sudo -n deploy/rf_identidad.sh` si PHP no
  corre como root (y el wrapper directo si ya es root).

### Retirado

- `acciones.php`: handler GET `este/coneste` (borraba la persona y dejaba
  huérfanos avistamientos/evidencia), `mover_foto_db`, POST `mover` y POST
  `separar` (este último creaba una persona nueva por cada foto del lote).
- `list.php`: modal y scripts antiguos de unión.

`motor/juntar_personas_v2.py`, `motor/cambiar_foto.py` y
`motor/separar_personas.py` se conservan como CLI/documentación (spec 13) pero
el panel ya no los invoca.

## Correcciones posteriores (2026-12-15, tras revisar uniones reales)

- **Evidencia que resucitaba (`EvidenceStore._write`)**: `rf-stream` mantiene el
  ledger en memoria toda la vida del proceso; al volcar mezclaba TODO su
  `_data` con el disco, así que reinyectaba las filas que `unir` había movido
  (`_merge_evidence`) o que `deshacer` había quitado. Ahora se guarda
  `_pending` (altas desde el último volcado) y `_write` mezcla SOLO eso con el
  disco y recarga `_data` de disco. Tests:
  `test_flush_no_resucita_personas_eliminadas_por_otro_proceso`,
  `test_flush_sin_altas_recarga_memoria_desde_disco`.
- **Limpieza de restos**: `tools/reconciliar_evidencia_fusionadas.py`
  (dry-run por defecto, `--apply`) recorre la evidencia, busca códigos cuya
  fila en `personas` está `fusionada` y apunta a una viva, pasa sus pases a la
  canónica (con `_apply_cap`, tope de config) y elimina el código fusionado;
  backup del JSON en `motor/backups/<ts>_reconciliar_evidencia/`.
- **Neto real de la galería al unir**: `unir` guarda y devuelve
  `encodings_net` y `encodings_dropped` (los que `_prune` descarta por
  outliers/cap); el panel informa del neto. En las uniones revisadas el store
  descartó como outliers los encodings de la absorbida (su similitud media con
  la galería del superviviente era < 0.25), por lo que el resultado neto fue 0.
- **Destino tentativo**: `IdentityDB.fusionar(fuente="humano")` confirma el
  destino si estaba `tentativa` (`confirmada_en=NOW()`); el journal guarda
  `dst_confirmada_en` para que `deshacer` lo restaure exacto.

## Pruebas

- `motor/tests/test_manual_identity.py` (15): unión (galería, journal,
  `nunca_unir`, ficha sin galería, ya fusionada, deshacer y no doble-undo);
  planificación de estancias (por avistamiento, por cámara+solape, nueva);
  movimiento (persona nueva única, destino existente, foto ajena, mismo
  origen/destino, deshacer); validación de backup; conteo de encodings.
- `motor/tests/test_identity_db.py`: el detalle nuevo de `fusionar` no rompe
  las invariantes existentes (nada se borra; `UPDATE IGNORE` de restricciones).
- `tests/identidad_manual_contract_test.php`: contrato del panel y del núcleo.
- Suites: `pytest motor/tests` → 1687 passed, 1 skipped; tests PHP OK.
