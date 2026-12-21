<?php

declare(strict_types=1);

/*
 * cuota_fotos_test.php — tope de fotos por estancia (2026-12-21).
 *
 * No toca MySQL: prueba las funciones puras de ordenación por calidad
 * (misma clave que la portada) que usa `avist_cuota_fotos`. La parte SQL se
 * ejerce en producción.
 *
 * Ejecutar: php tests/cuota_fotos_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/avistamientos.php";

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

/* --- 1. orden de peor a mejor -------------------------------------------- */
$fotos = [
    ["id" => 1, "original_sharpness" => 80.0, "quality_label" => "usable", "created" => "2026-12-21 10:00:01"],
    ["id" => 2, "original_sharpness" => null, "quality_label" => "insufficient", "created" => "2026-12-21 10:00:02"],
    ["id" => 3, "original_sharpness" => 40.0, "quality_label" => "limited", "created" => "2026-12-21 10:00:03"],
    ["id" => 4, "original_sharpness" => 90.0, "quality_label" => "usable", "created" => "2026-12-21 10:00:04"],
];
$orden = avist_fotos_de_peor_a_mejor($fotos);
$ids = array_map(static fn($f) => (int)$f["id"], $orden);
ok($ids === [2, 3, 1, 4], "orden de peor a mejor: sin métrica < limited < usable 80 < usable 90");

/* --- 2. la portada sigue siendo la mejor ---------------------------------- */
ok(avist_elegir_portada($fotos) === 4, "avist_elegir_portada elige la de mayor sharpness");

/* --- 3. empate de métrica: decide id (estable) ---------------------------- */
$a = ["id" => 10, "original_sharpness" => 50.0, "quality_label" => "usable", "created" => "x"];
$b = ["id" => 11, "original_sharpness" => 50.0, "quality_label" => "usable", "created" => "x"];
ok(avist_foto_clave_calidad($a) < avist_foto_clave_calidad($b), "clave de calidad desempata por id");

/* --- 4. el tope por defecto es 6 (config) --------------------------------- */
require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
ok(defined("CONFIG_MAX_FOTOS_ESTANCIA") && (int)CONFIG_MAX_FOTOS_ESTANCIA === 6,
    "CONFIG_MAX_FOTOS_ESTANCIA por defecto = 6");
ok(defined("CONFIG_UMBRAL_ESTANCIA") && (int)CONFIG_UMBRAL_ESTANCIA === 120,
    "CONFIG_UMBRAL_ESTANCIA por defecto = 120 s (estancia continua)");

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
