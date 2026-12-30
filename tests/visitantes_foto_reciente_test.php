<?php
declare(strict_types=1);

/**
 * Foto del visitante = la captura MÁS RECIENTE dentro de los filtros.
 *
 * 1. `rango_a_sql()` elige el año de la fecha sin año más cercano a «ahora»:
 *    el 2 de enero, el 30/12 del datepicker es el del año pasado; el 30 de
 *    diciembre, el 02/01 es el del año que entra.
 * 2. Contratos de código: listado, sugerencias de «Unir» y ficha usan la foto
 *    más reciente (por `captured_at`) acotada a los filtros del listado.
 */

require_once __DIR__ . '/../libs/fechas.php';

function vfr_ok(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('FALLO: ' . $msg);
    }
    echo "OK: {$msg}\n";
}

/* 1. Año más cercano en el datepicker sin año --------------------------- */
$ayer = strtotime('-2 day');
$pasado = trim(date('n/j g:i A', $ayer));
vfr_ok(
    rango_a_sql($pasado, 'X') === date('Y-m-d H:i:00', $ayer),
    'fecha de hace 2 días (cambio de año incluido) resuelve su año real: ' . $pasado
);

$manana = strtotime('+2 day');
$futuro = trim(date('n/j g:i A', $manana));
vfr_ok(
    rango_a_sql($futuro, 'X') === date('Y-m-d H:i:00', $manana),
    'fecha de dentro de 2 días (cambio de año incluido) resuelve su año real: ' . $futuro
);

vfr_ok(rango_a_sql('', 'DEFECTO') === 'DEFECTO', 'cadena vacía -> defecto');
vfr_ok(rango_a_sql('31', 'DEFECTO') === 'DEFECTO', 'cadena sin hora -> defecto');
vfr_ok(
    rango_a_sql('12/09 12:00 AM', 'DEFECTO') === sprintf('%04d-12-09 00:00:00', (int)date('Y', strtotime('12/09 00:00'))),
    'formato 12h sigue convirtiéndose a 24h'
);

/* 2. Contratos de código ------------------------------------------------ */
$root = dirname(__DIR__);
$leer = static function (string $rel) use ($root): string {
    $c = file_get_contents($root . '/' . $rel);
    if ($c === false) {
        throw new RuntimeException("No se pudo leer $rel");
    }
    return $c;
};

$fotos = $leer('libs/fotos.php');
vfr_ok(strpos($fotos, 'function foto_persona_reciente_id(') !== false, 'libs/fotos.php define foto_persona_reciente_id');
vfr_ok(strpos($fotos, 'function foto_persona_reciente_url(') !== false, 'libs/fotos.php define foto_persona_reciente_url');
vfr_ok(
    strpos($fotos, 'ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC') !== false,
    'la foto más reciente ordena por instante real de captura'
);
vfr_ok(strpos($fotos, 'e.camara_id = ?') !== false, 'la foto más reciente se acota por cámara');
vfr_ok(strpos($fotos, 'c.local_id = ?') !== false, 'la foto más reciente se acota por local');
vfr_ok(
    strpos($fotos, 'array_key_exists("desde", $src)') !== false,
    'sin campos de fecha (ficha) no hay límite: la más reciente de cualquier día'
);

$dt = $leer('admin/datatables.php');
vfr_ok(strpos($dt, 'foto_persona_primera_id(') === false, 'el listado ya no usa la primera foto');
vfr_ok(strpos($dt, '$foto_id = foto_persona_reciente_id($id, $filtros_foto)') !== false, 'el listado usa la foto más reciente');

$ajax = $leer('admin/pages/visitantes/acciones_ajax.php');
vfr_ok(substr_count($ajax, 'fotos_filtros_visitante($_GET, $local_id)') >= 2, 'sugerencias y vista previa usan los filtros del listado');
vfr_ok(strpos($ajax, 'foto_persona_url($') === false, 'sugerencias ya no usan la primera foto');

$iman = $leer('admin/files/identidad-manual.js');
vfr_ok(strpos($iman, 'function filtrosListado()') !== false, 'identidad-manual.js lee los filtros del listado');
vfr_ok(strpos($iman, 'getAction("candidatos", conFiltros(') !== false, 'las sugerencias envían los filtros');
vfr_ok(strpos($iman, 'getAction("preview_unir", conFiltros(') !== false, 'la vista previa envía los filtros');

$edit = $leer('admin/pages/visitantes/edit.php');
vfr_ok(strpos($edit, 'foto_persona_reciente_url($persona_id, ["local_id" => $local_id])') !== false, 'la foto principal de la ficha es la más reciente');

echo "visitantes_foto_reciente_test.php: OK\n";
