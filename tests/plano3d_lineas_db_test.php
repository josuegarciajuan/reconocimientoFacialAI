<?php
declare(strict_types=1);

/*
 * plano3d_lineas_db_test.php — guardar/leer/borrar líneas 3D contra BD real.
 *
 * Crea filas de prueba aisladas (local sintético = MAX(locales)+1000) y las
 * elimina siempre. Si las tablas del plano 3D no existen o no hay BD, se omite.
 * Ejecutar: php tests/plano3d_lineas_db_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/lineas3d.php";

$fallos = 0;
$total = 0;
function ok(bool $cond, string $msg): void
{
    global $fallos, $total;
    $total++;
    echo ($cond ? "PASS  " : "FAIL  ") . $msg . "\n";
    if (!$cond) {
        $fallos++;
    }
}

try {
    $x = DB::selectOne("SELECT 1 AS uno");
    $hay_bd = ($x !== null);
} catch (Throwable $e) {
    $hay_bd = false;
}

if (!$hay_bd || !lineas3d_tablas_ok()) {
    echo "SKIP  (sin BD o sin tablas plano3d_*)\n";
    exit(0);
}

$creados = ["camaras" => [], "lineas" => []];
$limpiar = function () use (&$creados): void {
    try {
        foreach ($creados["lineas"] as $id) {
            DB::execute("DELETE FROM plano3d_lineas WHERE linea_id = ?", [$id]);
            DB::execute("DELETE FROM lineas WHERE id = ?", [$id]);
        }
        foreach ($creados["camaras"] as $id) {
            DB::execute("DELETE FROM plano3d_camara_calib WHERE camara_id = ?", [$id]);
            DB::execute("DELETE FROM camaras WHERE id = ?", [$id]);
        }
    } catch (Throwable $e) {
        /* limpieza best-effort */
    }
};

try {
    $local = (int)(DB::selectOne("SELECT COALESCE(MAX(id),0)+1000 AS n FROM locales")["n"] ?? 0);
    $cam = DB::insert("INSERT INTO camaras (local_id, descripcion, x, y) VALUES (?, 'cam_test_plano3d', 1, 2)", [$local]);
    $creados["camaras"][] = $cam;
    $linea = DB::insert("INSERT INTO lineas (camara_id, nombre, x1, y1, x2, y2) VALUES (?, 'l_3d', 0, 0, 10, 10)", [$cam]);
    $creados["lineas"][] = $linea;

    // 1. Guardar una posición válida.
    $r = lineas3d_guardar_linea($local, $linea, [
        "ax" => 1.1, "az" => 2.2, "bx" => 3.3, "bz" => 4.4,
        "planta_id" => 1, "cota" => 0.0, "alto" => 2.0,
        "confianza" => 0.9, "estado" => "verificada", "origen" => "manual",
        "verificada_en" => date("Y-m-d H:i:s"),
    ]);
    ok(!empty($r["ok"]), "1. Guardar línea 3D");

    $fila = DB::selectOne("SELECT * FROM plano3d_lineas WHERE linea_id = ?", [$linea]);
    ok($fila && abs((float)$fila["ax"] - 1.1) < 1e-6 && $fila["estado"] === "verificada",
        "2. Persistencia de coordenadas y estado");

    // 2. Actualizar (upsert).
    $r2 = lineas3d_guardar_linea($local, $linea, [
        "ax" => 5.0, "az" => 6.0, "bx" => 7.0, "bz" => 8.0,
        "planta_id" => 1, "cota" => 0.0, "alto" => 2.0,
        "confianza" => 0.7, "estado" => "sin_verificar", "origen" => "auto",
    ]);
    $fila2 = DB::selectOne("SELECT * FROM plano3d_lineas WHERE linea_id = ?", [$linea]);
    ok(!empty($r2["ok"]) && abs((float)$fila2["ax"] - 5.0) < 1e-6 && $fila2["estado"] === "sin_verificar",
        "3. Upsert actualiza la misma fila (sin duplicar)");

    // 3. Aislamiento: otro local no ve ni puede guardar sobre esta línea.
    $otro = $local + 1;
    $r3 = lineas3d_guardar_linea($otro, $linea, [
        "ax" => 0, "az" => 0, "bx" => 1, "bz" => 1,
        "planta_id" => 1, "cota" => 0, "alto" => 2,
    ]);
    ok(empty($r3["ok"]), "4. No se guarda una línea de otro local");
    $lineas_otro = lineas3d_datos_local($otro);
    ok(count($lineas_otro) === 0, "5. lineas3d_datos_local aísla por local");

    // 4. Coordenada inválida rechazada.
    $r4 = lineas3d_guardar_linea($local, $linea, [
        "ax" => "no", "az" => 0, "bx" => 1, "bz" => 1,
        "planta_id" => 1, "cota" => 0, "alto" => 2,
    ]);
    ok(empty($r4["ok"]), "6. Coordenada no numérica rechazada");

    // 5. Calibración por cámara (upsert).
    ok(lineas3d_calib_guardar($local, $cam, [
        "planta_id" => 1, "pitch" => 25.0, "fov_h" => 70.0, "fov_v" => 45.0,
        "cam_x" => 1, "cam_z" => 2, "cam_alto" => 2.4, "cam_rumbo" => 90,
        "maqueta_hash" => "abc", "confianza" => 0.5,
    ]), "7. Guardar calibración óptica");
    $cal = lineas3d_calib_local($local);
    ok(isset($cal[$cam]) && abs((float)$cal[$cam]["pitch"] - 25.0) < 1e-6, "8. Calibración recuperable");

    // 6. Borrar devuelve la línea a pendiente (sin fila).
    ok(lineas3d_borrar_linea($local, $linea), "9. Borrar posición 3D");
    $borrada = DB::selectOne("SELECT id FROM plano3d_lineas WHERE linea_id = ?", [$linea]);
    ok($borrada === null, "10. La fila 3D desaparece");

    $limpiar();
} catch (Throwable $e) {
    $limpiar();
    ok(false, "EXCEPCIÓN: " . $e->getMessage());
    echo "\n{$total} comprobaciones, {$fallos} fallos\n";
    exit(1);
}

echo "\n{$total} comprobaciones, {$fallos} fallos\n";
exit($fallos ? 1 : 0);
