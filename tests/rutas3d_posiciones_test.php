<?php

/*
 * Test puro de las posiciones 3D de las rutas (sin BD):
 *   - extracción de cámaras de la maqueta (posición + cota de su planta);
 *   - corrección de marco del grafo (afinidad mundo-viejo -> mundo-maqueta);
 *   - reproyección de nodos y senderos;
 *   - las marcas inicio/fin de una estancia no suman «sin_trazar».
 *
 * Ejecutar: php tests/rutas3d_posiciones_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/trayectos.php";
require_once __DIR__ . "/../libs/rutas3d.php";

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

function casi(float $a, float $b, float $tol = 0.01): bool
{
    return abs($a - $b) <= $tol;
}

/* ------------------------------------------------------------------ */
/* 1. Cámaras de la maqueta                                           */
/* ------------------------------------------------------------------ */
$maqueta = [
    "plano2d" => ["ancho" => 750, "alto" => 562],
    "plantas" => [
        [
            "id" => 0, "cota" => 0.0, "contorno" => [[0, 0], [20, 0], [20, 20], [0, 20]],
            "camaras" => [
                ["id" => 1, "x" => 10.0, "z" => 10.0, "nombre" => "Puerta"],
                ["id" => 2, "x" => 20.0, "z" => 10.0, "nombre" => "Pasillo"],
                ["id" => 3, "x" => 10.0, "z" => 20.0, "nombre" => "Fondo"],
                ["id" => 4, "x" => 20.0, "z" => 20.0, "nombre" => "Salida"],
            ],
        ],
        [
            "id" => 1, "cota" => 3.0, "contorno" => [[0, 0], [20, 0], [20, 20], [0, 20]],
            "camaras" => [
                ["id" => 10, "x" => 5.0, "z" => 6.0, "nombre" => "Arriba"],
                ["id" => 11, "x" => 0.0, "z" => 0.0, "nombre" => "Esquina"], // sin posición útil
            ],
        ],
    ],
];

$cams = trayectos_camaras_maqueta($maqueta);
ok(count($cams) === 6, "1. Se indexan las 6 cámaras de la maqueta");
ok(isset($cams[1]) && casi($cams[1]["x"], 10.0) && casi($cams[1]["z"], 10.0), "1. Cam 1 en su posición");
ok(isset($cams[10]) && (int)$cams[10]["planta_id"] === 1 && casi($cams[10]["cota"], 3.0), "1. Cam 10 en planta 1, cota 3");

/* ------------------------------------------------------------------ */
/* 2. Corrección de marco (afinidad)                                  */
/* ------------------------------------------------------------------ */
// Afinidad identidad y plano 2D 1:1 -> canvas == mundo viejo.
$af_ident = ["a" => 1.0, "b" => 0.0, "c" => 0.0, "d" => 0.0, "e" => 1.0, "f" => 0.0];
$plano = trayectos_plano2d($maqueta);
// En la BD (lienzo 2D) las cámaras están 8 m a la derecha y 7 m abajo en el
// marco viejo; en la maqueta están en (10,10)..(20,20). Corrección esperada:
// restar (8, 7) en x/z.
$camarasDb = [
    1 => ["x" => 98.0, "y" => 87.0],
    2 => ["x" => 108.0, "y" => 87.0],
    3 => ["x" => 98.0, "y" => 97.0],
    4 => ["x" => 108.0, "y" => 97.0],
];
$corr = trayectos_correccion_por_camaras($maqueta, $af_ident, $plano, $camarasDb);
ok(is_array($corr), "2. Con 4 cámaras se obtiene una corrección afín");
if (is_array($corr)) {
    [$x1, $z1] = trayectos_afinidad_aplicar($corr, 98.0, 87.0);
    ok(casi((float)$x1, 10.0) && casi((float)$z1, 10.0), "2. La corrección lleva la cam 1 a (10,10)");
    [$x4, $z4] = trayectos_afinidad_aplicar($corr, 108.0, 97.0);
    ok(casi((float)$x4, 20.0) && casi((float)$z4, 20.0), "2. La corrección lleva la cam 4 a (20,20)");
}

// Con menos de 3 pares no se corrige.
$pocas = [1 => ["x" => 98.0, "y" => 87.0], 2 => ["x" => 108.0, "y" => 87.0]];
ok(trayectos_correccion_por_camaras($maqueta, $af_ident, $plano, $pocas) === null, "2. Con 2 pares -> null");
// Cámaras sin colocar en el lienzo (0,0) no cuentan.
$cero = $camarasDb;
$cero[4] = ["x" => 0.0, "y" => 0.0];
$c3 = trayectos_correccion_por_camaras($maqueta, $af_ident, $plano, $cero);
ok(is_array($c3), "2. Las cámaras en (0,0) se ignoran pero quedan 3 pares");
$solo_cero = [1 => ["x" => 0.0, "y" => 0.0], 2 => ["x" => 0.0, "y" => 0.0], 3 => ["x" => 0.0, "y" => 0.0]];
ok(trayectos_correccion_por_camaras($maqueta, $af_ident, $plano, $solo_cero) === null, "2. Todas en (0,0) -> null");

/* ------------------------------------------------------------------ */
/* 3. Reproyección de nodos y grafo                                   */
/* ------------------------------------------------------------------ */
if (is_array($corr)) {
    $nodos = [
        "camara:1" => ["x" => 98.0, "z" => 87.0, "planta_id" => 0, "cota" => 0.0],
        "camara:2" => ["x" => 108.0, "z" => 87.0, "planta_id" => 0, "cota" => 0.0],
    ];
    $nodos2 = rutas3d_reproyectar_nodos($nodos, $corr, $maqueta);
    ok(casi((float)$nodos2["camara:1"]["x"], 10.0) && casi((float)$nodos2["camara:1"]["z"], 10.0), "3. Nodo reproyectado a la maqueta");

    $sendero = [
        "id" => 1,
        "puntos" => [[103.0, 87.0]],
        "_puntos_meta" => [["x" => 103.0, "z" => 87.0, "planta_id" => 0, "cota" => 0.0]],
        "_cotaA" => 0.0,
        "_cotaB" => 0.0,
    ];
    $grafo = [
        "nodos" => $nodos,
        "ady" => [
            "camara:1" => [["nodo" => "camara:2", "sendero" => $sendero]],
            "camara:2" => [["nodo" => "camara:1", "sendero" => $sendero]],
        ],
    ];
    $g2 = rutas3d_reproyectar_grafo($grafo, $corr, $maqueta);
    $pm = $g2["ady"]["camara:1"][0]["sendero"]["_puntos_meta"][0];
    ok(casi((float)$pm["x"], 15.0) && casi((float)$pm["z"], 10.0), "3. Punto de sendero reproyectado (15,10)");
    ok(casi((float)$g2["nodos"]["camara:2"]["y"], 10.0), "3. El nodo mantiene y = z para el Dijkstra");
}

/* ------------------------------------------------------------------ */
/* 3b. Los nodos de cámara van EXACTOS a la cámara de la maqueta      */
/* ------------------------------------------------------------------ */
if (is_array($corr)) {
    $camMaq = trayectos_camaras_maqueta($maqueta);
    $nodosSnap = ["camara:1" => ["x" => 98.0, "z" => 87.0, "planta_id" => 0, "cota" => 0.0]];
    $snap = rutas3d_reproyectar_nodos($nodosSnap, $corr, $maqueta, $camMaq);
    ok(casi((float)$snap["camara:1"]["x"], 10.0) && casi((float)$snap["camara:1"]["z"], 10.0), "3b. Nodo camara:1 clavado en la maqueta");
    $gSnap = ["nodos" => $nodosSnap, "ady" => []];
    $gSnap = rutas3d_reproyectar_grafo($gSnap, $corr, $maqueta, $camMaq);
    ok(casi((float)$gSnap["nodos"]["camara:1"]["y"], 10.0), "3b. El nodo del grafo también queda clavado (y = z)");
}

/* ------------------------------------------------------------------ */
/* 4. Paradas: las dos marcas de una estancia no cuentan como sin_trazar */
/* ------------------------------------------------------------------ */
$ev = [
    ["t" => 1000, "tipo" => "estancia", "key" => null, "x" => 10.0, "z" => 10.0, "cota" => 3.0, "planta_id" => 1],
    ["t" => 1060, "tipo" => "estancia", "key" => null, "x" => 10.0, "z" => 10.0, "cota" => 3.0, "planta_id" => 1],
];
$d = rutas3d_densificar($ev, ["ady" => []]);
ok($d["sin_trazar"] === 0, "4. Inicio y fin en el mismo punto no suman sin_trazar");
ok(count($d["camino"]) === 2, "4. Camino con la marca de inicio y la de fin");

$ev2 = [
    ["t" => 1000, "tipo" => "estancia", "key" => null, "x" => 10.0, "z" => 10.0, "cota" => 3.0, "planta_id" => 1],
    ["t" => 1200, "tipo" => "estancia", "key" => null, "x" => 20.0, "z" => 10.0, "cota" => 3.0, "planta_id" => 1],
];
$d2 = rutas3d_densificar($ev2, ["ady" => []]);
ok($d2["sin_trazar"] === 1, "4. Cambio de punto sin trayecto -> sin_trazar = 1");
ok(count($d2["camino"]) === 2, "4. Sin trayecto: recta de 2 puntos");

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
