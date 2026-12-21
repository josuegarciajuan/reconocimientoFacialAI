<?php

declare(strict_types=1);

/*
 * cruce_continuo_test.php — cruce continuo por persona + línea (2026-12-21).
 *
 * No toca MySQL: prueba las funciones puras de libs/cruces_continuo.php y los
 * valores por defecto de configuración.
 * Ejecutar: php tests/cruce_continuo_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/cruces_continuo.php";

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

function cc(int $id, int $pid, int $lid, string $ts, ?array $caja = null, int $bloqueada = 0): array
{
    $fila = [
        "id" => $id, "persona_id" => $pid, "linea_id" => $lid,
        "capture_ts" => $ts, "fecha" => $ts, "asociacion_bloqueada" => $bloqueada,
    ];
    if ($caja !== null) {
        [$fila["body_x1_norm"], $fila["body_y1_norm"], $fila["body_x2_norm"], $fila["body_y2_norm"]] = $caja;
    }
    return $fila;
}

/* 1. Misma persona + misma línea en < 120 s -> un bloque, resto continuaciones */
$b = cruces_continuo_agrupar([
    cc(10, 46, 3, "2026-12-21 20:00:00"),
    cc(11, 46, 3, "2026-12-21 20:00:07"),
    cc(12, 46, 3, "2026-12-21 20:01:30"),
], 120);
ok(count($b) === 1, "tres cruces seguidos -> un bloque");
ok($b[0]["principal"] === 10, "principal = el más antiguo si no hay caja");
ok($b[0]["continuaciones"] === [11, 12], "el resto son continuaciones");
ok($b[0]["cruces"] === 3, "el bloque cuenta 3 cruces");

/* 2. Hueco > 120 s (se fue y volvió) -> dos bloques */
$b = cruces_continuo_agrupar([
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 46, 3, "2026-12-21 20:00:05"),
    cc(3, 46, 3, "2026-12-21 20:05:00"),
], 120);
ok(count($b) === 2, "hueco de 295 s -> dos bloques");
ok($b[0]["continuaciones"] === [2] && $b[1]["continuaciones"] === [], "reparto correcto");
ok($b[1]["gap_ini_s"] === 295, "hueco calculado (295 s)");

/* 3. Personas distintas nunca se mezclan */
$b = cruces_continuo_agrupar([
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 47, 3, "2026-12-21 20:00:02"),
    cc(3, 46, 3, "2026-12-21 20:00:04"),
], 120);
ok(count($b) === 2, "personas 46 y 47 -> bloques separados");
$porPersona = [];
foreach ($b as $bl) {
    $porPersona[$bl["persona_id"]] = $bl["ids"];
}
ok($porPersona[46] === [1, 3] && $porPersona[47] === [2], "cada bloque solo con su persona");

/* 4. Líneas distintas nunca se mezclan */
$b = cruces_continuo_agrupar([
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 46, 5, "2026-12-21 20:00:02"),
], 120);
ok(count($b) === 2, "líneas 3 y 5 -> dos bloques");

/* 5. Manual bloqueada queda fuera (no se marca ni se le quita foto) */
$b = cruces_continuo_agrupar([
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 46, 3, "2026-12-21 20:00:03", null, 1),
    cc(3, 46, 3, "2026-12-21 20:00:06"),
], 120);
ok(count($b) === 1 && $b[0]["ids"] === [1, 3], "el cruce manual no entra en el bloque");

/* 6. Principal: mejor caja corporal (válida y mayor área), aunque sea posterior */
$cajaPeq = [0.10, 0.10, 0.20, 0.30];
$cajaGrande = [0.10, 0.10, 0.40, 0.60];
$b = cruces_continuo_agrupar([
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 46, 3, "2026-12-21 20:00:05", $cajaPeq),
    cc(3, 46, 3, "2026-12-21 20:00:10", $cajaGrande),
], 120);
ok($b[0]["principal"] === 3, "principal = cruce con la caja corporal más grande");
ok($b[0]["continuaciones"] === [1, 2], "los demás son continuaciones");

/* 7. Fotos conservadas: top --max-fotos, el principal primero */
$rows = [
    cc(1, 46, 3, "2026-12-21 20:00:00"),
    cc(2, 46, 3, "2026-12-21 20:00:05", $cajaPeq),
    cc(3, 46, 3, "2026-12-21 20:00:10", $cajaGrande),
];
ok(cruces_continuo_ids_con_foto($b[0], $rows, 1) === [3],
    "max_fotos=1 conserva solo la foto del principal");
ok(cruces_continuo_ids_con_foto($b[0], $rows, 2) === [3, 2],
    "max_fotos=2 conserva las dos mejores");
ok(count(cruces_continuo_ids_con_foto($b[0], $rows, 0)) === 3,
    "max_fotos=0 = sin límite");

/* 8. Idempotencia de la agrupación: el principal no cambia al repetir */
$b2 = cruces_continuo_agrupar(array_map(static function ($r) {
    $r["continuacion_de"] = 3;
    return $r;
}, $rows), 120);
ok($b2[0]["principal"] === 3 && $b2[0]["continuaciones"] === [1, 2],
    "repetir la pasada da el mismo principal y las mismas continuaciones");

/* 9. Configuración por defecto */
require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
ok(defined("CONFIG_CRUCE_CONTINUO_S") && (int)CONFIG_CRUCE_CONTINUO_S === 120,
    "CONFIG_CRUCE_CONTINUO_S por defecto = 120 s");
ok(defined("CONFIG_CRUCE_MAX_FOTOS") && (int)CONFIG_CRUCE_MAX_FOTOS === 1,
    "CONFIG_CRUCE_MAX_FOTOS por defecto = 1");

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
