<?php

/*
 * Test de la lógica pura de libs/accesos.php (sin BD).
 * Ejecutar: php tests/accesos_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/accesos.php";

$fallos = 0;
$total = 0;
function ok(bool $cond, string $msg): void {
    global $fallos, $total;
    $total++;
    if ($cond) { echo "PASS  $msg\n"; } else { $fallos++; echo "FAIL  $msg\n"; }
}

// Mapeo dirección -> sentido
ok(accesos_sentido_cruce(1, 1) === "entrada", "dir 1 con entrada=1 => entrada");
ok(accesos_sentido_cruce(2, 1) === "salida", "dir 2 con entrada=1 => salida");
ok(accesos_sentido_cruce(2, 2) === "entrada", "dir 2 con entrada=2 => entrada");
ok(accesos_sentido_cruce(1, 2) === "salida", "dir 1 con entrada=2 => salida");
ok(accesos_sentido_cruce(0, 1) === null, "dir 0 inválida => null");
ok(accesos_sentido_cruce(1, 3) === null, "direccion_entrada 3 inválida => null");
ok(accesos_direccion_opuesta(1) === 2 && accesos_direccion_opuesta(2) === 1 && accesos_direccion_opuesta(5) === null, "dirección opuesta");
ok(accesos_delta_sentido("entrada") === 1 && accesos_delta_sentido("salida") === -1 && accesos_delta_sentido(null) === 0, "delta por sentido");

// Validaciones
$cams = [10, 11, 12];
$lins = [100 => 10, 101 => 11];
$v = accesos_validar_config(["modo" => "camaras", "camaras" => [
    ["camara_id" => 10, "sentido" => "entrada"], ["camara_id" => 11, "sentido" => "entrada"], ["camara_id" => 12, "sentido" => "salida"],
]], $cams, $lins);
ok($v["ok"] && $v["cfg"]["camaras"] === [10 => "entrada", 11 => "entrada", 12 => "salida"], "varias cámaras por sentido válidas");

$v = accesos_validar_config(["modo" => "camaras", "camaras" => [
    ["camara_id" => 10, "sentido" => "entrada"], ["camara_id" => 10, "sentido" => "salida"],
]], $cams, $lins);
ok(!$v["ok"], "una cámara con dos sentidos => error");

$v = accesos_validar_config(["modo" => "camaras", "camaras" => [["camara_id" => 99, "sentido" => "entrada"]]], $cams, $lins);
ok(!$v["ok"], "cámara de otro local => error");

$v = accesos_validar_config(["modo" => "camaras", "camaras" => [["camara_id" => 10, "sentido" => "ambas"]]], $cams, $lins);
ok(!$v["ok"], "sentido inválido => error");

$v = accesos_validar_config(["modo" => "lineas", "lineas" => [["linea_id" => 100, "direccion_entrada" => 2], ["linea_id" => 101, "direccion_entrada" => 1]]], $cams, $lins);
ok($v["ok"] && $v["cfg"]["lineas"] === [100 => 2, 101 => 1], "líneas válidas");

$v = accesos_validar_config(["modo" => "lineas", "lineas" => [["linea_id" => 100, "direccion_entrada" => 3]]], $cams, $lins);
ok(!$v["ok"], "dirección 3 => error");

$v = accesos_validar_config(["modo" => "lineas", "lineas" => [["linea_id" => 555, "direccion_entrada" => 1]]], $cams, $lins);
ok(!$v["ok"], "línea inexistente/eliminada/ajena => error");

$v = accesos_validar_config(["modo" => "zzz"], $cams, $lins);
ok(!$v["ok"], "modo inválido => error");

// Avisos
$av = accesos_avisos(["modo" => "camaras", "camaras" => [10 => "entrada"], "lineas" => []]);
ok(count($av) === 1 && str_contains($av[0], "SALIDA"), "aviso: falta salida");
ok(count(accesos_avisos(["modo" => "camaras", "camaras" => [], "lineas" => []])) === 2, "aviso: faltan ambas");
ok(count(accesos_avisos(["modo" => "lineas", "camaras" => [], "lineas" => [100 => 1]])) === 0, "líneas configuradas => sin aviso");

// Neto y ajuste de aforo
$cfg_cam = ["modo" => "camaras", "camaras" => [10 => "entrada", 12 => "salida"], "lineas" => []];
ok(accesos_neto($cfg_cam, [10 => 5, 12 => 2, 11 => 9], []) === 3, "neto cámaras ignora cámaras sin asignar");
$cfg_lin = ["modo" => "lineas", "camaras" => [], "lineas" => [100 => 1, 101 => 2]];
$conteo = [100 => [1 => 4, 2 => 1], 101 => [1 => 2, 2 => 6], 999 => [1 => 50]];
ok(accesos_neto($cfg_lin, [], $conteo) === (4 - 1) + (6 - 2), "neto líneas por dirección configurada");
ok(accesos_ajuste_aforo(accesos_neto($cfg_cam, [10 => 5, 12 => 2], []), accesos_neto($cfg_lin, [], $conteo)) === 7 - 3, "ajuste = neto nuevo - neto anterior");
ok(accesos_ajuste_aforo(4, 4) === 0, "mismo neto => ajuste 0");

// IN seguro
ok(accesos_in([]) === null && accesos_in([1, 2, 3]) === "?,?,?", "IN sin lista vacía");

// Línea temporal del aforo de hoy
$tl = accesos_linea_tiempo([], 7);
ok($tl["inicial"] === 7 && $tl["final"] === 7 && $tl["eventos"] === []
    && $tl["entradas"] === 0 && $tl["salidas"] === 0 && $tl["aviso"] === "", "sin eventos: inicial = actual");

$evs = [
    ["sentido" => "entrada", "hora" => "09:00", "id" => 1],
    ["sentido" => "entrada", "hora" => "09:10", "id" => 2],
    ["sentido" => "salida",  "hora" => "09:20", "id" => 3],
];
$tl = accesos_linea_tiempo($evs, 1);
ok($tl["inicial"] === 0 && $tl["final"] === 1, "inicial por diferencia: neto +1 => inicial 0");
ok(array_column($tl["eventos"], "delta") === [1, 1, -1], "delta por sentido");
ok(array_column($tl["eventos"], "aforo_tras") === [1, 2, 1], "aforo acumulado 1, 2, 1");
ok($tl["eventos"][0]["hora"] === "09:00" && $tl["eventos"][0]["id"] === 1, "conserva campos del evento");
ok($tl["entradas"] === 2 && $tl["salidas"] === 1, "cuenta entradas y salidas");

$tl = accesos_linea_tiempo([["sentido" => "entrada"], ["sentido" => "salida"]], 3);
ok($tl["inicial"] === 3 && $tl["final"] === 3, "día empezando con 3 dentro: inicial 3");

$tl = accesos_linea_tiempo([["sentido" => "entrada"], ["sentido" => "entrada"]], 0);
ok($tl["inicial"] === -2 && $tl["aviso"] !== "", "inicial negativo => aviso");

$tl = accesos_linea_tiempo([
    ["sentido" => "entrada"],
    ["sentido" => "desconocido"],
    ["sentido" => null],
    ["sentido" => "salida"],
], 2);
ok(count($tl["eventos"]) === 2 && $tl["entradas"] === 1 && $tl["salidas"] === 1, "ignora sentidos nulos/desconocidos");

echo "\n$total tests, $fallos fallos\n";
exit($fallos > 0 ? 1 : 0);
