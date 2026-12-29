<?php

/*
 * Caminos — AJAX del player y del listado de rutas por sesiones.
 *   a=2: nodos entre dos cámaras (legacy, se mantiene).
 *   a=3: legado (?a=3&inicio_id=N); resuelve la SESIÓN que contiene esa
 *        estancia y responde con el contrato nuevo (+ legacy:true).
 *   a=4: regenerar el avatar de una persona (JSON POST {persona_id}).
 *   a=5: maqueta 3D del local (para el reproductor 3D).
 *   a=6: detalle de una ruta (?a=6&ruta_id=N).
 *   a=7: detalle de la ruta que contiene una evidencia
 *        (?a=7&estancia_id=N o ?a=7&tipo=cruce&cruce_id=N).
 *
 * Contrato de a=6 / a=7 / a=3:
 *   {ok:true, ruta:{...detalle de rutas_detalle() + avatar...},
 *    avatar:"<url o ''>", lineas_plano:[...], [evidencia:{tipo,id,instante,indice}]}
 * Todo queda acotado a $_SESSION["local_id"]: una ruta de otro local => 404.
 */

require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/rutas.php";
require_once __DIR__ . "/../../../libs/rutas3d.php";
require_once __DIR__ . "/../../../libs/rutas_sesiones.php";
require_once __DIR__ . "/../../../libs/trayectoria.php";
require_once __DIR__ . "/../../../libs/lineas_plano.php";
require_once __DIR__ . "/../../../libs/avatars.php";
require_once __DIR__ . "/../../../libs/planos.php";
require_once __DIR__ . "/../../../libs/plano3d.php";

/** Procesa la cola de recálculo del local sin tumbar el endpoint si falla. */
function rutas_ajax_procesar_pendientes(int $local_id, int $limite = 50): void
{
    if ($local_id <= 0) {
        return;
    }
    try {
        rutas_procesar_pendientes($local_id, $limite);
    } catch (Throwable $e) {
        error_log("[rutas acciones_ajax] procesar pendientes local $local_id: " . $e->getMessage());
    }
}

/**
 * Payload común de a=6/a=7/a=3: detalle de la ruta + avatar + líneas del plano.
 */
function rutas_ajax_payload(int $local_id, array $ruta): array
{
    $persona_id = (int)($ruta["persona"]["id"] ?? 0);
    $avatar = $persona_id > 0 ? rutas_avatar_url($persona_id) : "";
    $ruta["avatar"] = $avatar;
    return [
        "ok" => true,
        "ruta" => $ruta,
        "avatar" => $avatar,
        "lineas_plano" => lineas_plano_del_local($local_id),
    ];
}

/**
 * Localiza la evidencia dentro del detalle y devuelve {tipo,id,instante,indice}.
 * `indice` es la posición del evento de PRIMER NIVEL en `ruta.eventos` (para un
 * cruce anidado es la estancia que lo contiene). -1 si no se encuentra.
 */
function rutas_ajax_evidencia(array $ruta, string $tipo, int $id): array
{
    $eventos = isset($ruta["eventos"]) && is_array($ruta["eventos"]) ? $ruta["eventos"] : [];
    $indice = -1;
    $instante = "";
    foreach ($eventos as $i => $ev) {
        if (!is_array($ev)) {
            continue;
        }
        $tipo_ev = (string)($ev["tipo"] ?? "");
        if ($tipo === "estancia" && $tipo_ev === "estancia" && (int)($ev["id"] ?? 0) === $id) {
            $indice = (int)$i;
            $instante = (string)($ev["inicio"] ?? "");
            break;
        }
        if ($tipo === "cruce") {
            if ($tipo_ev === "cruce" && (int)($ev["id"] ?? 0) === $id) {
                $indice = (int)$i;
                $instante = (string)($ev["instante"] ?? "");
                break;
            }
            foreach (($ev["cruces_anidados"] ?? []) as $anidado) {
                if (is_array($anidado)
                    && (string)($anidado["tipo"] ?? "") === "cruce"
                    && (int)($anidado["id"] ?? 0) === $id) {
                    $indice = (int)$i;
                    $instante = (string)($anidado["instante"] ?? "");
                    break 2;
                }
            }
        }
    }
    return ["tipo" => $tipo, "id" => $id, "instante" => $instante, "indice" => $indice];
}

@session_start();
$local_id = (int)($_SESSION["local_id"] ?? 0);

switch ($_GET["a"] ?? "") {
    case "2":
        $camara_id1 = (int)$_GET["camara_id1"];
        $camara_id2 = (int)$_GET["camara_id2"];
        $rows = DB::select(
            "SELECT x, y FROM nodos WHERE (camara_id1 = ? AND camara_id2 = ?) OR (camara_id1 = ? AND camara_id2 = ?) ORDER BY orden ASC",
            [$camara_id1, $camara_id2, $camara_id2, $camara_id1]
        );
        $return = [];
        foreach ($rows as $r) {
            $return[] = $r["x"] . "," . $r["y"];
        }
        echo implode(";;;", $return);
        break;

    case "3": // legado: sesión que contiene la estancia (GET: ?a=3&inicio_id=N)
        header("Content-Type: application/json; charset=utf-8");
        $inicio_id = (int)($_GET["inicio_id"] ?? 0);
        rutas_ajax_procesar_pendientes($local_id);
        $ruta = $inicio_id > 0
            ? rutas_sesion_de_evidencia($local_id, "estancia", $inicio_id)
            : null;
        if (!$ruta) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "ruta no encontrada"]);
            break;
        }
        $json = rutas_ajax_payload($local_id, $ruta);
        $json["legacy"] = true;
        $json["inicio_id"] = $inicio_id;
        $json["persona_id"] = (int)($ruta["persona"]["id"] ?? 0);
        echo json_encode($json, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "5": // maqueta 3D del local (para el reproductor 3D)
        header("Content-Type: application/json; charset=utf-8");
        $maqueta = plano3d_cargar($local_id);
        echo json_encode([
            "ok" => (bool)$maqueta,
            "maqueta" => $maqueta,
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "4": // regenerar avatar (JSON POST {persona_id})
        header("Content-Type: application/json; charset=utf-8");
        $body = json_decode((string)file_get_contents("php://input"), true);
        $persona_id = (int)($body["persona_id"] ?? 0);
        if ($persona_id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "persona inválida"]);
            break;
        }
        $fotos = avatar_fotos_candidatas($persona_id);
        $res = avatar_generar($persona_id, $fotos);
        echo json_encode([
            "ok"     => $res["ok"],
            "estado" => $res["estado"],
            "png"    => avatar_url($persona_id),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "6": // detalle de una ruta por id (GET: ?a=6&ruta_id=N)
        header("Content-Type: application/json; charset=utf-8");
        $ruta_id = (int)($_GET["ruta_id"] ?? 0);
        rutas_ajax_procesar_pendientes($local_id);
        $ruta = $ruta_id > 0 ? rutas_detalle($local_id, $ruta_id) : null;
        if (!$ruta) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "ruta no encontrada"]);
            break;
        }
        echo json_encode(rutas_ajax_payload($local_id, $ruta), JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "7": // detalle por evidencia (GET: ?a=7&estancia_id=N | &tipo=cruce&cruce_id=N)
        header("Content-Type: application/json; charset=utf-8");
        $estancia_id = (int)($_GET["estancia_id"] ?? 0);
        $cruce_id = (int)($_GET["cruce_id"] ?? 0);
        $tipo = (string)($_GET["tipo"] ?? "");
        if ($estancia_id > 0 && ($tipo !== "cruce" || $cruce_id <= 0)) {
            $tipo = "estancia";
            $evidencia_id = $estancia_id;
        } elseif ($cruce_id > 0) {
            $tipo = "cruce";
            $evidencia_id = $cruce_id;
        } else {
            $tipo = "estancia";
            $evidencia_id = 0;
        }
        rutas_ajax_procesar_pendientes($local_id);
        $ruta = $evidencia_id > 0
            ? rutas_sesion_de_evidencia($local_id, $tipo, $evidencia_id)
            : null;
        if (!$ruta) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "ruta no encontrada"]);
            break;
        }
        $json = rutas_ajax_payload($local_id, $ruta);
        $json["evidencia"] = rutas_ajax_evidencia($ruta, $tipo, $evidencia_id);
        echo json_encode($json, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    default:
        break;
}
