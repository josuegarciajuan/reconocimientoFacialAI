<?php

/*
 * admin/api_camaras_lab.php — catálogo de cámaras encendidas para el banco
 * visual de JosVision (/rf/lab).
 *
 * Lo consultan el navegador del operador en cada instancia:
 *   /rf/admin/api_camaras_lab.php    (instancia laboral, login propio)
 *   /ojos/admin/api_camaras_lab.php  (instancia ojos, tras panel-gate)
 *
 * Autenticación: la misma de la instancia (rf_auth_mode_gate() o sesión de
 * panel con `$_SESSION["user"]`). Solo devuelve cámaras reales y encendidas
 * (`sistema = 0 AND encendida = 1`), con id, nombre, instancia y URL MJPEG
 * relativa firmada. Nunca devuelve `url_conexion`, RTSP ni credenciales.
 */

@session_start();

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../libs/auth.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/live_camara.php";
require_once __DIR__ . "/../libs/camaras_lab.php";

header("Content-Type: application/json; charset=utf-8");
header("Cache-Control: no-store, no-cache, must-revalidate");
header("Pragma: no-cache");
header("X-Content-Type-Options: nosniff");

function rf_camaras_lab_json(int $status, array $body): void
{
    http_response_code($status);
    echo json_encode($body, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

if (rf_auth_mode_gate()) {
    if (!rf_gate_authenticated()) {
        rf_camaras_lab_json(403, [
            "error" => ["code" => "GATE_REQUIRED", "message" => "Acceso restringido al panel"],
        ]);
    }
    rf_gate_start_session();
} elseif (empty($_SESSION["user"])) {
    rf_camaras_lab_json(401, [
        "error" => ["code" => "AUTH_REQUIRED", "message" => "Inicia sesión en el panel para listar las cámaras"],
    ]);
}

try {
    $rows = DB::select(
        "SELECT id, descripcion FROM camaras
         WHERE sistema = 0 AND encendida = 1
         ORDER BY local_id ASC, orden ASC, id ASC"
    );
} catch (Throwable $e) {
    rf_camaras_lab_json(500, [
        "error" => ["code" => "DB_ERROR", "message" => "No se pudo leer el catálogo de cámaras"],
    ]);
}

$cameras = [];
foreach ($rows as $row) {
    $camara_id = (int)($row["id"] ?? 0);
    if ($camara_id <= 0) {
        continue;
    }
    $cameras[] = rf_camaras_lab_item(
        $row,
        defined("RF_INSTANCE") ? (string)RF_INSTANCE : "laboral",
        defined("RF_BASE_PATH") ? (string)RF_BASE_PATH : "/",
        token_live_camara($camara_id)
    );
}

rf_camaras_lab_json(200, [
    "schema" => "rf.cameras-lab/1",
    "instance" => defined("RF_INSTANCE") ? (string)RF_INSTANCE : "laboral",
    "cameras" => $cameras,
]);
