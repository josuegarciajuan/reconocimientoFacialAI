<?php
declare(strict_types=1);

/**
 * Presencias (sección `accesos`): el filtro "Incluir presencias sin rostro"
 * debe existir, venir desmarcado por defecto y llegar al endpoint.
 */
$root = dirname(__DIR__);
$list = file_get_contents($root . '/admin/pages/accesos/list.php');
$js = file_get_contents($root . '/admin/pages/accesos/javascript.php');
$endpoint = file_get_contents($root . '/admin/datatables.php');
foreach (['list' => $list, 'javascript' => $js, 'endpoint' => $endpoint] as $n => $c) {
    if ($c === false) {
        throw new RuntimeException("No se pudo leer $n");
    }
}

if (strpos($list, 'id="sin_rostro"') === false
    || strpos($list, 'Incluir presencias sin rostro') === false) {
    throw new RuntimeException('Presencias debe mostrar el filtro "Incluir presencias sin rostro"');
}
if (strpos($list, '$sin_rostro_filtro = (isset($_GET["sin_rostro"])') === false) {
    throw new RuntimeException('Presencias debe leer el filtro sin_rostro de la URL');
}
if (strpos($js, 'sin_rostro=') === false) {
    throw new RuntimeException('buscar() de Presencias debe conservar el filtro sin_rostro');
}
if (strpos($js, 'rfReloadDataTable("accesos")') === false) {
    throw new RuntimeException('El filtro sin_rostro debe recargar la tabla de presencias');
}
if (strpos($endpoint, "\$_GET['sin_rostro']") === false
    || strpos($endpoint, "a.estado = 'sin_rostro'") === false) {
    throw new RuntimeException('El endpoint debe listar avistamientos sin_rostro');
}

echo "accesos_sin_rostro_test.php: OK\n";
