<?php
declare(strict_types=1);

/**
 * Texto del datepicker del panel ("M/DD/YYYY hh:mm A"):
 *   - `rango_a_datepicker()` da el formato exacto que el selector sabe releer
 *     (el widget reescribe el input al iniciarse: sin año lo interpreta como
 *     2012 y el filtro aplicado se pierde);
 *   - los listados pintan la fecha ya resuelta y con año;
 *   - el botón «Hoy» de Presencias también escribe el año.
 */

require_once __DIR__ . '/../libs/fechas.php';

function fdt_ok(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('FALLO: ' . $msg);
    }
    echo "OK: {$msg}\n";
}

fdt_ok(
    rango_a_datepicker('2026-12-30 23:59:59') === '12/30/2026 11:59 PM',
    'fecha SQL → "12/30/2026 11:59 PM"'
);
fdt_ok(
    rango_a_datepicker('2026-01-05 00:00:00') === '1/05/2026 12:00 AM',
    'mes de un dígito, medianoche = 12:00 AM'
);
fdt_ok(
    rango_a_datepicker('2025-07-04 13:05:00') === '7/04/2025 01:05 PM',
    'tarde = PM con hora de dos dígitos (formato hh del datepicker)'
);

// El texto que genera es el que el servidor vuelve a interpretar sin cambios.
foreach (['2026-12-30 23:59:59', '2026-01-05 00:00:00', '2025-07-04 13:05:00'] as $sql) {
    $txt = rango_a_datepicker($sql);
    [$d, $h] = rango_fechas_a_sql($txt, $txt, 'X', 'X', strtotime('2026-06-15 12:00:00'));
    fdt_ok(
        substr($d, 0, 10) === substr($sql, 0, 10) && substr($h, 0, 10) === substr($sql, 0, 10),
        'ida y vuelta con año explícito: ' . $txt
    );
}

$root = dirname(__DIR__);
$leer = static function (string $rel) use ($root): string {
    $c = file_get_contents($root . '/' . $rel);
    if ($c === false) {
        throw new RuntimeException("No se pudo leer $rel");
    }
    return $c;
};

fdt_ok(strpos($leer('libs/fechas.php'), 'function rango_a_datepicker(') !== false, 'existe rango_a_datepicker()');
fdt_ok(
    strpos($leer('admin/files/app.js'), "format: 'M/DD/YYYY hh:mm A'") !== false,
    'el datepicker usa el formato con año'
);

$accesos_js = $leer('admin/pages/accesos/javascript.php');
fdt_ok(
    strpos($accesos_js, 'getFullYear()') !== false
        && strpos($accesos_js, '"/"+d.getDate()+" 12:00 AM"') === false,
    'el botón «Hoy» de Presencias escribe el año'
);

foreach ([
    'admin/pages/accesos/list.php',
    'admin/pages/lineas/list.php',
    'admin/pages/fichajes/list.php',
    'admin/pages/rutas/list.php',
] as $pagina) {
    $c = $leer($pagina);
    fdt_ok(
        strpos($c, 'datepicker input border w-48') !== false,
        'campo de fecha con sitio para el año en ' . $pagina
    );
}

echo "fechas_datepicker_test.php: OK\n";
