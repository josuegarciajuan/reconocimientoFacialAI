<?php
declare(strict_types=1);

/*
 * Contrato de la salud de la ingesta a BD (libs/ingesta_salud.php).
 *
 * Cubre:
 *  - ingesta_estado(): lógica PURA (sin BD ni disco);
 *  - ingesta_escanear_pendientes(): recorrido de un árbol temporal en /tmp.
 *
 * No toca MySQL ni el árbol real de motor/caras/.
 */
require_once __DIR__ . '/../libs/ingesta_salud.php';

$ahora = 1_000_000;

// --- Sin caras pendientes: ok ---
$e = ingesta_estado(0, 0, null, $ahora);
if ($e['nivel'] !== 'ok') {
    throw new RuntimeException('sin pendientes debe ser ok');
}

// --- Cola reciente (por debajo del umbral): ok ---
$e = ingesta_estado(5, $ahora - 60, $ahora - 60, $ahora);
if ($e['nivel'] !== 'ok') {
    throw new RuntimeException('cola reciente debe ser ok: ' . json_encode($e));
}

// --- Cara vieja pero la BD sigue avanzando: aviso, no alerta ---
$e = ingesta_estado(5, $ahora - 3600, $ahora - 10, $ahora);
if ($e['nivel'] !== 'aviso') {
    throw new RuntimeException('BD viva con cola vieja debe ser aviso: ' . json_encode($e));
}

// --- Cara vieja y BD parada: alerta ---
$e = ingesta_estado(306, $ahora - 1200, $ahora - 7200, $ahora);
if ($e['nivel'] !== 'alerta') {
    throw new RuntimeException('cola vieja + BD parada debe ser alerta: ' . json_encode($e));
}
if (strpos($e['mensaje'], '306') === false) {
    throw new RuntimeException('la alerta debe incluir el nº de pendientes');
}

// --- Nunca hubo estancia y hay cola vieja: alerta (peor caso) ---
$e = ingesta_estado(10, $ahora - INGESTA_UMBRAL_SEGS, null, $ahora);
if ($e['nivel'] !== 'alerta') {
    throw new RuntimeException('sin estancias nunca + cola vieja debe ser alerta: ' . json_encode($e));
}

// --- Umbral exacto: se considera atascada al alcanzarlo ---
$e = ingesta_estado(1, $ahora - INGESTA_UMBRAL_SEGS, $ahora - INGESTA_UMBRAL_SEGS, $ahora);
if ($e['nivel'] !== 'alerta') {
    throw new RuntimeException('al alcanzar el umbral debe alertar');
}
$e = ingesta_estado(1, $ahora - INGESTA_UMBRAL_SEGS + 1, $ahora - INGESTA_UMBRAL_SEGS + 1, $ahora);
if ($e['nivel'] !== 'ok') {
    throw new RuntimeException('un segundo por debajo del umbral aún es ok');
}

// --- Escáner: cuenta ficheros e ignora los subárboles no procesados ---
$base = sys_get_temp_dir() . '/ingesta_salud_' . getmypid();
@mkdir($base . '/1/cam1/p1', 0777, true);
@mkdir($base . '/sinclasificar/1/fallidos', 0777, true);
@mkdir($base . '/aux', 0777, true);
file_put_contents($base . '/1/cam1/p1/a.jpg', 'x');
file_put_contents($base . '/1/cam1/p1/b.jpg', 'x');
file_put_contents($base . '/sinclasificar/1/fallidos/c.jpg', 'x');
file_put_contents($base . '/aux/d.jpg', 'x');
$viejo = time() - 3600;
@touch($base . '/1/cam1/p1/a.jpg', $viejo);

$scan = ingesta_escanear_pendientes($base);
if ($scan['total'] !== 2) {
    throw new RuntimeException('el escáner debe contar 2 caras, contó ' . $scan['total']);
}
if (abs($scan['mas_antiguo'] - $viejo) > 2) {
    throw new RuntimeException('el escáner no detectó la cara más antigua (' . $scan['mas_antiguo'] . ')');
}

// Sin ficheros: 0 y 0.
$vacio = $base . '-vacio';
@mkdir($vacio, 0777, true);
$scanVacio = ingesta_escanear_pendientes($vacio);
if ($scanVacio['total'] !== 0 || $scanVacio['mas_antiguo'] !== 0) {
    throw new RuntimeException('árbol vacío debe dar 0/0: ' . json_encode($scanVacio));
}

// Limpieza del temporal.
foreach ([
    $base . '/1/cam1/p1/a.jpg', $base . '/1/cam1/p1/b.jpg',
    $base . '/sinclasificar/1/fallidos/c.jpg', $base . '/aux/d.jpg',
] as $f) {
    @unlink($f);
}
foreach ([
    $base . '/1/cam1/p1', $base . '/1/cam1', $base . '/1',
    $base . '/sinclasificar/1/fallidos', $base . '/sinclasificar/1', $base . '/sinclasificar',
    $base . '/aux', $base, $vacio,
] as $d) {
    @rmdir($d);
}

echo "ingesta_salud_test.php: OK\n";
