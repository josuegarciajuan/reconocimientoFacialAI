<?php

/*
 * Test puro de la ruta 3D (libs/rutas3d.php): estructura vacía y densificación
 * de eventos con tiempos por distancia y cotas (escaleras). No toca BD.
 * Ejecutar: php tests/rutas3d_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/rutas3d.php";

$fallos = 0;
$total = 0;

function ok(bool $cond, string $msg): void {
    global $fallos, $total;
    $total++;
    if ($cond) { echo "PASS  $msg\n"; } else { $fallos++; echo "FAIL  $msg\n"; }
}

// --- 1. Estructura vacía ---
$v = rutas3d_vacia();
ok($v["unidades"] === "m" && $v["eventos"] === [] && $v["camino"] === [], "1. rutas3d_vacia tiene forma correcta");

// --- 2. Densificación con camino (grafo con un punto intermedio) ---
$grafo = [
    "nodos" => [
        "camara:1" => ["x" => 0.0, "y" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 1],
        "camara:2" => ["x" => 10.0, "y" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 1],
    ],
    "ady" => [
        "camara:1" => [["nodo" => "camara:2", "sendero" => [
            "id" => 1, "origen_tipo" => "camara", "origen_id" => 1, "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[5.0, 3.0]], "_puntos_meta" => [["x" => 5.0, "z" => 3.0, "planta_id" => 1, "cota" => 0.0]],
            "_cotaA" => 0.0, "_cotaB" => 0.0,
        ]]],
        "camara:2" => [["nodo" => "camara:1", "sendero" => [
            "id" => 1, "origen_tipo" => "camara", "origen_id" => 1, "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[5.0, 3.0]], "_puntos_meta" => [["x" => 5.0, "z" => 3.0, "planta_id" => 1, "cota" => 0.0]],
            "_cotaA" => 0.0, "_cotaB" => 0.0,
        ]]],
    ],
];
$eventos = [
    ["t" => 1000, "tipo" => "estancia", "key" => "camara:1", "x" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 1],
    ["t" => 2000, "tipo" => "estancia", "key" => "camara:2", "x" => 10.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 1],
];
$d = rutas3d_densificar($eventos, $grafo);
ok($d["sin_trazar"] === 0, "2. Con camino: sin_trazar = 0");
ok(count($d["camino"]) >= 3, "2. Con camino: incluye puntos intermedios");
$inter = null;
foreach ($d["camino"] as $p) { if (abs($p["x"] - 5.0) < 1e-6 && abs($p["z"] - 3.0) < 1e-6) { $inter = $p; } }
ok($inter !== null, "2. El camino pasa por el punto del sendero (5,3)");
ok($inter && $inter["t"] > 1000 && $inter["t"] < 2000, "2. El tiempo del intermedio está entre los eventos");
$ts = array_column($d["camino"], "t");
$mono = true; for ($i = 1; $i < count($ts); $i++) { if ($ts[$i] < $ts[$i - 1]) { $mono = false; } }
ok($mono, "2. Tiempos monótonos en el camino");

// --- 3. Sin camino dibujado: recta marcada como sin_trazar ---
$eventos3 = [
    ["t" => 100, "tipo" => "estancia", "key" => "camara:9", "x" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 1],
    ["t" => 200, "tipo" => "estancia", "key" => "camara:8", "x" => 4.0, "z" => 4.0, "cota" => 0.0, "planta_id" => 1],
];
$d3 = rutas3d_densificar($eventos3, $grafo);
ok($d3["sin_trazar"] === 1, "3. Sin camino: sin_trazar = 1");
ok(count($d3["camino"]) === 2, "3. Sin camino: recta con solo 2 puntos (extremos)");

// --- 4. Escalera: cota intermedia entre 0 y 3 ---
$grafoEsc = [
    "nodos" => [
        "camara:a" => ["x" => 0.0, "y" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 0],
        "camara:b" => ["x" => 0.0, "y" => 5.0, "z" => 5.0, "cota" => 3.0, "planta_id" => 1],
    ],
    "ady" => [
        "camara:a" => [["nodo" => "camara:b", "sendero" => [
            "id" => 2, "origen_tipo" => "camara", "origen_id" => 1, "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[0.0, 2.5]], "_puntos_meta" => [["x" => 0.0, "z" => 2.5, "planta_id" => 1, "cota" => 1.5]],
            "_cotaA" => 0.0, "_cotaB" => 3.0,
        ]]],
        "camara:b" => [["nodo" => "camara:a", "sendero" => [
            "id" => 2, "origen_tipo" => "camara", "origen_id" => 1, "destino_tipo" => "camara", "destino_id" => 2,
            "puntos" => [[0.0, 2.5]], "_puntos_meta" => [["x" => 0.0, "z" => 2.5, "planta_id" => 1, "cota" => 1.5]],
            "_cotaA" => 0.0, "_cotaB" => 3.0,
        ]]],
    ],
];
$evEsc = [
    ["t" => 0, "tipo" => "estancia", "key" => "camara:a", "x" => 0.0, "z" => 0.0, "cota" => 0.0, "planta_id" => 0],
    ["t" => 100, "tipo" => "estancia", "key" => "camara:b", "x" => 0.0, "z" => 5.0, "cota" => 3.0, "planta_id" => 1],
];
$d4 = rutas3d_densificar($evEsc, $grafoEsc);
$cotaInter = null;
foreach ($d4["camino"] as $p) { if (abs($p["z"] - 2.5) < 1e-6) { $cotaInter = $p["cota"]; } }
ok($cotaInter !== null && $cotaInter > 0.0 && $cotaInter < 3.0, "4. Escalera: cota intermedia entre 0 y 3");

// --- 5. Sin eventos -> camino vacío ---
$d5 = rutas3d_densificar([], $grafo);
ok($d5["camino"] === [] && $d5["sin_trazar"] === 0, "5. Sin eventos: camino vacío");

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
