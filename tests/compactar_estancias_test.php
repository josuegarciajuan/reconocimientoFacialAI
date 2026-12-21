<?php

declare(strict_types=1);

/*
 * compactar_estancias_test.php — agrupación de estancias seguidas (2026-12-21).
 *
 * No toca MySQL: prueba las funciones puras de libs/estancias_compactacion.php.
 * Ejecutar: php tests/compactar_estancias_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/estancias_compactacion.php";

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

function e(int $id, int $pid, string $cam, string $ini, string $fin): array
{
    return ["id" => $id, "persona_id" => $pid, "camara_id" => $cam,
            "fecha_ini" => $ini, "fecha_fin" => $fin];
}

/* 1. Varias estancias seguidas de la misma persona/cámara -> un bloque */
$b = compactar_bloques([
    e(10, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:30"),
    e(11, 46, "4", "2026-12-21 20:01:00", "2026-12-21 20:02:00"),
    e(12, 46, "4", "2026-12-21 20:03:00", "2026-12-21 20:03:10"),
], 120);
ok(count($b) === 1, "tres estancias con huecos < 120 s -> un bloque");
ok($b[0]["survivor"] === 10 && $b[0]["ids"] === [10, 11, 12], "superviviente = la más antigua; ids ordenados");
ok($b[0]["ini"] === "2026-12-21 20:00:00" && $b[0]["fin"] === "2026-12-21 20:03:10", "bloque toma ini mínima y fin máxima");

/* 2. Un hueco > 120 s cierra el bloque (se levantó y volvió) */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:30"),
    e(2, 46, "4", "2026-12-21 20:01:00", "2026-12-21 20:02:00"),
    e(3, 46, "4", "2026-12-21 20:05:00", "2026-12-21 20:06:00"),
    e(4, 46, "4", "2026-12-21 20:06:30", "2026-12-21 20:07:00"),
], 120);
ok(count($b) === 2, "hueco de 180 s -> dos bloques");
ok($b[0]["ids"] === [1, 2] && $b[1]["ids"] === [3, 4], "reparto de bloques correcto");
ok($b[1]["gap_ini_s"] === 180 && $b[0]["gap_fin_s"] === 180, "huecos calculados (180 s)");
ok($b[1]["gap_fin_s"] === null && $b[0]["gap_ini_s"] === null, "extremos sin hueco previo/siguiente");

/* 3. Se encadena contra el fin MÁXIMO acumulado, no contra la anterior */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:05:00"),
    e(2, 46, "4", "2026-12-21 20:01:00", "2026-12-21 20:01:30"),
    e(3, 46, "4", "2026-12-21 20:03:00", "2026-12-21 20:03:30"),
], 120);
ok(count($b) === 1, "solapadas y desordenadas -> un bloque (fin max acumulado)");
ok($b[0]["survivor"] === 1, "la superviviente es la de fecha_ini más antigua");

/* 4. Cámaras distintas nunca se mezclan */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:30"),
    e(2, 46, "2", "2026-12-21 20:00:10", "2026-12-21 20:00:40"),
    e(3, 46, "4", "2026-12-21 20:00:45", "2026-12-21 20:01:00"),
], 120);
ok(count($b) === 2, "cámaras 4 y 2 -> dos bloques separados");
$porCam = [];
foreach ($b as $bl) { $porCam[$bl["camara_id"]] = $bl["ids"]; }
ok($porCam["4"] === [1, 3] && $porCam["2"] === [2], "cada bloque solo con su cámara");

/* 5. Personas distintas nunca se mezclan */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:30"),
    e(2, 47, "4", "2026-12-21 20:00:05", "2026-12-21 20:00:35"),
], 120);
ok(count($b) === 2, "personas distintas -> bloques separados");

/* 6. Hueco exactamente = gap se une (<=); uno más, no */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:00"),
    e(2, 46, "4", "2026-12-21 20:02:00", "2026-12-21 20:02:00"),
], 120);
ok(count($b) === 1, "hueco == gap (120 s) se une");
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:00:00"),
    e(2, 46, "4", "2026-12-21 20:02:01", "2026-12-21 20:02:01"),
], 120);
ok(count($b) === 2, "hueco == gap + 1 s se separa");

/* 7. Idempotencia: un bloque ya único se queda igual */
$b = compactar_bloques([
    e(1, 46, "4", "2026-12-21 20:00:00", "2026-12-21 20:07:00"),
], 120);
ok(count($b) === 1 && $b[0]["ids"] === [1], "estancia ya unificada -> sin cambios");

/* 8. Orden de fotos: peor primero (misma clave que la portada) */
$fotos = compactar_fotos_de_peor_a_mejor([
    ["id" => 1, "original_sharpness" => 80.0, "quality_label" => "usable", "created" => "2026-12-21 10:00:01"],
    ["id" => 2, "original_sharpness" => null, "quality_label" => "insufficient", "created" => "2026-12-21 10:00:02"],
    ["id" => 3, "original_sharpness" => 40.0, "quality_label" => "limited", "created" => "2026-12-21 10:00:03"],
]);
$ids = array_map(static fn($f) => (int)$f["id"], $fotos);
ok($ids === [2, 3, 1], "fotos de peor a mejor: sin métrica < limited < usable 80");

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
