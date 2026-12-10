<?php
declare(strict_types=1);

/*
 * plano3d_lineas_contrato_test.php — guardas estáticas de la capa de líneas 3D.
 *
 * No necesita BD ni navegador: verifica que los contratos clave (aislamiento por
 * local, endpoint, capa del visor y botón) siguen presentes. Ejecutar:
 *   php tests/plano3d_lineas_contrato_test.php   (exit 0 = OK)
 */

$root = dirname(__DIR__);

function leer(string $rel): string
{
    global $root;
    $txt = @file_get_contents($root . '/' . $rel);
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

/* --- Migración --- */
exige(is_file($root . '/sql/2026-12-09-plano3d-lineas.sql'), 'existe la migración del plano 3D de líneas');
$sql = leer('sql/2026-12-09-plano3d-lineas.sql');
exige(strpos($sql, 'plano3d_lineas') !== false, 'migración crea plano3d_lineas');
exige(strpos($sql, 'plano3d_camara_calib') !== false, 'migración crea plano3d_camara_calib');
exige(strpos($sql, 'CREATE TABLE IF NOT EXISTS') !== false, 'migración es idempotente');

/* --- Librería: aislamiento por local --- */
$lib = leer('libs/lineas3d.php');
exige(strpos($lib, 'function lineas3d_datos_local') !== false, 'existe lineas3d_datos_local');
exige(strpos($lib, 'function lineas3d_guardar_linea') !== false, 'existe lineas3d_guardar_linea');
exige(strpos($lib, 'function lineas3d_calib_guardar') !== false, 'existe lineas3d_calib_guardar');
exige(strpos($lib, 'c.local_id = ?') !== false, 'consulta de líneas acota por local');
exige(strpos($lib, 'AND c.local_id = ?') !== false, 'guardar línea valida cámara del local');

/* --- Endpoint --- */
$ajax = leer('admin/pages/config/plano3d/lineas_ajax.php');
foreach (['case "listar"', 'case "preparar"', 'case "verificar"', 'case "guardar"', 'case "recalibrar"'] as $caso) {
    exige(strpos($ajax, $caso) !== false, "endpoint implementa $caso");
}
exige(strpos($ajax, 'local_id = ?') !== false, 'endpoint acota por local');
exige(strpos($ajax, '$_SESSION["local_id"]') !== false, 'endpoint usa el local de la sesión');
exige(strpos($ajax, 'plano3d_frame_verify.py') !== false, 'endpoint llama a la verificación visual');
exige(strpos($ajax, 'case "calibrar_camara"') !== false, 'endpoint implementa calibración asistida');
exige(strpos($ajax, 'algoritmo_version') !== false, 'endpoint versiona el algoritmo');

/* --- Visor: color negro, etiquetas limpias, gestión de puntos --- */
$visorTxt = leer('admin/pages/config/plano3d/viewer.js');
exige(strpos($visorTxt, '0x000000') !== false, 'la línea se dibuja en negro');
exige(strpos($visorTxt, 'eliminarLineaGroup') !== false, 'el visor retira etiquetas DOM al limpiar');
exige(strpos($visorTxt, 'puntosDeLinea') !== false, 'el visor soporta polilíneas');
$css = leer('admin/files/sections.css');
exige(strpos($css, '.p3d-linea-label') !== false && strpos($css, 'background: rgba(0, 0, 0') !== false,
    'la etiqueta de línea es negra');

/* --- Visor --- */
$viewer = leer('admin/pages/config/plano3d/viewer.js');
foreach (['fijarLineas', 'mostrarLineas', 'actualizarEstadoLinea', 'editarLinea', 'lineaEnEdicion'] as $m) {
    exige(strpos($viewer, $m) !== false, "visor expone $m");
}
exige(strpos($viewer, 'montarLineaVisual') !== false, 'visor dibuja la línea (suelo + cortina)');

/* --- Pestaña Plano --- */
$tab = leer('admin/pages/config/tabs/tab_plano.php');
exige(strpos($tab, 'plano3dLineasBtn') !== false, 'pestaña tiene el botón de líneas');
exige(strpos($tab, 'Plano3DUI.toggleLineas') !== false, 'botón alterna ver/ocultar');
exige(strpos($tab, 'lineas_ajax.php') !== false, 'pestaña consume el endpoint de líneas');

/* --- Python: módulos y tests --- */
exige(is_file($root . '/motor/core/plano3d_geometry.py'), 'existe la geometría del plano 3D');
exige(is_file($root . '/motor/core/plano3d_frame_verify.py'), 'existe la verificación de encuadre');
exige(is_file($root . '/motor/tests/test_plano3d_geometry.py'), 'existe el test de geometría');
exige(is_file($root . '/motor/tests/test_plano3d_frame_verify.py'), 'existe el test de verificación');
$geo = leer('motor/core/plano3d_geometry.py');
exige(strpos($geo, 'ALGORITMO_VERSION') !== false, 'geometría versionada');
exige(strpos($geo, 'calibrar_homografia') !== false, 'geometría resuelve homografía');
exige(strpos($geo, 'cam_mount_height') !== false, 'geometría usa cota+alto');

/* --- v3: lentes, aspecto real y encaje a muros/puertas --- */
exige(is_file($root . '/motor/core/plano3d_lente.py'), 'existe el modelo de lente (plano3d_lente.py)');
$lente = leer('motor/core/plano3d_lente.py');
foreach (['rectilinea', 'gran_angular', 'ojo_de_pez', 'equisolida'] as $tip) {
    exige(strpos($lente, $tip) !== false, "el modelo de lente soporta $tip");
}
exige(strpos($lente, 'def pixel_a_angulos') !== false, 'la lente convierte píxel -> ángulos');
exige(strpos($lente, 'def angulos_a_pixel') !== false, 'la lente implementa la inversa');
exige(strpos($geo, 'def encajar_a_geometria') !== false, 'geometría encaja a muros/puertas (capa C)');
exige(strpos($geo, 'def segmentos_de_planta') !== false, 'geometría indexa muros y vanos');
exige(strpos($geo, 'plano3d_lente') !== false, 'geometría usa el modelo de lente');
exige(is_file($root . '/motor/tests/test_plano3d_lente.py'), 'existe el test de lentes');
$geoLib = leer('libs/lineas3d_geo.php');
exige(strpos($geoLib, 'l3d_aspecto_camara') !== false, 'la capa php usa el aspecto real del fotograma');
exige(strpos($geoLib, 'l3d_snap_opciones') !== false, 'la capa php permite ajustar o desactivar el encaje');
exige(strpos($lib, '"lente"') !== false, 'la maqueta aporta el tipo de lente por cámara');

/* --- v3: autoubicación de cámaras --- */
exige(is_file($root . '/sql/2026-12-10-plano3d-autocalib.sql'), 'existe la migración de autoubicación');
$sqlAuto = leer('sql/2026-12-10-plano3d-autocalib.sql');
foreach (['plano3d_autocalib', 'plano3d_ajustes', 'lente', 'residuo_px', 'pose_auto'] as $t) {
    exige(strpos($sqlAuto, $t) !== false, "migración de autoubicación incluye $t");
}
exige(is_file($root . '/motor/core/plano3d_autocalib.py'), 'existe el módulo de autoubicación');
exige(is_file($root . '/motor/core/plano3d_pose.py'), 'existe el módulo de pose de cámara');
exige(is_file($root . '/motor/core/plano3d_wireframe.py'), 'existe el alambre de la maqueta');
exige(is_file($root . '/motor/capturar_frames.py'), 'existe la captura de fotogramas');
$libAuto = leer('libs/lineas3d.php');
foreach (['lineas3d_autocalib_crear', 'lineas3d_autocalib_listar', 'lineas3d_autocalib_obtener',
          'lineas3d_autocalib_marcar', 'lineas3d_ajustes', 'lineas3d_lineas_snapshot'] as $fn) {
    exige(strpos($libAuto, 'function ' . $fn) !== false, "librería expone $fn");
}
foreach (['l3da_analizar', 'l3da_aplicar', 'l3da_revertir', 'l3da_lanzar', 'l3da_apto_auto'] as $fn) {
    exige(strpos($geoLib, 'function ' . $fn) !== false, "capa de autoubicación expone $fn");
}
foreach (['autocalib_lanzar', 'autocalib_estado', 'autocalib_aplicar', 'autocalib_descartar',
          'autocalib_revertir', 'autocalib_ajustes', 'autocalib_img', 'autocalib_cancelar'] as $caso) {
    exige(strpos($ajax, 'case "' . $caso . '"') !== false, "endpoint implementa $caso");
}
exige(is_file($root . '/admin/pages/config/plano3d/autocalib_run.php'), 'existe el ejecutor en segundo plano');
exige(strpos(leer('admin/pages/config/plano3d/autocalib_run.php'), 'flock') !== false,
    'el ejecutor usa lock (un trabajo por local)');
$tabAuto = leer('admin/pages/config/tabs/tab_plano.php');
exige(strpos($tabAuto, 'plano3dAutoLista') !== false, 'la pestaña Plano tiene el panel de autoubicación');
exige(strpos($tabAuto, 'autocalib_lanzar') !== false, 'la pestaña lanza la autoubicación');
foreach (['UI.autoAplicar', 'UI.autoDescartar', 'UI.autoRevertir', 'UI.autoCambiarModo'] as $fn) {
    exige(strpos($tabAuto, $fn) !== false, "la pestaña expone $fn");
}
exige(strpos($tabAuto, 'aria-live') !== false, 'el progreso se anuncia a lectores de pantalla');

/* --- Calibración manual contra el 3D --- */
exige(is_file($root . '/sql/2026-12-11-plano3d-calib-puntos.sql'), 'existe la migración de pares de calibración');
exige(strpos(leer('sql/2026-12-11-plano3d-calib-puntos.sql'), 'puntos') !== false,
    'la migración de pares añade la columna puntos');
foreach (['case "frame"', 'case "calibrar_vista_previa"', 'case "calibrar_sugerir"',
          'case "calibrar_resolver"'] as $caso) {
    exige(strpos($ajax, $caso) !== false, "endpoint implementa $caso");
}
exige(strpos($geoLib, 'function l3da_frame_para_calibrar') !== false,
    'la capa php sirve un fotograma para calibrar');
exige(strpos($geoLib, 'X-Frame-Origen') === false && strpos($ajax, 'X-Frame-Origen') !== false,
    'el endpoint informa del origen del fotograma');
exige(strpos($ajax, 'filesize($ruta)') !== false, 'el fotograma se sirve como JPEG');
exige(is_file($root . '/motor/core/plano3d_puntos.py'), 'existe el ajuste de pose por puntos');
exige(is_file($root . '/motor/tests/test_plano3d_puntos.py'), 'existe el test del ajuste por puntos');
exige(is_file($root . '/admin/pages/config/plano3d/snap.js'), 'existe el imán de puntos (snap.js)');
exige(is_file($root . '/admin/pages/config/plano3d/calibrar.js'), 'existe el calibrador 3D (calibrar.js)');
exige(is_file($root . '/tests/js/plano3d_snap.test.mjs'), 'existe el test del imán');
$snapJs = leer('admin/pages/config/plano3d/snap.js');
exige(strpos($snapJs, 'export function candidatosDePlanta') !== false, 'el imán expone candidatosDePlanta');
exige(strpos($snapJs, 'export function pinchar') !== false, 'el imán expone pinchar');
$calJs = leer('admin/pages/config/plano3d/calibrar.js');
foreach (['calibrar_vista_previa', 'calibrar_sugerir', 'calibrar_resolver', "a=frame"] as $t) {
    exige(strpos($calJs, $t) !== false, "el calibrador usa $t");
}
exige(strpos($calJs, 'aria-live') !== false, 'el calibrador anuncia el paso a lectores de pantalla');
exige(strpos($calJs, 'descartado') !== false, 'el calibrador permite descartar puntos');
$viewerJs = leer('admin/pages/config/plano3d/viewer.js');
foreach (['iniciarMarcado', 'ponerPin', 'quitarPines', 'mostrarFantasma', 'finalizarMarcado'] as $fn) {
    exige(strpos($viewerJs, $fn) !== false, "el visor expone $fn");
}
exige(strpos($tabAuto, 'calibradorDe') !== false, 'la pestaña usa el calibrador 3D');
exige(strpos($tabAuto, 'plano3dCalib') !== false, 'la pestaña tiene el contenedor del calibrador');
exige(strpos($tabAuto, 'calibPlanCanvas') === false, 'el canvas del plano 2D ya no se usa para calibrar');

/* --- Migración v2 --- */
exige(is_file($root . '/sql/2026-12-09-plano3d-lineas-v2.sql'), 'existe la migración v2');
exige(strpos(leer('sql/2026-12-09-plano3d-lineas-v2.sql'), 'homografia') !== false, 'migración v2 añade homografía');

echo "plano3d_lineas_contrato_test.php: OK\n";
