<?php

/*
 * Config · "Editar puertas" — AJAX (docs/specs/49-acceso-por-camaras-o-lineas.md).
 *
 *   GET  puertas_ajax.php?local=ID      -> configuración + cámaras (con snapshot) + líneas activas + avisos
 *   POST puertas_ajax.php  (JSON)       -> guarda {csrf, local, modo, camaras[], lineas[]}
 *
 * Solo administradores. Las líneas se devuelven en coordenadas del lienzo
 * CANVAS_WIDTH x CANVAS_HEIGHT (750x562), las mismas con las que se guardan.
 */

require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/security.php";
require_once __DIR__ . "/../../../libs/accesos.php";
require_once __DIR__ . "/../../../libs/snapshots.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";

@session_start();

header("Content-Type: application/json; charset=utf-8");
header("Cache-Control: no-store");

function puertas_salir(int $codigo, array $payload): void
{
    http_response_code($codigo);
    echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

if ((int)($_SESSION["admin"] ?? 0) !== 1) {
    puertas_salir(403, ["ok" => false, "error" => "Solo administradores."]);
}

$metodo = $_SERVER["REQUEST_METHOD"] ?? "GET";

if ($metodo === "POST") {
    $body = json_decode((string)file_get_contents("php://input"), true);
    if (!is_array($body)) {
        puertas_salir(400, ["ok" => false, "error" => "Datos inválidos."]);
    }
    $v = (string)($body["csrf"] ?? "");
    if ($v === "" || empty($_SESSION["rf_csrf"]) || !hash_equals((string)$_SESSION["rf_csrf"], $v)) {
        puertas_salir(419, ["ok" => false, "error" => "Sesión caducada o petición no válida."]);
    }
    $local_id = (int)($body["local"] ?? 0);
    $r = accesos_guardar_config($local_id, $body);
    puertas_salir($r["ok"] ? 200 : 422, [
        "ok" => $r["ok"],
        "error" => $r["errores"] ? implode(" ", $r["errores"]) : null,
        "avisos" => $r["avisos"],
        "ajuste_aforo" => $r["ajuste_aforo"],
    ]);
}

/* ---- GET: cargar ---- */
$local_id = (int)($_GET["local"] ?? 0);
$loc = DB::selectOne("SELECT id, nombre FROM locales WHERE id = ?", [$local_id]);
if (!$loc) {
    puertas_salir(404, ["ok" => false, "error" => "Local no encontrado."]);
}

$cfg = accesos_leer_config($local_id);

$camaras = [];
foreach (DB::select("SELECT id, descripcion, url_conexion FROM camaras WHERE local_id = ? ORDER BY orden ASC, id ASC", [$local_id]) as $c) {
    $cid = (int)$c["id"];
    $snap = snapshot_info($cid);
    if (!$snap["existe"] && (string)$c["url_conexion"] !== "") {
        snapshot_refrescar($cid, (string)$c["url_conexion"], 120);
    }
    $desc = (string)$c["descripcion"];
    if ($desc !== "" && function_exists("mb_check_encoding") && !mb_check_encoding($desc, "UTF-8")) {
        $desc = mb_convert_encoding($desc, "UTF-8", "latin1");
    }
    $nombre = camara_label($desc);
    $camaras[] = [
        "id" => $cid,
        "nombre" => $nombre !== "" ? $nombre : "Cámara " . $cid,
        "snapshot" => $snap["existe"] ? $snap["url"] . "?v=" . $snap["mtime"] : null,
        "sentido" => $cfg["camaras"][$cid] ?? "",
    ];
}

$lineas = [];
foreach (DB::select(
    "SELECT l.id, l.camara_id, l.nombre, l.x1, l.y1, l.x2, l.y2
       FROM lineas l JOIN camaras c ON c.id = l.camara_id
      WHERE c.local_id = ? AND COALESCE(l.eliminada, 0) = 0
      ORDER BY l.camara_id ASC, l.id ASC",
    [$local_id]
) as $l) {
    $lineas[] = [
        "id" => (int)$l["id"],
        "camara_id" => (int)$l["camara_id"],
        "nombre" => (string)($l["nombre"] ?: "Línea " . $l["id"]),
        "x1" => (float)$l["x1"], "y1" => (float)$l["y1"],
        "x2" => (float)$l["x2"], "y2" => (float)$l["y2"],
        "direccion_entrada" => $cfg["lineas"][(int)$l["id"]] ?? 0,
    ];
}

puertas_salir(200, [
    "ok" => true,
    "local" => ["id" => (int)$loc["id"], "nombre" => (string)$loc["nombre"]],
    "modo" => $cfg["modo"],
    "camaras" => $camaras,
    "lineas" => $lineas,
    "canvas" => ["w" => (int)CANVAS_WIDTH, "h" => (int)CANVAS_HEIGHT],
    "avisos" => accesos_avisos($cfg),
    "csrf" => rf_csrf_token(),
]);
