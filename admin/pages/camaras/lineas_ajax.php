<?php

/*
 * Cámaras en directo — líneas dibujadas de una cámara para el overlay del modal.
 *
 * GET ?camara=<id>
 * Respuesta:
 *   { "ok": true, "canvas": {"w": 750, "h": 562}, "lineas": [ ... ] }
 *
 * Las líneas se guardan en coordenadas del lienzo del trazador
 * (CANVAS_WIDTH × CANVAS_HEIGHT). El cliente las escala al recuadro real de la
 * imagen del stream usando esa misma referencia.
 *
 * Seguridad: solo se devuelven líneas de cámaras del local de la sesión.
 */

@session_start();
require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";

header("Content-Type: application/json; charset=utf-8");
header("Cache-Control: no-store, no-cache, must-revalidate");

$local_id = (int)($_SESSION["local_id"] ?? 0);
if ($local_id <= 0) {
    echo json_encode(["ok" => false, "error" => "no autenticado"]);
    exit;
}

$camara_id = (int)($_GET["camara"] ?? 0);
if ($camara_id <= 0) {
    echo json_encode(["ok" => false, "error" => "cámara inválida"]);
    exit;
}

$cam = DB::selectOne("SELECT id FROM camaras WHERE id = ? AND local_id = ?", [$camara_id, $local_id]);
if (!$cam) {
    echo json_encode(["ok" => false, "error" => "cámara no encontrada"]);
    exit;
}

$lineas = DB::select(
    "SELECT id, nombre, x1, y1, x2, y2
     FROM lineas
     WHERE camara_id = ? AND eliminada = 0
     ORDER BY id ASC",
    [$camara_id]
);

echo json_encode(
    [
        "ok" => true,
        "canvas" => ["w" => (int)CANVAS_WIDTH, "h" => (int)CANVAS_HEIGHT],
        "lineas" => array_map(static function ($l) {
            $nombre = (string)($l["nombre"] ?? "");
            if (function_exists("mb_check_encoding") && !mb_check_encoding($nombre, "UTF-8")) {
                $nombre = mb_convert_encoding($nombre, "UTF-8", "latin1");
            }
            return [
                "id" => (int)$l["id"],
                "nombre" => $nombre,
                "x1" => (float)$l["x1"],
                "y1" => (float)$l["y1"],
                "x2" => (float)$l["x2"],
                "y2" => (float)$l["y2"],
            ];
        }, $lineas),
    ],
    JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES
);
