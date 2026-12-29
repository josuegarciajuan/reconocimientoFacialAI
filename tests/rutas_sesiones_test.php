<?php

/*
 * Test puro de las sesiones de ruta (libs/rutas_sesiones.php): lógica de
 * normalización, anidamiento de cruces, agrupación por inactividad, resúmenes,
 * estado derivado y reutilización de ids. NO toca BD.
 * Ejecutar: php tests/rutas_sesiones_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/rutas_sesiones.php";

$fallos = 0;
$total = 0;

function ok(bool $cond, string $msg): void
{
    global $fallos, $total;
    $total++;
    if ($cond) {
        echo "PASS  $msg\n";
    } else {
        $fallos++;
        echo "FAIL  $msg\n";
    }
}

$t0 = 1_760_000_000;
$est = static fn(int $id, int $ini, int $fin, int $cam): array => [
    "tipo" => "estancia", "id" => $id, "t_ini" => $ini, "t_fin" => $fin,
    "camara_id" => $cam, "linea_id" => null,
];
$cru = static fn(int $id, int $t, int $cam, ?int $linea = null): array => [
    "tipo" => "cruce", "id" => $id, "t_ini" => $t, "t_fin" => $t,
    "camara_id" => $cam, "linea_id" => $linea ?? $id,
];

// --- 1. Ruta sin entrada ni salida (solo evidencias) ---
$ses = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 60, 10),
    $est(2, $t0 + 120, $t0 + 180, 11),
], 30);
ok(count($ses) === 1, "1. Sin entrada/salida: dos estancias cercanas forman una ruta");
$r = $ses[0]["resumen"];
ok($r["num_estancias"] === 2 && $r["num_camaras"] === 2, "1. Resumen: 2 estancias y 2 cámaras");
ok($r["primer_tipo"] === "estancia" && $r["primer_evidencia_id"] === 1
    && $r["ultimo_tipo"] === "estancia" && $r["ultimo_evidencia_id"] === 2, "1. Primer/último evento");
ok($r["duracion_s"] === 180, "1. Duración = fin evidencia - inicio evidencia");
ok($r["fecha_ini"] === date("Y-m-d H:i:s", $t0)
    && $r["fecha_fin_evidencia"] === date("Y-m-d H:i:s", $t0 + 180), "1. Fechas del resumen");

// --- 2. Huecos 29:59 / 30:00 / 30:01 ---
$base = $est(1, $t0, $t0 + 60, 10);
$nSes = static function (int $gap) use ($base, $est, $t0): int {
    $ini = $t0 + 60 + $gap;
    return count(rutas_sesiones_construir([$base, $est(2, $ini, $ini + 30, 11)], 30));
};
ok($nSes(29 * 60 + 59) === 1, "2. Hueco 29:59 -> misma ruta");
ok($nSes(30 * 60) === 1, "2. Hueco 30:00 -> misma ruta (umbral exacto)");
ok($nSes(30 * 60 + 1) === 2, "2. Hueco 30:01 -> nueva ruta");

// --- 3. Estancia larga mantiene la sesión abierta ---
$larga = $est(1, $t0, $t0 + 3000, 10);
ok(count(rutas_sesiones_construir([
    $larga, $est(2, $t0 + 3000 + 1800, $t0 + 3000 + 1830, 11),
], 30)) === 1, "3. Estancia larga: hueco contado desde su fecha_fin real");
ok(count(rutas_sesiones_construir([
    $larga, $est(2, $t0 + 3000 + 1801, $t0 + 3000 + 1831, 11),
], 30)) === 2, "3. Estancia larga: 30:01 tras el fin sí corta");

// --- 4. Solapes (el fin efectivo es el máximo) ---
$sesSol = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 100, 10),
    $est(2, $t0 + 50, $t0 + 400, 11),
    $est(3, $t0 + 400 + 1800, $t0 + 400 + 1830, 12),
], 30);
ok(count($sesSol) === 1, "4. Solape: fin efectivo = máximo (400) mantiene la ruta");
ok($sesSol[0]["resumen"]["duracion_s"] === 400 + 1830, "4. Solape: duración hasta el último fin");
ok(count(rutas_sesiones_construir([
    $est(1, $t0, $t0 + 100, 10),
    $est(2, $t0 + 50, $t0 + 400, 11),
    $est(3, $t0 + 400 + 1801, $t0 + 400 + 1831, 12),
], 30)) === 2, "4. Solape: 30:01 tras el máximo sí corta");

// --- 5. Cruce anidado en estancia de la misma cámara ---
$sesAnid = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 1000, 5),
    $cru(9, $t0 + 500, 5, 3),
    $cru(10, $t0 + 1000, 5, 3),
], 30);
ok(count($sesAnid) === 1, "5. Anidado: una sola ruta");
ok(count($sesAnid[0]["eventos"]) === 1, "5. Anidado: el cruce no es evento de primer nivel");
ok(count($sesAnid[0]["eventos"][0]["anidados"]) === 2, "5. Anidado: cruces conservados (interior y fin)");
$ra = $sesAnid[0]["resumen"];
ok($ra["num_estancias"] === 1 && $ra["num_cruces"] === 2 && $ra["num_camaras"] === 1,
    "5. Anidado: num_cruces incluye los anidados");
ok($ra["primer_tipo"] === "estancia" && $ra["ultimo_tipo"] === "estancia"
    && $ra["ultimo_evidencia_id"] === 1, "5. Anidado: primer/último son de primer nivel");

// --- 6. Cruce fuera de estancia ---
$sesFuera = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 100, 5),
    $cru(9, $t0 + 500, 5, 3),
], 30);
ok(count($sesFuera) === 1 && count($sesFuera[0]["eventos"]) === 2,
    "6. Cruce fuera de estancia: dos eventos de primer nivel");
ok($sesFuera[0]["eventos"][0]["tipo"] === "estancia"
    && $sesFuera[0]["eventos"][1]["tipo"] === "cruce", "6. Estancia antes que cruce");
$rf = $sesFuera[0]["resumen"];
ok($rf["num_estancias"] === 1 && $rf["num_cruces"] === 1, "6. Conteos: 1 estancia + 1 cruce");
ok($rf["ultimo_tipo"] === "cruce" && $rf["ultimo_evidencia_id"] === 9
    && $rf["fecha_fin_evidencia"] === date("Y-m-d H:i:s", $t0 + 500)
    && $rf["duracion_s"] === 500, "6. Fin efectivo = instante exacto del cruce");

// Cruce de OTRA cámara durante la estancia: no se anida (es movimiento).
$sesOtraCam = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 1000, 5),
    $cru(9, $t0 + 500, 6, 4),
], 30);
ok(count($sesOtraCam[0]["eventos"]) === 2
    && count($sesOtraCam[0]["eventos"][0]["anidados"]) === 0,
    "6. Cruce de otra cámara no se anida");
ok($sesOtraCam[0]["resumen"]["num_camaras"] === 2, "6. Cruce de otra cámara suma cámara");

// --- 7. Varias personas separadas no se mezclan ---
$sesA = rutas_sesiones_construir([
    $est(101, $t0, $t0 + 60, 1),
    $est(102, $t0 + 4000, $t0 + 4060, 2),
], 30);
$sesB = rutas_sesiones_construir([
    $est(201, $t0, $t0 + 60, 1),
    $est(202, $t0 + 600, $t0 + 660, 2),
], 30);
ok(count($sesA) === 2, "7. Persona A: hueco largo -> 2 rutas");
ok(count($sesB) === 1, "7. Persona B: actividad continua -> 1 ruta");
ok($sesA[0]["resumen"]["primer_evidencia_id"] === 101
    && $sesB[0]["resumen"]["primer_evidencia_id"] === 201,
    "7. Cada persona conserva solo sus evidencias");

// --- 8. Ruta con un único evento ---
$sesUno = rutas_sesiones_construir([$est(7, $t0, $t0 + 45, 3)], 30);
ok(count($sesUno) === 1, "8. Un solo evento -> una ruta");
$ru = $sesUno[0]["resumen"];
ok($ru["num_estancias"] === 1 && $ru["num_cruces"] === 0 && $ru["duracion_s"] === 45,
    "8. Resumen de ruta con una estancia");
ok($ru["primer_tipo"] === "estancia" && $ru["primer_evidencia_id"] === 7
    && $ru["ultimo_tipo"] === "estancia" && $ru["ultimo_evidencia_id"] === 7,
    "8. Primer y último son la misma evidencia");
$sesUnoC = rutas_sesiones_construir([$cru(8, $t0, 3, 2)], 30);
ok(count($sesUnoC) === 1 && $sesUnoC[0]["resumen"]["primer_tipo"] === "cruce"
    && $sesUnoC[0]["resumen"]["num_cruces"] === 1
    && $sesUnoC[0]["resumen"]["duracion_s"] === 0, "8. Ruta con un único cruce");

// --- 9. Ruta en curso vs cerrada (ahora inyectable) ---
$resCurso = ["t_fin" => $t0];
ok(rutas_sesiones_estado($resCurso, 30, $t0 + 1800) === "en_curso",
    "9. Justo 30:00 sin evidencias -> en_curso");
ok(rutas_sesiones_estado($resCurso, 30, $t0 + 1801) === "cerrada",
    "9. 30:01 sin evidencias -> cerrada");
ok(rutas_sesiones_estado($resCurso, 30, $t0) === "en_curso",
    "9. En el mismo instante del fin -> en_curso");
$resFecha = ["fecha_fin_evidencia" => date("Y-m-d H:i:s", $t0)];
ok(rutas_sesiones_estado($resFecha, 10, $t0 + 600) === "en_curso",
    "9. Acepta fecha_fin_evidencia y umbral de 10 min");
ok(rutas_sesiones_estado($resFecha, 10, $t0 + 601) === "cerrada",
    "9. Umbral de 10 min superado -> cerrada");
ok(rutas_sesiones_estado(["fecha_fin_evidencia" => null], 30, $t0) === "cerrada",
    "9. Sin fin de evidencia -> cerrada");

// --- 10. Orden estable con empates ---
$emp = [
    $cru(9, $t0, 20, 5),
    $est(5, $t0, $t0 + 100, 10),
    $cru(3, $t0, 20, 5),
    $est(2, $t0, $t0 + 100, 10),
];
$orden = rutas_sesiones_normalizar_evidencias($emp);
$sec = array_map(static fn(array $e): string => $e["tipo"] . ":" . $e["id"], $orden);
ok($sec === ["estancia:2", "estancia:5", "cruce:3", "cruce:9"],
    "10. Empate total: estancia antes que cruce y por id ascendente");

// Anidado con cruce en el mismo instante del inicio y del fin (inclusive).
$anid = rutas_sesiones_normalizar_evidencias([
    $est(1, $t0, $t0 + 100, 10),
    $cru(4, $t0, 10, 1),
    $cru(3, $t0 + 100, 10, 1),
]);
ok(count($anid) === 1 && count($anid[0]["anidados"]) === 2
    && $anid[0]["anidados"][0]["id"] === 4, "10. Anidado en inicio y fin inclusive");

// Normalizar es idempotente y descarta entradas inválidas.
$norm = rutas_sesiones_normalizar_evidencias([
    $est(1, $t0, $t0 + 100, 10),
    $cru(2, $t0 + 50, 10, 1),
    ["tipo" => "estancia", "id" => 0, "t_ini" => $t0, "camara_id" => 10],
    ["tipo" => "desconocido", "id" => 3, "t_ini" => $t0],
]);
$renorm = rutas_sesiones_normalizar_evidencias($norm);
ok(rutas_sesiones_claves($norm) === rutas_sesiones_claves($renorm)
    && count($renorm) === count($norm)
    && count($renorm[0]["anidados"]) === 1, "10. Normalizar es idempotente (re-anida)");

// Acepta fechas datetime en texto.
$fecha = date("Y-m-d H:i:s", $t0);
$fechaFin = date("Y-m-d H:i:s", $t0 + 60);
$dt = rutas_sesiones_construir([[
    "tipo" => "estancia", "id" => 1, "t_ini" => $fecha, "t_fin" => $fechaFin,
    "camara_id" => 10,
]], 30);
ok(count($dt) === 1 && $dt[0]["resumen"]["duracion_s"] === 60,
    "10. Acepta t_ini/t_fin en formato datetime");

// --- 11. Reutilización de ids (emparejar) ---
$ses1 = rutas_sesiones_construir([
    $est(1, $t0, $t0 + 60, 10),
    $est(2, $t0 + 120, $t0 + 180, 10),
], 30);
$map1 = rutas_sesiones_emparejar($ses1, [
    ["id" => 7, "claves" => ["estancia:1", "estancia:2"]],
    ["id" => 8, "claves" => ["estancia:2"]],
]);
ok($map1[0] === 7, "11. Reutiliza el id que comparte la primera evidencia");

$ses2 = rutas_sesiones_construir([
    $est(3, $t0, $t0 + 60, 10),
    $est(4, $t0 + 120, $t0 + 180, 10),
    $est(5, $t0 + 5000, $t0 + 5060, 10),
], 30);
$map2 = rutas_sesiones_emparejar($ses2, [
    ["id" => 11, "claves" => ["estancia:99"]],
    ["id" => 12, "claves" => ["estancia:4"]],
]);
ok(count($ses2) === 2, "11. Evidencias lejanas -> 2 sesiones");
ok($map2[0] === 12, "11. Sin primera coincidente reutiliza la que comparte otra evidencia");
ok($map2[1] === null, "11. Sesión sin evidencias compartidas => id nuevo");

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
