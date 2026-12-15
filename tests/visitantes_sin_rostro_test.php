<?php
declare(strict_types=1);

/**
 * Presencias sin rostro en el listado de Presencias (visitantes):
 * checkbox en los filtros (desmarcado por defecto), enviado por DataTables
 * y soportado por el endpoint server-side.
 */
$root = dirname(__DIR__);
$list = file_get_contents($root . '/admin/pages/visitantes/list.php');
$js = file_get_contents($root . '/admin/pages/visitantes/javascript.php');
$bundle = file_get_contents($root . '/admin/files/app.js');
$endpoint = file_get_contents($root . '/admin/datatables.php');

foreach (['list' => $list, 'javascript' => $js, 'app.js' => $bundle, 'endpoint' => $endpoint] as $name => $content) {
    if ($content === false) {
        throw new RuntimeException("No se pudo leer $name");
    }
}

if (strpos($list, 'id="sin_rostro"') === false || strpos($list, 'Incluir presencias sin rostro') === false) {
    throw new RuntimeException('El listado de Presencias debe ofrecer el filtro "Incluir presencias sin rostro"');
}
// Desmarcado por defecto: solo se pinta checked cuando el GET lo pide.
if (strpos($list, 'checked=\'checked\'') !== false
    && !preg_match('/id="sin_rostro"[^>]*<\?php if \(\$sin_rostro_filtro\)/', $list)) {
    throw new RuntimeException('El filtro sin_rostro debe venir desmarcado por defecto');
}
if (strpos($list, '$sin_rostro_filtro = (isset($_GET["sin_rostro"])') === false) {
    throw new RuntimeException('El listado debe leer el filtro sin_rostro de la URL');
}

if (strpos($js, 'sin_rostro=') === false) {
    throw new RuntimeException('buscar1() debe conservar el filtro sin_rostro al recargar');
}
if (strpos($bundle, "getElementById('sin_rostro')") === false) {
    throw new RuntimeException('El inicializador DataTables debe enviar sin_rostro al endpoint');
}

if (strpos($endpoint, "\$_GET['sin_rostro']") === false) {
    throw new RuntimeException('El endpoint debe soportar el parámetro sin_rostro');
}
if (strpos($endpoint, "a.estado = 'sin_rostro'") === false) {
    throw new RuntimeException('El endpoint debe listar los avistamientos con estado sin_rostro');
}

echo "visitantes_sin_rostro_test.php: OK\n";
