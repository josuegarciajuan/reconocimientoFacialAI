<?php
declare(strict_types=1);

/**
 * Contrato del panel para las correcciones manuales de identidad:
 * "Unir" y "Mover fotos" deben estar visibles, usar el endpoint POST con CSRF
 * y pasar por el núcleo reversible (no por el antiguo borrado directo).
 */

$root = dirname(__DIR__);
$leer = static function (string $rel) use ($root): string {
    $p = $root . '/' . $rel;
    $c = file_get_contents($p);
    if ($c === false) {
        throw new RuntimeException("No se pudo leer $rel");
    }
    return $c;
};
$exige = static function (bool $cond, string $msg): void {
    if (!$cond) {
        throw new RuntimeException($msg);
    }
    echo "OK: $msg\n";
};

$ajax = $leer('admin/pages/visitantes/acciones_ajax.php');
foreach (['candidatos', 'preview_unir', 'unir', 'mover_fotos', 'deshacer'] as $caso) {
    $exige(strpos($ajax, 'case "' . $caso . '"') !== false, "endpoint AJAX: case $caso");
}
$exige(strpos($ajax, 'rf_im_cli') !== false, 'endpoint AJAX: invoca el CLI del núcleo');
$exige(substr_count($ajax, 'rf_require_csrf();') >= 3, 'endpoint AJAX: exige CSRF en las acciones mutantes');
$exige(strpos($ajax, 'identidad_manual.py') !== false, 'endpoint AJAX: usa motor/identidad_manual.py');
$exige(strpos($ajax, 'deploy/rf_identidad.sh') !== false, 'endpoint AJAX: ejecuta por el wrapper root');
$exige(strpos($ajax, 'sudo -n') !== false, 'endpoint AJAX: usa sudo -n (regla sudoers)');
$exige(strpos($ajax, 'rf-identidad') !== false, 'endpoint AJAX: referencia la regla sudoers rf-identidad');

$wrapper = $leer('deploy/rf_identidad.sh');
$exige(strpos($wrapper, 'identidad_manual.py') !== false, 'wrapper: llama al CLI de identidad');
$exige(strpos($wrapper, '"${PROYECTO}"') !== false || strpos($wrapper, '${PROYECTO}') !== false,
    'wrapper: --ruta fija del proyecto');
$exige(strpos($wrapper, 'unir|mover|deshacer|encodings') !== false,
    'wrapper: solo permite subcomandos conocidos');
$sudoers = $leer('deploy/sudoers/rf-identidad');
$exige(strpos($sudoers, 'www-data ALL=(root) NOPASSWD:') !== false
    && strpos($sudoers, '/deploy/rf_identidad.sh') !== false,
    'sudoers: permite a www-data solo el wrapper');
$inst = $leer('deploy/install_identity_ctl.sh');
$exige(strpos($inst, '/etc/sudoers.d/rf-identidad') !== false, 'instalador: escribe la regla sudoers');
$exige(strpos($inst, 'visudo -cf') !== false, 'instalador: valida la regla antes de instalarla');
$exige(strpos($leer('deploy/deploy_prod.sh'), 'install_identity_ctl.sh') !== false,
    'deploy_prod: instala el wrapper/sudoers');
$exige(strpos($leer('deploy/ojos/deploy_ojos.sh'), 'install_identity_ctl.sh') !== false,
    'deploy_ojos: instala el wrapper/sudoers');

$acc = $leer('admin/pages/visitantes/acciones.php');
$exige(strpos($acc, 'DELETE FROM personas') === false, 'acciones.php no borra personas');
$exige(strpos($acc, 'mover_foto_db') === false, 'acciones.php sin el antiguo mover_foto_db');
$exige(strpos($acc, '$_GET["este"]') === false, 'acciones.php sin el antiguo GET este');

$dt = $leer('admin/datatables.php');
$exige(strpos($dt, 'class="rf-im-sel"') !== false, 'listado: casilla de selección por persona');
$exige(strpos($dt, 'class="rf-im-unir"') !== false, 'listado: enlace Unir por fila');
$exige(strpos($dt, 'data-label=') !== false, 'listado: datos de la persona en los controles');

$list = $leer('admin/pages/visitantes/list.php');
$exige(strpos($list, 'id="rf-im-barra"') !== false, 'listado: barra de unión de 2 seleccionadas');
$exige(strpos($list, 'RFIMUnirSeleccionadas()') !== false, 'listado: botón conectado a RFIMUnirSeleccionadas');
$exige(strpos($list, 'isset($_GET["unir"])') === false, 'listado: sin el modal antiguo por GET');
$exige(strpos($list, 'rfConfirmarUnir') === false, 'listado: sin el script antiguo de unir');

$edit = $leer('admin/pages/visitantes/edit.php');
$exige(strpos($edit, 'rf-im-unir') !== false, 'ficha: botón Unir con otra persona');
$exige(strpos($edit, 'RFIMMoverSeleccionadas(') !== false, 'ficha: mover seleccionadas usa el selector nuevo');
$exige(strpos($edit, 'RFIMMoverFoto(') !== false, 'ficha: mover una foto usa el selector nuevo');
$exige(strpos($edit, 'separar_destino') === false, 'ficha: sin el desplegable gigante antiguo');
$exige(strpos($edit, 'rfSepararSeleccionadas') === false, 'ficha: sin el envío antiguo de separar');

$js = $leer('admin/pages/visitantes/javascript.php');
$exige(strpos($js, 'identidad-manual.js') !== false, 'ficha/listado: carga identidad-manual.js');
$exige(strpos($js, 'id="rf-im-modal"') !== false, 'ficha/listado: modal compartido presente');
$exige(strpos($js, 'RF_IM') !== false, 'ficha/listado: configuración RF_IM (csrf/url)');
$exige(strpos($js, 'function mover_img') === false, 'javascript.php sin mover_img antiguo');

$iman = $leer('admin/files/identidad-manual.js');
foreach (['"unir"', '"mover_fotos"', '"deshacer"', '"candidatos"', '"preview_unir"'] as $needle) {
    // las acciones se invocan por postAction/getAction con su nombre
    $nombre = trim($needle, '"');
    $exige(strpos($iman, $nombre) !== false, "identidad-manual.js usa $nombre");
}
$exige(strpos($iman, 'rf-im-swap') !== false, 'vista previa: botón para intercambiar superviviente');
$exige(strpos($iman, 'data-rfim-accion="undo"') !== false, 'resultado: botón Deshacer');
$exige(strpos($iman, 'encodings_net') !== false && strpos($iman, 'encodings_dropped') !== false,
    'resultado de unir: informa del neto y de los encodings descartados');
$exige(strpos($leer('motor/core/manual_identity.py'), 'encodings_dropped') !== false,
    'núcleo: unir guarda encodings_dropped (podados por outliers/cap)');
$exige(strpos($leer('motor/core/manual_identity.py'), 'dst_confirmada_en') !== false,
    'núcleo: unir guarda confirmada_en del destino para deshacerlo exacto');
$exige(strpos($iman, 'win.rfAbrirModal') === false,
    'el modal no depende de window.rfAbrirModal (ui-common.js no lo exporta)');
$exige(strpos($iman, 'data-toggle') !== false && strpos($iman, 'data-target') !== false,
    'el modal se abre por el trigger Midone data-toggle/data-target');

$core = $leer('motor/core/manual_identity.py');
$exige(strpos($core, 'db.fusionar(src_id, dst_id, fuente="humano")') !== false,
    'núcleo: unir usa IdentityDB.fusionar con fuente humano');
$exige(strpos($core, 'DELETE FROM personas') === false, 'núcleo: nunca borra personas');
$exige(strpos($core, 'merge_undoable') !== false && strpos($core, 'move_by_source') === false
    && strpos($core, 'move_foto(') !== false, 'núcleo: galería por merge_undoable y provenance.move_foto');
$exige(strpos($core, 'nunca_unir') !== false, 'núcleo: restricción nunca_unir al mover fotos');
$exige(strpos($core, 'restore_person') !== false, 'núcleo: deshacer restaura la galería');
$exige(strpos($core, 'INSERT INTO personas') !== false, 'núcleo: crea la persona nueva del lote');

$cli = $leer('motor/identidad_manual.py');
foreach (['unir', 'mover', 'deshacer', 'encodings'] as $cmd) {
    $exige(strpos($cli, '"' . $cmd . '"') !== false, "CLI: subcomando $cmd");
}
$exige(strpos($cli, 'json.dumps(res') !== false, 'CLI: imprime JSON');

echo "identidad_manual_contract_test.php: OK\n";
