<?php
declare(strict_types=1);

/**
 * Sección "Caras sin identificar" de Visitantes: solo caras de verdad.
 *
 * Antes el filtro era `n_caras > 0` y el sidecar escribía `n_caras: 1` fijo,
 * así que la sección listaba presencias de cuerpo sin cara (`evt:`) y caras
 * diminutas. Debe excluir las presencias sin cara y exigir un lado mínimo,
 * además de mostrar el total (el LIMIT 60 se quedaba en ~6 minutos).
 */
$root = dirname(__DIR__);
$list = file_get_contents($root . '/admin/pages/visitantes/list.php');
if ($list === false) {
    throw new RuntimeException('No se pudo leer visitantes/list.php');
}

foreach ([
    "a.clave NOT LIKE '%:evt:%'" => 'la sección no debe listar presencias sin cara (evt:)',
    'a.mejor_lado_px >= ?' => 'la sección debe exigir un lado mínimo de cara',
    'a.n_caras > 0' => 'la sección debe exigir n_caras > 0 (cara detectada)',
] as $needle => $msg) {
    if (strpos($list, $needle) === false) {
        throw new RuntimeException($msg . ' (falta: ' . $needle . ')');
    }
}

if (strpos($list, '$si_total') === false || strpos($list, 'COUNT(*)') === false) {
    throw new RuntimeException('La sección debe contar el total (no solo LIMIT 60)');
}
if (strpos($list, 'Las presencias sin cara no salen aquí') === false) {
    throw new RuntimeException('El texto debe aclarar que las presencias sin cara no se listan');
}

echo "visitantes_caras_sin_identificar_test.php: OK\n";
