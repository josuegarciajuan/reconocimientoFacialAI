<?php

/*
 * Test de la mecánica de migración 2D->metros (libs/trayectos.php).
 * Usa un local de prueba aislado (999999) y una maqueta sintética en un
 * directorio temporal (RF_PLANOS_DIR). No toca datos de locales reales:
 * inserta filas temporales y las borra al terminar.
 * Ejecutar: php tests/trayectos_migracion_test.php   (exit 0 = OK)
 */

$fallos = 0;
$total = 0;
function ok(bool $cond, string $msg): void {
    global $fallos, $total;
    $total++;
    if ($cond) { echo "PASS  $msg\n"; } else { $fallos++; echo "FAIL  $msg\n"; }
}

$local = 999999;
$dir = sys_get_temp_dir() . "/rf_trayectos_test_" . getmypid();
@mkdir($dir, 0777, true);
$maqueta = [
    "version" => 1, "local_id" => $local, "nombre" => "test", "unidades" => "m",
    "escala_px_m" => 1.0,
    "plano2d" => ["archivo" => "", "ancho" => 750, "alto" => 562],
    "plantas" => [[
        "id" => 1, "nombre" => "P", "cota" => 0, "alto" => 2.7,
        "contorno" => [[0, 0], [20, 0], [20, 14], [0, 14]],
        "salas" => [], "muros" => [], "puertas" => [], "escaleras" => [], "mobiliario" => [],
        "camaras" => [
            ["id" => 1, "num" => 1, "nombre" => "A", "x" => 2, "z" => 2, "alto" => 2.4, "rumbo" => 0, "fov" => 68, "alcance" => 6, "plano_px" => [2, 2]],
            ["id" => 2, "num" => 2, "nombre" => "B", "x" => 18, "z" => 2, "alto" => 2.4, "rumbo" => 0, "fov" => 68, "alcance" => 6, "plano_px" => [18, 2]],
            ["id" => 3, "num" => 3, "nombre" => "C", "x" => 2, "z" => 12, "alto" => 2.4, "rumbo" => 0, "fov" => 68, "alcance" => 6, "plano_px" => [2, 12]],
        ],
    ]],
];
file_put_contents($dir . "/plano3d_" . $local . ".json", json_encode($maqueta));
putenv("RF_PLANOS_DIR=" . $dir);

require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/trayectos.php";

$sid = 0;
try {
    // Limpieza de restos de una ejecución anterior.
    DB::execute("DELETE FROM senderos_puntos WHERE sendero_id IN (SELECT id FROM senderos WHERE local_id = ?)", [$local]);
    DB::execute("DELETE FROM senderos WHERE local_id = ?", [$local]);

    // Sendero temporal con 2 puntos (px del lienzo), dentro del contorno.
    $sid = DB::insert(
        "INSERT INTO senderos (local_id, origen_tipo, origen_id, destino_tipo, destino_id, estilo, nombre) VALUES (?, 'camara', 1, 'camara', 2, 'recto', 'tmp')",
        [$local]
    );
    DB::execute("INSERT INTO senderos_puntos (sendero_id, x, y, orden) VALUES (?, 5, 5, 0)", [$sid]);
    DB::execute("INSERT INTO senderos_puntos (sendero_id, x, y, orden) VALUES (?, 10, 6, 1)", [$sid]);

    // 1. La maqueta se carga desde el directorio temporal.
    ok(trayectos_maqueta($local) !== null, "1. Maqueta sintética cargada");

    // 2. Vista previa: no escribe, cuenta el sendero.
    $prev = trayectos_migrar_preview($local);
    ok($prev["ok"] === true, "2. Preview ok");
    ok($prev["total"] === 1, "2. Preview: 1 sendero");
    ok($prev["migrables"] === 1, "2. Preview: migrable (puntos dentro del contorno)");
    $sinMigrar = DB::selectOne("SELECT COUNT(*) n FROM senderos_puntos WHERE sendero_id = ? AND x_m IS NOT NULL", [$sid]);
    ok((int)$sinMigrar["n"] === 0, "2. Preview NO escribe x_m");

    // 3. Aplicar: escribe x_m/z_m y marca origen.
    $app = trayectos_migrar_aplicar($local);
    ok($app["ok"] === true && $app["senderos"] === 1, "3. Aplicar: 1 sendero migrado");
    $mig = DB::selectOne("SELECT COUNT(*) n FROM senderos_puntos WHERE sendero_id = ? AND x_m IS NOT NULL AND z_m IS NOT NULL", [$sid]);
    ok((int)$mig["n"] === 2, "3. Aplicar: 2 puntos con x_m/z_m");
    $origen = DB::selectOne("SELECT origen, lote_migracion FROM senderos WHERE id = ?", [$sid]);
    ok($origen["origen"] === "migrado_2d", "3. Aplicar: origen = migrado_2d");

    // 4. Borrar migrados: limpia columnas métricas, NO borra el sendero.
    $bor = trayectos_migrar_borrar($local);
    ok($bor["ok"] === true && $bor["senderos"] === 1, "4. Borrar: 1 sendero deshecho");
    $limpio = DB::selectOne("SELECT COUNT(*) n FROM senderos_puntos WHERE sendero_id = ? AND x_m IS NOT NULL", [$sid]);
    ok((int)$limpio["n"] === 0, "4. Borrar: x_m nulos otra vez");
    $sigue = DB::selectOne("SELECT COUNT(*) n FROM senderos WHERE id = ?", [$sid]);
    ok((int)$sigue["n"] === 1, "4. Borrar: el sendero 2D sigue existiendo");
    $origen2 = DB::selectOne("SELECT origen FROM senderos WHERE id = ?", [$sid]);
    ok($origen2["origen"] === "manual", "4. Borrar: origen vuelve a manual");

    // 5. Preview sin maqueta (local sin JSON) -> ok=false, sin romper.
    $prevSin = trayectos_migrar_preview(999998);
    ok($prevSin["ok"] === false, "5. Preview sin maqueta: ok=false");
} finally {
    if ($sid > 0) {
        DB::execute("DELETE FROM senderos_puntos WHERE sendero_id = ?", [$sid]);
        DB::execute("DELETE FROM senderos WHERE id = ?", [$sid]);
    }
    @unlink($dir . "/plano3d_" . $local . ".json");
    @rmdir($dir);
}

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
