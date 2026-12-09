<?php

declare(strict_types=1);

/*
 * Lineas (cruces) — corrección manual de la persona asociada.
 *
 * Toda decisión manual queda bloqueada (`asociacion_bloqueada=1`) frente a la
 * reconciliación automática y deja rastro en `cruce_asignaciones_historial`.
 */

if (session_status() !== PHP_SESSION_ACTIVE) {
    @session_start();
}

require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/security.php";
require_once __DIR__ . "/../../../libs/cruces_personas.php";

header("Content-Type: application/json; charset=utf-8");

$local_id = rf_require_local_session();

try {
    rf_require_csrf();
} catch (Throwable $e) {
    http_response_code(403);
    echo json_encode(["ok" => false, "error" => "CSRF inválido"]);
    exit;
}

$accion = (string)($_POST["a"] ?? "");
$cruce_id = (int)($_POST["cruce_id"] ?? 0);
$motivo = trim((string)($_POST["motivo"] ?? ""));
$actor = isset($_SESSION["user"]) ? (string)$_SESSION["user"] : null;
if ($cruce_id <= 0) {
    http_response_code(400);
    echo json_encode(["ok" => false, "error" => "cruce inválido"]);
    exit;
}

switch ($accion) {
    case "asignar":
        $raw = $_POST["persona_id"] ?? "";
        $persona_id = ($raw === "" || (int)$raw <= 0) ? null : (int)$raw;
        $ok = cruces_asignar_manual(
            $cruce_id,
            $persona_id,
            (int)$local_id,
            $actor,
            $motivo !== "" ? $motivo : ($persona_id === null ? "Marcado como no identificable" : "Corrección manual")
        );
        if (!$ok) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cruce o persona no válidos"]);
            exit;
        }
        echo json_encode(["ok" => true]);
        break;

    case "liberar":
        $ok = cruces_liberar_manual(
            $cruce_id,
            (int)$local_id,
            $actor,
            $motivo !== "" ? $motivo : "Devuelto al modo automático"
        );
        if (!$ok) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cruce no válido"]);
            exit;
        }
        echo json_encode(["ok" => true]);
        break;

    default:
        http_response_code(400);
        echo json_encode(["ok" => false, "error" => "Acción no soportada"]);
        break;
}
