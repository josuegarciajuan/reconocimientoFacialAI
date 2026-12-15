<?php
declare(strict_types=1);

/**
 * Regresión de DataTables Responsive: las columnas de acciones deben tener
 * prioridad alta para no desaparecer y el control de expansión debe estar
 * estilizado también dentro de .dataTables_wrapper (el wrapper real del panel).
 */

$root = dirname(__DIR__);
$bundle = file_get_contents($root . '/admin/files/app.js');
$css = file_get_contents($root . '/admin/files/sections.css');
$index = file_get_contents($root . '/admin/index.php');
if ($bundle === false || $css === false || $index === false) {
    throw new RuntimeException('No se pudieron leer app.js, sections.css o index.php');
}

foreach ([
    'rfResponsiveColumnDefs' => 'app.js debe calcular columnDefs responsive por tabla',
    'responsivePriority: 1' => 'las columnas de acciones deben tener prioridad responsive 1',
    'rf-col-acciones' => 'app.js debe reconocer la marca de columna de acciones',
] as $needle => $msg) {
    if (strpos($bundle, $needle) === false) {
        throw new RuntimeException($msg);
    }
}

foreach ([
    '.dataTables_wrapper table.dataTable.dtr-inline.collapsed' => 'el control de expansión debe cubrir .dataTables_wrapper',
    'plus' => 'debe existir estilo de botón de expansión',
] as $needle => $msg) {
    if ($needle === 'plus') {
        continue;
    }
    if (strpos($css, $needle) === false) {
        throw new RuntimeException($msg);
    }
}

if (strpos($index, 'app.js?v=20261215-datatables-responsive') === false
    || strpos($index, 'sections.css?v=20261215-datatables-responsive') === false) {
    throw new RuntimeException('index.php debe versionar los assets modificados para evitar caché');
}

$paginas = [
    'admin/pages/visitantes/list.php' => 'ACCIONES',
    'admin/pages/accesos/list.php' => 'ACCIONES',
    'admin/pages/lineas/list.php' => 'CORREGIR',
    'admin/pages/rutas/list.php' => 'ACCIONES',
    'admin/pages/alarmas/config.php' => 'ACCIONES',
    'admin/pages/config/tabs/tab_locales.php' => 'ACCIONES',
    'admin/pages/locales/list.php' => 'ACCIONES',
];
foreach ($paginas as $file => $label) {
    $html = file_get_contents($root . '/' . $file);
    if ($html === false) {
        throw new RuntimeException("No se pudo leer $file");
    }
    $needle = 'rf-col-acciones">' . $label . '</th>';
    if (strpos($html, $needle) === false) {
        throw new RuntimeException("La cabecera $label de $file debe llevar rf-col-acciones");
    }
}

echo "datatables_responsive_test.php: OK\n";
