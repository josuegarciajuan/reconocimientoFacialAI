<?php

/*
 * Test puro de la geometría de trayectos (libs/trayectos_geo.php) y del cálculo
 * de tramos en metros (libs/trayectos.php). No toca BD: usa datos sintéticos.
 * Ejecutar: php tests/trayectos_geo_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/trayectos_geo.php";
require_once __DIR__ . "/../libs/trayectos.php"; // solo trayectos_tramo_metros (sin BD en este test)
require_once __DIR__ . "/../libs/senderos_rutas.php";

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

function casi(float $a, float $b, float $tol = 1e-3): bool {
    return abs($a - $b) <= $tol;
}

// --- 1. Afinidad: croquis 1500x1130 -> mundo 24x16.5 con origen (85,65) ---
$pairs = [
    ["px" => [85, 65],    "world" => [0, 0]],
    ["px" => [1485, 65],  "world" => [24, 0]],
    ["px" => [85, 1065],  "world" => [0, 16.5]],
];
$af = trayectos_afinidad_fit($pairs);
[$x0, $z0] = trayectos_afinidad_aplicar($af, 85, 65);
ok(casi($x0, 0) && casi($z0, 0), "1. Afinidad: origen px(85,65) -> (0,0)");
[$x1, $z1] = trayectos_afinidad_aplicar($af, 1485, 65);
ok(casi($x1, 24) && casi($z1, 0), "1. Afinidad: px(1485,65) -> (24,0)");
[$x2, $z2] = trayectos_afinidad_aplicar($af, 85, 1065);
ok(casi($x2, 0) && casi($z2, 16.5, 0.01), "1. Afinidad: px(85,1065) -> (0,16.5)");

// --- 2. Ida y vuelta afinidad ---
$inv = trayectos_afinidad_invertir($af);
ok($inv !== null, "2. Afinidad invertible");
[$bx, $bz] = trayectos_afinidad_aplicar($inv, 12.0, 8.25);
ok(casi($bx, 785, 1) && casi($bz, 565, 1), "2. Inversa: mundo(12,8.25) -> px ~ (785,565)");

// --- 3. Lienzo -> croquis (x2) y vuelta ---
$plano2d = ["ancho" => 1500, "alto" => 1124];
[$cx, $cy] = trayectos_canvas_a_croquis(375, 281, $plano2d);
ok(casi($cx, 750) && casi($cy, 562), "3. Lienzo(375,281) -> croquis(750,562)");
[$rx, $ry] = trayectos_croquis_a_canvas(750, 562, $plano2d);
ok(casi($rx, 375) && casi($ry, 281), "3. Croquis(750,562) -> lienzo(375,281)");

// --- 4. canvas -> mundo compuesto ---
[$wx, $wz] = trayectos_canvas_a_mundo($af, $plano2d, 42.5, 32.5);
// croquis = (85,65) -> mundo (0,0)
ok(casi($wx, 0, 0.01) && casi($wz, 0, 0.01), "4. Lienzo(42.5,32.5) -> mundo(0,0)");

// --- 5. Punto en polígono ---
$cuadrado = [[0, 0], [10, 0], [10, 10], [0, 10]];
ok(trayectos_punto_en_poligono(5, 5, $cuadrado), "5. Punto (5,5) dentro del cuadrado");
ok(!trayectos_punto_en_poligono(15, 5, $cuadrado), "5. Punto (15,5) fuera del cuadrado");

// --- 6. Longitud de polilínea ---
$long = trayectos_longitud([[0, 0], [3, 4], [3, 8]]);
ok(casi($long, 9.0), "6. Longitud [[0,0],[3,4],[3,8]] = 9");

// --- 7. Afinidad degenerada (puntos colineales) -> identidad, no rompe ---
$afDeg = trayectos_afinidad_fit([["px" => [0, 0], "world" => [0, 0]], ["px" => [1, 1], "world" => [1, 1]], ["px" => [2, 2], "world" => [2, 2]]]);
[$dx, $dz] = trayectos_afinidad_aplicar($afDeg, 5, 7);
ok(is_finite($dx) && is_finite($dz), "7. Afinidad degenerada devuelve valores finitos");

// --- 8. Tramo en metros sobre un grafo sintético (A -> punto -> B) ---
$grafo = [
    "nodos" => [
        "camara:1" => ["tipo" => "camara", "ref_id" => 1, "x" => 0.0, "y" => 0.0, "z" => 0.0, "planta_id" => 1, "cota" => 0.0],
        "camara:2" => ["tipo" => "camara", "ref_id" => 2, "x" => 10.0, "y" => 0.0, "z" => 0.0, "planta_id" => 1, "cota" => 0.0],
    ],
    "ady" => [
        "camara:1" => [["nodo" => "camara:2", "sendero" => [
            "id" => 1, "origen_tipo" => "camara", "origen_id" => 1,
            "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[5.0, 3.0]],
            "_puntos_meta" => [["x" => 5.0, "z" => 3.0, "planta_id" => 1, "cota" => 0.0]],
            "_cotaA" => 0.0, "_cotaB" => 0.0,
        ]]],
        "camara:2" => [["nodo" => "camara:1", "sendero" => [
            "id" => 1, "origen_tipo" => "camara", "origen_id" => 1,
            "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[5.0, 3.0]],
            "_puntos_meta" => [["x" => 5.0, "z" => 3.0, "planta_id" => 1, "cota" => 0.0]],
            "_cotaA" => 0.0, "_cotaB" => 0.0,
        ]]],
    ],
];
$tramo = trayectos_tramo_metros($grafo, "camara:1", "camara:2");
ok(count($tramo) >= 1, "8. Tramo A->B devuelve al menos los puntos intermedios");
ok(isset($tramo[0]["x"]) && casi($tramo[0]["x"], 5.0), "8. Primer punto intermedio x=5");
ok(casi($tramo[0]["z"], 3.0), "8. Primer punto intermedio z=3 (sigue el sendero, no recta)");

// --- 9. Sin camino -> tramo vacío ---
$sinCamino = trayectos_tramo_metros($grafo, "camara:1", "camara:999");
ok($sinCamino === [], "9. Nodo inexistente -> tramo vacío");

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
