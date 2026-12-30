<?php
declare(strict_types=1);

/**
 * Foto del visitante = la captura MÁS RECIENTE dentro de los filtros, y
 * resolución del rango de fechas del datepicker (con o sin año).
 *
 * 1. Comportamiento de `rango_fechas_a_sql()` con un «ahora» fijo:
 *    - con año escrito ("12/30/2026") se respeta tal cual;
 *    - sin año, fechas del pasado reciente nunca saltan al año siguiente
 *      (barrido de todos los meses);
 *    - un rango que cruza el año se resuelve al intervalo más cercano a hoy.
 * 2. Comportamiento de `foto_persona_reciente_where()` (SQL y parámetros).
 * 3. Contratos de código: listado sin fotos de fuera del filtro, sugerencias
 *    con los filtros aplicados y respaldo acotado al local, ficha reciente,
 *    datepicker con año.
 */

require_once __DIR__ . '/../libs/fechas.php';
require_once __DIR__ . '/../libs/fotos.php';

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

$d30 = '2026-12-30 00:00:00';
$h30 = '2026-12-30 23:59:59';

vfr_ok(
    $rango('1/1 12:00 AM', '12/30 11:59 PM', $d30, $h30, '2026-12-30 12:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:00'],
    'el 30/12, «1/1 → 12/30» es del año en curso'
);
vfr_ok(
    $rango('3/1 12:00 AM', '3/31 11:59 PM', $d30, $h30, '2026-12-30 12:00:00')
        === ['2026-03-01 00:00:00', '2026-03-31 23:59:00'],
    'el 30/12, «3/1 → 3/31» es de marzo de este año (no del próximo)'
);
$meses_ok = true;
for ($m = 1; $m <= 12; $m++) {
    $r = $rango("$m/10 12:00 AM", "$m/20 11:59 PM", $d30, $h30, '2026-12-30 12:00:00');
    if ($r[0] < '2026-01-01 00:00:00' || $r[1] > '2026-12-31 23:59:59' || substr($r[0], 0, 4) !== '2026' || substr($r[1], 0, 4) !== '2026') {
        $meses_ok = false;
    }
}
vfr_ok($meses_ok, 'el 30/12, cualquier mes «m/10 → m/20» sin año cae en 2026');
vfr_ok(
    $rango('12/30 12:00 AM', '1/2 11:59 PM', $d30, $h30, '2026-12-30 12:00:00')
        === ['2026-12-30 00:00:00', '2027-01-02 23:59:00'],
    'el 30 de diciembre, «12/30 → 1/2» termina el 2/1 que entra'
);
vfr_ok(
    $rango('12/30 12:00 AM', '1/2 11:59 PM', $d30, $h30, '2027-01-02 09:00:00')
        === ['2026-12-30 00:00:00', '2027-01-02 23:59:00'],
    'el 2 de enero, «12/30 → 1/2» empieza el 30/12 del año pasado'
);
vfr_ok(
    $rango('1/1 12:00 AM', '12/30 11:59 PM', $d30, $h30, '2027-01-02 09:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:00'],
    'el 2 de enero, «1/1 → 12/30» es el año pasado completo'
);
vfr_ok(
    $rango('12/30/2026 12:00 AM', '1/2/2027 11:59 PM', $d30, $h30, '2026-07-01 12:00:00')
        === ['2026-12-30 00:00:00', '2027-01-02 23:59:00'],
    'con año escrito se respeta, aunque quede lejos de hoy'
);
vfr_ok(
    $rango('3/1/2025 12:00 AM', '3/31/2025 11:59 PM', $d30, $h30, '2026-12-30 12:00:00')
        === ['2025-03-01 00:00:00', '2025-03-31 23:59:00'],
    'se puede filtrar un año pasado escribiendo el año'
);
vfr_ok(
    $rango('1/1 12:00 AM', '', $d30, $h30, '2026-12-30 12:00:00')
        === ['2026-01-01 00:00:00', '2026-12-30 23:59:59'],
    'solo «desde 1/1» el 30 de diciembre: el 1 de enero de este año'
);
vfr_ok($rango('', '', $d30, $h30, '2026-12-30 12:00:00') === [$d30, $h30], 'vacío → defecto');
vfr_ok(
    preg_match('/^\d{4}-12-09 00:00:00$/', rango_a_sql('12/09 12:00 AM', 'X')) === 1,
    'formato 12h sigue convirtiéndose a 24h (AM = 00:00)'
);
vfr_ok(rango_a_sql('', 'DEFECTO') === 'DEFECTO', 'cadena vacía → defecto');
vfr_ok(rango_a_sql('31', 'DEFECTO') === 'DEFECTO', 'cadena sin hora → defecto');

/* 2. Condición de la foto más reciente -------------------------------- */
[$sql, $params] = foto_persona_reciente_where(7, [
    'local_id' => 2, 'camara_id' => 5,
    'desde' => '2026-12-30 00:00:00', 'hasta' => '2026-12-30 23:59:59',
]);
vfr_ok(
    $sql === 'e.persona_id = ? AND c.local_id = ? AND e.camara_id = ?'
        . ' AND COALESCE(f.captured_at, e.fecha_ini) >= ? AND COALESCE(f.captured_at, e.fecha_ini) <= ?',
    'with: persona, local, cámara y rango de captura'
);
vfr_ok($params === [7, 2, 5, '2026-12-30 00:00:00', '2026-12-30 23:59:59'], 'with: parámetros en orden');
[$sql, $params] = foto_persona_reciente_where(7, []);
vfr_ok($sql === 'e.persona_id = ?' && $params === [7], 'sin filtros: solo la persona');
[$sql, $params] = foto_persona_reciente_where(7, ['local_id' => 2, 'camara_id' => 0, 'desde' => null, 'hasta' => null]);
vfr_ok($sql === 'e.persona_id = ? AND c.local_id = ?' && $params === [7, 2], 'filtros vacíos no se aplican');

/* 3. Contratos de código ------------------------------------------------ */
$root = dirname(__DIR__);
$leer = static function (string $rel) use ($root): string {
    $c = file_get_contents($root . '/' . $rel);
    if ($c === false) {
        throw new RuntimeException("No se pudo leer $rel");
    }
    return $c;
};

$fotos = $leer('libs/fotos.php');
vfr_ok(
    strpos($fotos, 'ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC') !== false,
    'la foto más reciente ordena por instante real de captura'
);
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

$app = $leer('admin/files/app.js');
vfr_ok(strpos($app, "format: 'M/DD/YYYY hh:mm A'") !== false, 'el datepicker envía el año');
foreach ([
    'admin/pages/visitantes/list.php',
    'admin/pages/accesos/list.php',
    'admin/pages/lineas/list.php',
    'admin/pages/fichajes/list.php',
    'admin/pages/rutas/list.php',
] as $pagina) {
    $c = $leer($pagina);
    vfr_ok(
        strpos($c, 'rango_a_datepicker(') !== false,
        'los campos pintan la fecha aplicada con año en ' . $pagina
    );
}

echo "visitantes_foto_reciente_test.php: OK\n";
