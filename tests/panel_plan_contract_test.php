<?php
declare(strict_types=1);

/*
 * panel_plan_contract_test.php — guardas de regresión del plan de ajustes.
 *
 * No necesita BD ni navegador: verifica que los contratos clave siguen
 * presentes en los ficheros, para que una edición futura no los elimine en
 * silencio.
 */

$root = dirname(__DIR__);

function leer(string $rel): string
{
    global $root;
    $txt = file_get_contents($root . '/' . $rel);
    if ($txt === false) {
        throw new RuntimeException('No se pudo leer ' . $rel);
    }
    return $txt;
}

function exige(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('CONTRATO ROTO: ' . $msg);
    }
    echo "OK: $msg\n";
}

/* --- Filtros: seguro ante XSS, persiste URL y envía con Enter --- */
$fb = leer('admin/files/filterbar.js');
exige(strpos($fb, 'textContent') !== false, 'filterbar usa textContent');
exige(strpos($fb, 'chip.innerHTML') === false, 'filterbar no reinyecta HTML con datos');
exige(strpos($fb, 'searchParams') !== false, 'filterbar persiste filtros en la URL');
exige(strpos($fb, 'ev.key === "Enter"') !== false, 'filterbar aplica con Enter');
exige(strpos($fb, 'aria-expanded') !== false, 'filterbar gestiona aria-expanded');
exige(strpos($fb, 'el.value = el.dataset.rfInit') !== false, 'Limpiar restaura valores iniciales');

/* --- Live: estados explícitos, reintento y overlay de líneas --- */
$live = leer('admin/pages/camaras/list.php');
exige(strpos($live, 'data-cam-status') !== false, 'tarjetas Live exponen data-cam-status');
exige(strpos($live, 'data-bridge-offline') !== false, 'tarjetas Live conservan estado OFFLINE del bridge');
exige(strpos($live, 'CARGANDO') !== false, 'estado Cargando presente');

$ui = leer('admin/files/ui-common.js');
exige(strpos($ui, 'ÚLTIMA IMAGEN') !== false, 'estado Última imagen presente');
exige(strpos($ui, 'SIN SEÑAL') !== false, 'estado Sin señal presente');
exige(strpos($ui, 'refrescar_ajax.php') !== false, 'botón Reintentar conectado');
exige(strpos($ui, 'lineas_ajax.php') !== false, 'overlay consulta las líneas de la cámara');
exige(strpos($ui, 'rfLiveDibujar') !== false, 'overlay dibuja las líneas en el modal');
exige(strpos($ui, 'live-modal__lines-toggle') !== false, 'botón de esquina para activar líneas');

$lineasAjax = leer('admin/pages/camaras/lineas_ajax.php');
exige(strpos($lineasAjax, 'c.local_id = ?') !== false || strpos($lineasAjax, 'local_id = ?') !== false, 'endpoint de líneas valida el local');
exige(strpos($lineasAjax, 'CANVAS_WIDTH') !== false, 'endpoint devuelve referencia de coordenadas');

/* --- Fichajes server-side con Cara / Foto completa --- */
$dt = leer('admin/datatables.php');
exige(strpos($dt, "if (\$table === 'fichajes')") !== false || strpos($dt, "if (\$table === 'fichajes')") !== false, 'rama fichajes presente');
exige(strpos($dt, 'foto_estancia_primera_id') !== false, 'fichajes resuelve foto de entrada/salida');
exige(strpos($dt, 'rf_face_thumb') !== false, 'fichajes pinta Cara / Foto completa');

/* --- Ficha Persona: aislamiento por local y sin N+1 --- */
$edit = leer('admin/pages/visitantes/edit.php');
exige(strpos($edit, '$persona["local_id"]') !== false, 'ficha valida el local de la persona');
exige(strpos($edit, 'c.local_id = ?') !== false, 'ficha acota consultas al local');
exige(strpos($edit, 'WHERE e.persona_id = ? AND c.local_id = ?') !== false, 'estancias acotadas al local');
exige(strpos($edit, 'fotos_persona_ordenadas') !== false, 'fotos se cargan en una sola consulta');
exige(strpos($edit, 'ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC') !== false, 'ficha ordena caras de más reciente a más antigua');

/* --- Backfill: las cuatro fuentes prometidas --- */
$bf = leer('tools/backfill_frames.php');
exige(strpos($bf, 'photo_evidence') !== false, 'backfill fuente 1: evidencia pendiente');
exige(strpos($bf, '_frame') !== false, 'backfill fuente 2: frame compañero');
exige(strpos($bf, 'video_id') !== false, 'backfill fuente 3: vídeo de la estancia');
exige(strpos($bf, 'video_intervalo') !== false, 'backfill fuente 4: vídeo por intervalo');
exige(strpos($bf, 'ambiguo_video') !== false, 'backfill rechaza vídeo ambiguo');
exige(strpos($bf, '--foto-desde') !== false, 'backfill admite rango de fotos');
exige(strpos($bf, 'min_free_mb') !== false, 'backfill comprueba espacio libre');

/* --- Plano: el fondo no se borra al pintar cámaras/líneas --- */
$cfgJs = leer('admin/pages/config/javascript.php');
$pintar = substr($cfgJs, strpos($cfgJs, 'function YunquePintarBase'), 700);
exige(strpos($pintar, 'clearRect') === false, 'YunquePintarBase no borra la imagen del plano');

/* --- Snapshots: directorio runtime y error visible --- */
$snap = leer('libs/snapshots.php');
exige(strpos($snap, 'function snapshot_asegurar_dir') !== false, 'snapshots asegura el directorio');
exige(strpos($snap, 'is_writable') !== false, 'snapshots comprueba escritura');
exige(strpos($snap, 'dofoto.log') !== false, 'snapshots registra fallos de dofoto');
$dofoto = leer('motor/dofoto.py');
exige(strpos($dofoto, 'os.makedirs') !== false, 'dofoto crea el directorio si falta');

/* --- Subida de plano: absoluta, atómica y sin borrar antes --- */
$acc = leer('admin/pages/config/acciones.php');
exige(strpos($acc, 'plano_dir()') !== false, 'subida de plano usa ruta absoluta');
exige(strpos($acc, 'move_uploaded_file') !== false, 'subida valida el fichero subido');
exige(strpos($acc, '.tmp.') !== false || strpos($acc, '.tmp') !== false, 'subida usa temporal');
exige(strpos($acc, 'err=') !== false, 'subida informa del error');

/* --- Deploy crea el directorio de snapshots --- */
exige(strpos(leer('deploy/deploy_prod.sh'), 'admin/fotos_camara') !== false, 'deploy_prod crea fotos_camara');
exige(strpos(leer('deploy/ojos/deploy_ojos.sh'), 'admin/fotos_camara') !== false, 'deploy_ojos crea fotos_camara');

/* --- Snapshots en segundo plano y reintento en el trazador --- */
exige(is_file($root . '/tools/snapshots_refresh.php'), 'existe el refrescador de snapshots');
$ref = leer('tools/snapshots_refresh.php');
exige(strpos($ref, 'LOCK_EX') !== false, 'refrescador no solapa ejecuciones');
exige(strpos($ref, 'timeout') !== false, 'refrescador limita cada cámara');
exige(is_file($root . '/deploy/systemd/rf-snapshots.service'), 'unit rf-snapshots.service');
exige(is_file($root . '/deploy/systemd/rf-snapshots.timer'), 'timer rf-snapshots.timer');
$inst = leer('deploy/install_services.sh');
exige(strpos($inst, 'rf-snapshots') !== false, 'install_services instala rf-snapshots');
exige(strpos($inst, 'admin/fotos_camara') !== false, 'install_services crea fotos_camara');

$tabLineas = leer('admin/pages/config/tabs/tab_lineas.php');
exige(strpos($tabLineas, 'snapshot_info') !== false, 'trazador usa snapshot_info');
exige(strpos($tabLineas, 'rfForgeThumbRetry') !== false, 'trazador reintenta miniaturas');
exige(strpos(leer('admin/pages/config/javascript.php'), 'function rfForgeThumbRetry') !== false, 'existe rfForgeThumbRetry');

echo "panel_plan_contract_test.php: OK\n";
