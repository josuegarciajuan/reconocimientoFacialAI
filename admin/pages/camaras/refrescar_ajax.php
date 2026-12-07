<?php

/*
 * Cámaras en directo — botón "Reintentar" de una tarjeta sin señal.
 *
 * GET ?camara=<id>
 * Lanza dofoto.py en segundo plano (con flock y ventana de frescura) si el
 * snapshot falta o está viejo. Valida que la cámara pertenezca al local de la
 * sesión para no permitir lanzar procesos sobre cámaras ajenas.
 */

@session_start();
require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/snapshots.php";

header("Content-Type: application/json; charset=utf-8");
header("Cache-Control: no-store, no-cache, must-revalidate");

$local_id = (int)($_SESSION["local_id"] ?? 0);
if ($local_id <= 0) {
    echo json_encode(["ok" => false, "error" => "no autenticado"]);
    exit;
}

$camara_id = (int)($_GET["camara"] ?? 0);
$cam = DB::selectOne(
    "SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
    [$camara_id, $local_id]
);
if (!$cam) {
    echo json_encode(["ok" => false, "error" => "cámara no encontrada"]);
    exit;
}

snapshot_refrescar((int)$cam["id"], (string)($cam["url_conexion"] ?? ""), 0);

echo json_encode(["ok" => true]);
