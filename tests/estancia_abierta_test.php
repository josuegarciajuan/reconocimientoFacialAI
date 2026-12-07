<?php

/*
 * estancia_abierta_test.php — criterio de "presencia abierta" del panel.
 *
 * Regresión 2026-12-07: el motor registra una detección única con
 * `fecha_ini = fecha_fin`; el panel lo interpretaba como "Abierta / en curso"
 * y el listado de Presencias se llenaba de falsos abiertos.
 *
 * Ejecutar: php tests/estancia_abierta_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/fechas.php";

$fallos = 0;
$total = 0;

function ok(bool $cond, string $msg): void {
    global $fallos, $total;
    $total++;
    if ($cond) {
        echo "PASS  $msg\n";
    } else {
        $fallos++;
        echo "FAIL  $msg\n";
    }
}

ok(estancia_abierta("2026-12-07 10:28:24") === false,
    "detección única (fecha_ini = fecha_fin) NO está abierta");
ok(estancia_abierta("2026-12-07 10:28:24") === false,
    "presencia con duración positiva NO está abierta");
ok(estancia_abierta(null) === true, "fecha_fin NULL sí está abierta");
ok(estancia_abierta("") === true, "fecha_fin vacía sí está abierta");
ok(estancia_abierta("0000-00-00 00:00:00") === true, "fecha cero sí está abierta");
ok(estancia_abierta("   ") === true, "fecha_fin solo espacios sí está abierta");

// El panel debe usar el helper y no comparar fechas por su cuenta.
$dt = file_get_contents(__DIR__ . "/../admin/datatables.php");
ok(strpos($dt, "estancia_abierta(") !== false,
    "datatables.php usa estancia_abierta()");
ok(preg_match('/strtotime\(\(string\)\$r\[.fecha_fin.\]\)\s*<=\s*strtotime/', $dt) !== 1,
    "datatables.php no compara fecha_fin<=fecha_ini para decidir 'abierta'");

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
