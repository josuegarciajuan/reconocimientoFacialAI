<?php
declare(strict_types=1);

/**
 * Foto del visitante = la captura MÁS RECIENTE dentro de los filtros, y
 * resolución del rango de fechas del datepicker (sin año) en el cambio de año.
 *
 * 1. Comportamiento de `rango_fechas_a_sql()` con un «ahora» fijo:
 *    - nunca salta meses al futuro: «1/1 → 12/30» el 30/12 es del año en curso;
 *    - un rango que cruza el año («12/30 → 1/2») se resuelve a caballo entre
 *      diciembre del año anterior y enero del siguiente;
 *    - los extremos vacíos usan el defecto (hoy).
 * 2. Contratos de código: listado, sugerencias de «Unir» y ficha usan la foto
 *    más reciente (por `captured_at`) acotada a los filtros del listado; el
 *    listado no rellena con fotos de fuera del filtro; el respaldo de las
 *    sugerencias no sale del local.
 */

require_once __DIR__ . '/../libs/fechas.php';

function vfr_ok(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('FALLO: ' . $msg);
    }
    echo "OK: {$msg}\n";
}

/* 1. Comportamiento de fechas ------------------------------------------ */
$rango = static fn(string $d, string $h, string $def_d, string $def_h, string $ahora): array
    => rango_fechas_a_sql($d, $h, $def_d, $def_h, strtotime($ahora));

$def_d = '2026-12-30 00:00:00';
$def_h = '2026-12-30 23:59:59';

vfr_ok(
    $rango('1/1 12:00 AM', '12/30 11:59 PM', $def_d, $def_h, '2026-12-30 12:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:00'],
    'el 30/12, «1/1 → 12/30» es del año en curso (no salta a 2027)'
);
vfr_ok(
    $rango('7/1 12:00 AM', '7/10 11:59 PM', $def_d, $def_h, '2026-12-30 12:00:00')
        === ['2026-07-01 00:00:00', '2026-07-10 23:59:00'],
    'el 30/12, «7/1 → 7/10» es del verano de 2026'
);
vfr_ok(
    $rango('12/30 12:00 AM', '1/2 11:59 PM', $def_d, $def_h, '2027-01-02 09:00:00')
        === ['2026-12-30 00:00:00', '2027-01-02 23:59:00'],
    'el 2 de enero, «12/30 → 1/2» empieza el 30/12 del año pasado'
);
vfr_ok(
    $rango('12/30 12:00 AM', '1/2 11:59 PM', $def_d, $def_h, '2026-12-30 12:00:00')
        === ['2026-12-30 00:00:00', '2027-01-02 23:59:00'],
    'el 30 de diciembre, «12/30 → 1/2» termina el 2/1 del año que entra'
);
vfr_ok(
    $rango('1/1 12:00 AM', '12/30 11:59 PM', $def_d, $def_h, '2027-01-02 09:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:00'],
    'el 2 de enero, «1/1 → 12/30» es el año pasado completo'
);
vfr_ok(
    $rango('1/1 12:00 AM', '', '2027-01-02 00:00:00', '2027-01-02 23:59:59', '2027-01-02 09:00:00')
        === ['2027-01-01 00:00:00', '2027-01-02 23:59:59'],
    'solo «desde 1/1» el 2 de enero: ayer (año actual) hasta hoy (defecto)'
);
vfr_ok(
    $rango('1/1 12:00 AM', '', '2026-12-30 00:00:00', '2026-12-30 23:59:59', '2026-12-30 12:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:59'],
    'solo «desde 1/1» el 30 de diciembre: el 1 de enero de este año, no del que entra'
);
vfr_ok(
    $rango('', '', $def_d, $def_h, '2026-12-30 12:00:00') === [$def_d, $def_h],
    'vacío → defecto'
);
vfr_ok(
    preg_match('/^\d{4}-12-09 00:00:00$/', rango_a_sql('12/09 12:00 AM', 'X')) === 1,
    'formato 12h sigue convirtiéndose a 24h (AM = 00:00)'
);
vfr_ok(rango_a_sql('', 'DEFECTO') === 'DEFECTO', 'cadena vacía → defecto');
vfr_ok(rango_a_sql('31', 'DEFECTO') === 'DEFECTO', 'cadena sin hora → defecto');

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
    strpos($fotos, '$respaldo_filtros["local_id"]') !== false
        && strpos($fotos, 'foto_persona_reciente_id_filtrada($persona_id, [])') === false,
    'el respaldo sin filtros sigue acotado al local'
);
vfr_ok(
    strpos($fotos, 'array_key_exists("desde", $src)') !== false,
    'sin campos de fecha (ficha) no hay límite: la más reciente de cualquier día'
);

$dt = $leer('admin/datatables.php');
vfr_ok(strpos($dt, 'foto_persona_primera_id(') === false, 'el listado ya no usa la primera foto');
vfr_ok(
    strpos($dt, '$foto_id = foto_persona_reciente_id($id, $filtros_foto, false)') !== false,
    'el listado no rellena con una foto de fuera del filtro'
);
vfr_ok(substr_count($dt, 'rango_fechas_a_sql(') >= 5, 'todos los listados resuelven el par desde/hasta junto');

$ajax = $leer('admin/pages/visitantes/acciones_ajax.php');
vfr_ok(substr_count($ajax, 'fotos_filtros_visitante($_GET, $local_id)') >= 2, 'sugerencias y vista previa usan los filtros del listado');
vfr_ok(strpos($ajax, 'foto_persona_url($') === false, 'sugerencias ya no usan la primera foto');

$js = $leer('admin/pages/visitantes/javascript.php');
vfr_ok(strpos($js, '"desde"  => (string)$desde_sql') !== false, 'el listado publica los filtros ya aplicados');

$iman = $leer('admin/files/identidad-manual.js');
vfr_ok(strpos($iman, 'var cfgF = cfg().filtros;') !== false, 'identidad-manual.js usa los filtros aplicados');
vfr_ok(strpos($iman, 'getAction("candidatos", conFiltros(') !== false, 'las sugerencias envían los filtros');
vfr_ok(strpos($iman, 'getAction("preview_unir", conFiltros(') !== false, 'la vista previa envía los filtros');

$edit = $leer('admin/pages/visitantes/edit.php');
vfr_ok(strpos($edit, 'foto_persona_reciente_url($persona_id, ["local_id" => $local_id])') !== false, 'la foto principal de la ficha es la más reciente');

echo "visitantes_foto_reciente_test.php: OK\n";
