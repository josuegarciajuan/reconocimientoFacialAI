<?php

/*
 * admin/pages/config/plano3d/lineas_ajax.php — Líneas de vigilancia en el 3D (v2).
 *
 * Operaciones (GET/POST):
 *   a=listar                      → líneas + calibraciones + resumen del local
 *   a=preparar                    → (re)calcula la geometría de las líneas
 *                                    pendientes o con algoritmo antiguo y crea
 *                                    fotogramas de referencia por cámara
 *   a=calibrar_camara (JSON POST) → {camara, puntos:[{img:[u,v], world:[x,z]}]}
 *                                    calibración asistida suelo↔imagen; guarda la
 *                                    homografía y recalcula las líneas de esa cámara
 *   a=verificar&camara=N          → comprueba si la cámara se movió; NO altera la
 *                                    geometría ni inventa confianza
 *   a=guardar    (JSON POST)      → corrección manual {linea_id, ax,az,bx,bz,...}
 *   a=recalibrar (JSON POST)      → {linea_id} borra geometría; {camara} borra
 *                                    calibración+referencia y vuelve a pendiente
 *
 *   --- v3: autoubicación de cámaras contra el directo ---
 *   a=autocalib_lanzar   (JSON POST) → {camaras:[...]} (vacío = todas)
 *   a=autocalib_estado               → progreso, borradores y ajustes del local
 *   a=autocalib_cancelar (POST)      → marca de cancelación cooperativa
 *   a=autocalib_borradores           → borradores pendientes y aplicadas
 *   a=autocalib_img&id&tipo          → JPEG de previsualización (actual|propuesta)
 *   a=autocalib_aplicar  (JSON POST) → {borrador_id} aplica pose y recalcula
 *   a=autocalib_descartar(JSON POST) → {borrador_id}
 *   a=autocalib_revertir (JSON POST) → {camara} vuelve a la calibración previa
 *   a=autocalib_ajustes  (GET/POST)  → modo revisar|auto|avisar y umbrales
 *
 *   --- v3: calibración manual contra la maqueta 3D ---
 *   a=frame&camara=N[&fresco=1]      → JPEG del fotograma para marcar puntos
 *   a=calibrar_vista_previa (JSON)   → homografía provisional + residuos por par
 *   a=calibrar_sugerir&camara=N      → puntos de referencia de la maqueta
 *   a=calibrar_resolver     (JSON)   → pose por PnP desde puntos arrastrados
 *
 * Seguridad: toda operación se acota al `local_id` de la sesión; cámaras y
 * líneas ajenas responden 404. Nunca se expone la URL RTSP.
 */

@session_start();
require_once __DIR__ . "/../../../../config/rutas.php";
require_once __DIR__ . "/../../../../libs/db.php";
require_once __DIR__ . "/../../../../libs/plano3d.php";
require_once __DIR__ . "/../../../../libs/snapshots.php";
require_once __DIR__ . "/../../../../libs/lineas3d.php";
require_once __DIR__ . "/../../../../libs/lineas3d_geo.php";

header("Content-Type: application/json; charset=utf-8");
header("Cache-Control: no-store");

$local = (int)($_SESSION["local_id"] ?? 0);
if ($local <= 0 || empty($_SESSION["user"])) {
    http_response_code(403);
    echo json_encode(["ok" => false, "error" => "Sesión no válida."]);
    exit;
}
if (!lineas3d_tablas_ok()) {
    echo json_encode(["ok" => false, "error" => "Falta aplicar la migración 2026-12-09-plano3d-lineas.sql."]);
    exit;
}

/** Construye el payload común del visor. */
function l3d_payload(int $local): array
{
    $maqueta = plano3d_cargar($local, $errs);
    $lineas = lineas3d_datos_local($local);
    $calib = lineas3d_calib_local($local);
    $hash = lineas3d_maqueta_hash($maqueta);

    $ids = [];
    foreach ($lineas as $l) {
        $ids[(int)$l["camara_id"]] = true;
    }
    $cam_map = lineas3d_camaras_maqueta($maqueta);
    $camaras = [];
    foreach (array_keys($ids) as $cid) {
        $row = DB::selectOne("SELECT id, descripcion FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
        $pl = $cam_map[$cid] ?? null;
        $camaras[$cid] = [
            "id"      => $cid,
            "nombre"  => $pl ? $pl["nombre"] : (string)($row["descripcion"] ?? ""),
            "maqueta" => $pl,
        ];
    }
    return [
        "ok"       => true,
        "local"    => $local,
        "existe3d" => $maqueta !== null,
        "hash"     => $hash,
        "camaras"  => $camaras,
        "calib"    => $calib,
        "lineas"   => $lineas,
        "resumen"  => lineas3d_resumen($lineas),
        "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
        "autocalib" => [
            "disponible" => lineas3d_autocalib_ok(),
            "ajustes"    => lineas3d_ajustes($local),
            "borradores" => lineas3d_autocalib_listar($local, ["borrador"]),
            "aplicadas"  => lineas3d_autocalib_listar($local, ["aplicada", "auto"]),
            "estado"     => l3da_en_marcha($local)["estado"],
        ],
    ];
}

$accion = (string)($_GET["a"] ?? "");

switch ($accion) {
    case "listar":
        echo json_encode(l3d_payload($local), JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "preparar": {
        $maqueta = plano3d_cargar($local, $errs);
        if ($maqueta === null) {
            echo json_encode(["ok" => false, "error" => "No hay maqueta 3D del local."]);
            break;
        }
        $lineas = lineas3d_datos_local($local);
        $calib = lineas3d_calib_local($local);
        $hash = lineas3d_maqueta_hash($maqueta);

        // 1) Fotograma de referencia por cámara (solo si falta).
        $ref_creadas = 0;
        $vistos = [];
        foreach ($lineas as $l) {
            $cid = (int)$l["camara_id"];
            if (isset($vistos[$cid])) {
                continue;
            }
            $vistos[$cid] = true;
            $ref = lineas3d_ref_frame_path($cid);
            if (is_file($ref)) {
                continue;
            }
            $cam = DB::selectOne("SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
            if (!$cam) {
                continue;
            }
            l3d_capturar_fresco($cam);
            if (is_file(snapshot_abs($cid))) {
                @copy(snapshot_abs($cid), $ref);
                $ref_creadas++;
            }
        }

        // 2) Calibración óptica por defecto si no existe o es del algoritmo viejo.
        //    Se respeta cualquier calibración con homografía o ya actualizada.
        $cam_map = lineas3d_camaras_maqueta($maqueta);
        foreach ($cam_map as $cid => $c) {
            $ex = $calib[$cid] ?? null;
            $tiene_h = $ex && !empty($ex["homografia"]);
            $ver = $ex ? (int)($ex["algoritmo_version"] ?? 0) : 0;
            if ($ex && ($tiene_h || $ver >= LINEAS3D_ALGORITMO_VERSION)) {
                continue;
            }
            $mount = (float)$c["cota"] + (float)$c["alto"];
            $pitch = rad2deg(atan2(max(0.01, $mount - (float)$c["cota"]), max(1.0, (float)$c["alcance"])));
            // FOV vertical con el aspecto REAL del fotograma (no el 4:3 del
            // lienzo): es lo que alinea la proyección con lo que ve la cámara.
            $asp = l3d_aspecto_camara((int)$cid);
            if ($asp <= 0.05) {
                $asp = 750 / 562;
            }
            $fovv = rad2deg(2 * atan(tan(deg2rad((float)$c["fov"]) / 2) / $asp));
            lineas3d_calib_guardar($local, (int)$cid, [
                "planta_id"    => $c["planta_id"],
                "pitch"        => $pitch,
                "fov_h"        => $c["fov"],
                "fov_v"        => $fovv,
                "cam_x"        => $c["x"],
                "cam_z"        => $c["z"],
                "cam_alto"     => $c["alto"],
                "cam_rumbo"    => $c["rumbo"],
                "maqueta_hash" => $hash,
                "confianza"    => 0.4,
                "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
            ]);
        }
        $calib = lineas3d_calib_local($local);

        // 3) Recalcular líneas pendientes o con algoritmo antiguo (salvo manuales).
        $pendientes = [];
        foreach ($lineas as $l) {
            $origen = (string)($l["pl3_origen"] ?? "");
            if ($origen === "manual") {
                continue;
            }
            $ver = (int)($l["pl3_algoritmo_version"] ?? 0);
            if (empty($l["pl3_id"]) || $ver < LINEAS3D_ALGORITMO_VERSION) {
                $pendientes[] = $l;
            }
        }
        $guardadas = l3d_recalcular($local, $pendientes, $maqueta, $calib);

        $payload = l3d_payload($local);
        $payload["preparadas"] = $guardadas;
        $payload["referencias"] = $ref_creadas;
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "calibrar_camara": {
        $body = json_decode((string)file_get_contents("php://input"), true);
        if (!is_array($body)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "Datos inválidos."]);
            break;
        }
        $cid = (int)($body["camara"] ?? 0);
        $cam = DB::selectOne("SELECT id FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
        if (!$cam) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $puntos = is_array($body["puntos"] ?? null) ? $body["puntos"] : [];
        $maqueta_cal = plano3d_cargar($local, $errs);
        $planta_cal = l3da_planta_de($maqueta_cal, $cid);
        $cota_cal = (float)($planta_cal["cota"] ?? 0);
        // ¿Hay puntos a distintas alturas? Entonces la homografía de suelo no
        // vale: se resuelve la POSE completa con el ajuste por puntos.
        $con_altura = false;
        foreach ($puntos as $p) {
            if (is_array($p) && is_array($p["world"] ?? null) && count($p["world"]) >= 3) {
                if (abs((float)$p["world"][2] - $cota_cal) > 0.05) {
                    $con_altura = true;
                    break;
                }
            }
        }
        if ($con_altura) {
            $cam_cal = l3da_camara_para_ajuste($local, $cid, $maqueta_cal);
            if ($cam_cal === null) {
                http_response_code(400);
                echo json_encode(["ok" => false, "error" => "La cámara no está en la maqueta."]);
                break;
            }
            $cam_cal["aspecto"] = l3d_aspecto_camara($cid);
            $pose_res = l3d_run_py("motor/core/plano3d_puntos.py", [
                "accion" => "ajustar",
                "puntos" => $puntos,
                "planta" => $planta_cal,
                "cota"   => $cota_cal,
                "pose"   => $cam_cal,
            ], 90);
            if (!$pose_res || empty($pose_res["ok"])) {
                http_response_code(400);
                echo json_encode(["ok" => false,
                    "error" => "No se pudo resolver la pose con esos puntos."], JSON_UNESCAPED_UNICODE);
                break;
            }
            $pose = $pose_res["pose"];
            $err = (float)($pose_res["residuo_px"] ?? 999);
            $conf = $err <= 4 ? 0.95 : ($err <= 10 ? 0.85 : ($err <= 20 ? 0.65 : 0.4));
            $asp = $cam_cal["aspecto"] > 0.05 ? $cam_cal["aspecto"] : 0;
            $fov_v = $asp > 0.05
                ? rad2deg(2 * atan(tan(deg2rad((float)$pose["fov"]) / 2) / $asp)) : 0.0;
            lineas3d_calib_guardar($local, $cid, [
                "planta_id" => (int)($cam_cal["planta_id"] ?? 0),
                "pitch" => (float)$pose["pitch"],
                "fov_h" => (float)$pose["fov"],
                "fov_v" => $fov_v,
                "roll"  => (float)$pose["roll"],
                "cam_x" => (float)$pose["x"], "cam_z" => (float)$pose["z"],
                "cam_alto" => (float)$pose["alto"],
                "cam_rumbo" => (float)$pose["rumbo"],
                "maqueta_hash" => lineas3d_maqueta_hash($maqueta_cal),
                "confianza" => $conf,
                "lente" => (string)($pose_res["lente"] ?? "rectilinea"),
                "k1" => (float)($pose_res["k1"] ?? 0),
                "k2" => (float)($pose_res["k2"] ?? 0),
                "aspecto" => $asp,
                "residuo_px" => $err,
                "metodo" => "asistida",
                "pose_auto" => 1,
                "autocalib_en" => date("Y-m-d H:i:s"),
                "puntos" => $puntos,
                "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
            ]);
            $calib2 = lineas3d_calib_local($local);
            $propias2 = array_values(array_filter(lineas3d_datos_local($local),
                static function ($l) use ($cid) {
                    return (int)$l["camara_id"] === $cid;
                }));
            $n2 = l3d_recalcular($local, $propias2, $maqueta_cal, $calib2);
            $payload2 = l3d_payload($local);
            $payload2["recalculadas"] = $n2;
            $payload2["error_px"] = $err;
            $payload2["pose"] = $pose;
            echo json_encode($payload2, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            break;
        }
        $res = l3d_run_py("motor/core/plano3d_geometry.py", [
            "accion"   => "calibrar",
            "puntos"   => $puntos,
            "maqueta"  => $maqueta_cal,
            "camaras"  => l3d_camaras_py($maqueta_cal),
        ], 30);
        if (!$res || empty($res["ok"]) || empty($res["h"])) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "No se pudo resolver la homografía (¿menos de 4 puntos válidos?)."]);
            break;
        }
        $err = (float)($res["error"] ?? 999);
        // Confianza de la calibración por error de reproyección (px).
        $conf = $err <= 4 ? 0.95 : ($err <= 10 ? 0.8 : ($err <= 20 ? 0.6 : 0.35));
        // Los pares se guardan para poder reabrir y ajustar la calibración.
        $pares_guardar = [];
        foreach ($puntos as $p) {
            if (!is_array($p) || !is_array($p["img"] ?? null) || !is_array($p["world"] ?? null)) {
                continue;
            }
            $fila = ["img" => [(float)$p["img"][0], (float)$p["img"][1]],
                     "world" => [(float)$p["world"][0], (float)$p["world"][1]]];
            if (count($p["world"]) >= 3) {
                $fila["world"][] = (float)$p["world"][2];
            }
            $pares_guardar[] = $fila;
        }
        $maqueta = plano3d_cargar($local, $errs);
        $cam_map = lineas3d_camaras_maqueta($maqueta);
        $cm = $cam_map[$cid] ?? null;
        lineas3d_calib_guardar($local, $cid, [
            "planta_id"    => $cm["planta_id"] ?? 0,
            "pitch"        => 0.0,
            "fov_h"        => $cm["fov"] ?? 68,
            "fov_v"        => 0.0,
            "cam_x"        => $cm["x"] ?? 0,
            "cam_z"        => $cm["z"] ?? 0,
            "cam_alto"     => $cm["alto"] ?? 2.4,
            "cam_rumbo"    => $cm["rumbo"] ?? 0,
            "maqueta_hash" => lineas3d_maqueta_hash($maqueta),
            "confianza"    => $conf,
            "homografia"   => $res["h"],
            "puntos"       => $pares_guardar,
            "residuo_px"   => $err,
            "metodo"       => "homografia",
            "pose_auto"    => 0,
            "aspecto"      => l3d_aspecto_camara($cid),
            "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
        ]);
        // Recalcula las líneas de esa cámara con la nueva homografía.
        $calib = lineas3d_calib_local($local);
        $propias = array_values(array_filter(lineas3d_datos_local($local), static function ($l) use ($cid) {
            return (int)$l["camara_id"] === $cid;
        }));
        $n = l3d_recalcular($local, $propias, $maqueta, $calib);
        $payload = l3d_payload($local);
        $payload["recalculadas"] = $n;
        $payload["error_px"] = $err;
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "calibrar_vista_previa": {
        $body = json_decode((string)file_get_contents("php://input"), true);
        if (!is_array($body)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "Datos inválidos."]);
            break;
        }
        $cid = (int)($body["camara"] ?? 0);
        if (!lineas3d_camara_del_local($local, $cid)) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $puntos = is_array($body["puntos"] ?? null) ? $body["puntos"] : [];
        // Líneas de esa cámara, para dibujarlas ya reproyectadas (fantasma).
        $lineas = [];
        foreach (lineas3d_datos_local($local) as $l) {
            if ((int)$l["camara_id"] !== $cid) {
                continue;
            }
            $lineas[] = [
                "linea_id" => (int)$l["linea_id"],
                "img_x1" => (float)($l["img_x1"] ?? 0),
                "img_y1" => (float)($l["img_y1"] ?? 0),
                "img_x2" => (float)($l["img_x2"] ?? 0),
                "img_y2" => (float)($l["img_y2"] ?? 0),
            ];
        }
        $res = l3d_run_py("motor/core/plano3d_geometry.py", [
            "accion" => "calibrar_vista_previa",
            "puntos" => $puntos,
            "lineas" => $lineas,
        ], 30);
        if (!$res) {
            http_response_code(502);
            echo json_encode(["ok" => false, "error" => "El cálculo de la calibración no respondió."]);
            break;
        }
        if (empty($res["ok"])) {
            http_response_code(400);
        }
        echo json_encode($res, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "calibrar_sugerir": {
        $cid = (int)($_GET["camara"] ?? 0);
        if (!lineas3d_camara_del_local($local, $cid)) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $maqueta_s = plano3d_cargar($local, $errs);
        if ($maqueta_s === null) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "El local no tiene maqueta 3D."]);
            break;
        }
        $cam_s = l3da_camara_para_ajuste($local, $cid, $maqueta_s);
        if ($cam_s === null) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "La cámara no está en la maqueta."]);
            break;
        }
        $planta_s = l3da_planta_de($maqueta_s, $cid);
        $aspecto_s = l3d_aspecto_camara($cid);
        $cam_s["aspecto"] = $aspecto_s > 0.05 ? $aspecto_s : 0;
        $res = l3d_run_py("motor/core/plano3d_puntos.py", [
            "accion" => "sugerir",
            "planta" => $planta_s,
            "cota"   => (float)($planta_s["cota"] ?? 0),
            "pose"   => $cam_s,
            "max"    => 16,
        ], 30);
        if (!$res || empty($res["ok"])) {
            http_response_code(502);
            echo json_encode(["ok" => false, "error" => "No se pudieron calcular los puntos de referencia."]);
            break;
        }
        $res["pose_base"] = [
            "x" => $cam_s["x"], "z" => $cam_s["z"], "alto" => $cam_s["alto"],
            "rumbo" => $cam_s["rumbo"], "pitch" => $cam_s["pitch"] ?? 0,
            "fov" => $cam_s["fov"], "lente" => $cam_s["lente"] ?? "rectilinea",
        ];
        echo json_encode($res, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "calibrar_resolver": {
        $body = json_decode((string)file_get_contents("php://input"), true);
        if (!is_array($body)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "Datos inválidos."]);
            break;
        }
        $cid = (int)($body["camara"] ?? 0);
        if (!lineas3d_camara_del_local($local, $cid)) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $maqueta_r = plano3d_cargar($local, $errs);
        $cam_r = l3da_camara_para_ajuste($local, $cid, $maqueta_r);
        if ($cam_r === null) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "La cámara no está en la maqueta."]);
            break;
        }
        $planta_r = l3da_planta_de($maqueta_r, $cid);
        $aspecto_r = l3d_aspecto_camara($cid);
        $cam_r["aspecto"] = $aspecto_r > 0.05 ? $aspecto_r : 0;
        $puntos_r = is_array($body["puntos"] ?? null) ? $body["puntos"] : [];
        $res = l3d_run_py("motor/core/plano3d_puntos.py", [
            "accion" => "ajustar",
            "puntos" => $puntos_r,
            "planta" => $planta_r,
            "cota"   => (float)($planta_r["cota"] ?? 0),
            "pose"   => $cam_r,
            "reproyectar" => is_array($body["reproyectar"] ?? null) ? $body["reproyectar"] : [],
        ], 60);
        if (!$res) {
            http_response_code(502);
            echo json_encode(["ok" => false, "error" => "El ajuste no respondió."]);
            break;
        }
        if (empty($res["ok"])) {
            http_response_code(400);
            echo json_encode($res, JSON_UNESCAPED_UNICODE);
            break;
        }
        // Con la pose nueva se recalculan los puntos de referencia para que la
        // interfaz re coloque las asas restantes.
        $cam_nueva = array_merge($cam_r, $res["pose"]);
        $sug = l3d_run_py("motor/core/plano3d_puntos.py", [
            "accion" => "sugerir",
            "planta" => $planta_r,
            "cota"   => (float)($planta_r["cota"] ?? 0),
            "pose"   => $cam_nueva,
            "max"    => 16,
        ], 30);
        $res["puntos_sugeridos"] = is_array($sug) ? ($sug["puntos"] ?? []) : [];
        echo json_encode($res, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "verificar": {
        $cid = (int)($_GET["camara"] ?? 0);
        $cam = DB::selectOne("SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
        if (!$cam) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $ref = lineas3d_ref_frame_path($cid);
        $fresca = l3d_capturar_fresco($cam);
        $snap = snapshot_abs($cid);
        if (!is_file($ref)) {
            if (is_file($snap)) {
                @copy($snap, $ref);
            }
            echo json_encode([
                "ok" => true, "camara" => $cid, "confidence" => 0.0,
                "estado" => "sin_verificar", "metodo" => "referencia-creada",
                "mensaje" => "Fotograma de referencia guardado.",
                "lineas" => [],
            ], JSON_UNESCAPED_UNICODE);
            break;
        }
        $ver = l3d_run_py("motor/core/plano3d_frame_verify.py", ["ref" => $ref, "cur" => $snap], 30);
        $conf = $ver && isset($ver["confidence"]) ? (float)$ver["confidence"] : 0.0;
        $drift = $ver["drift_px"] ?? null;
        $deriva = ($ver && ($ver["metodo"] ?? "") === "orb" && $drift !== null && $conf < 0.62);

        /* v3: reencaje de la pose autoubicada. Si la cámara se ha movido, el
           alambre de la maqueta deja de encajar aunque el encuadre no cambie. */
        $reencaje = null;
        $pose_fiable = false;
        if (lineas3d_autocalib_ok()) {
            $cal = DB::selectOne(
                "SELECT * FROM plano3d_camara_calib WHERE camara_id = ? AND local_id = ?",
                [$cid, $local]
            );
            if ($cal && !empty($cal["pose_auto"])) {
                $maqueta_v = plano3d_cargar($local, $errs);
                $planta_v = l3da_planta_de($maqueta_v, $cid);
                $cam_map = lineas3d_camaras_maqueta($maqueta_v);
                $cm = $cam_map[$cid] ?? null;
                if ($cm) {
                    $pose_v = [
                        "x" => (float)($cal["cam_x"] ?? $cm["x"]),
                        "z" => (float)($cal["cam_z"] ?? $cm["z"]),
                        "alto" => (float)($cal["cam_alto"] ?? $cm["alto"]),
                        "rumbo" => (float)($cal["cam_rumbo"] ?? $cm["rumbo"]),
                        "pitch" => (float)($cal["pitch"] ?? 0),
                        "roll" => (float)($cal["roll"] ?? 0),
                        "fov" => (float)($cal["fov_h"] ?? $cm["fov"]),
                        "fov_v" => (float)($cal["fov_v"] ?? 0),
                        "lente" => (string)($cal["lente"] ?? "rectilinea"),
                        "k1" => (float)($cal["k1"] ?? 0),
                        "k2" => (float)($cal["k2"] ?? 0),
                        "aspecto" => (float)($cal["aspecto"] ?? 0),
                    ];
                    $reencaje = l3d_run_py("motor/core/plano3d_autocalib.py", [
                        "accion" => "evaluar",
                        "pose"   => $pose_v,
                        "planta" => $planta_v,
                        "cota"   => (float)($planta_v["cota"] ?? 0),
                        "frames" => [$snap],
                    ], 40);
                    $ref_px = (float)($cal["residuo_px"] ?? 0);
                    if ($reencaje && !empty($reencaje["ok"])) {
                        $limite = max(8.0, $ref_px > 0 ? $ref_px * 2.2 : 10.0);
                        $pose_fiable = (float)$reencaje["residuo_px"] <= $limite;
                        if (!$pose_fiable) {
                            $deriva = true;
                        }
                    }
                }
            }
        }

        /* La verificación de directo SOLO ajusta el estado de líneas cuya
           geometría es fiable: plano2d/calibrada/manual o una pose
           autoubicada que sigue encajando. Nunca asciende una geometría
           automática dudosa ni reescribe su confianza. */
        $lineas_cam = DB::select("SELECT * FROM plano3d_lineas WHERE camara_id = ? AND local_id = ?", [$cid, $local]);
        $actualizadas = [];
        foreach ($lineas_cam as $pl) {
            $origen = (string)$pl["origen"];
            $estado = (string)$pl["estado"];
            $auto_fiable = ($origen === "auto" && $pose_fiable && $estado !== "pendiente");
            if (($origen === "auto" && !$auto_fiable) || $estado === "pendiente") {
                continue;
            }
            $nuevo = $deriva ? "deriva" : "verificada";
            DB::execute(
                "UPDATE plano3d_lineas SET estado=?, verificada_en=?, updated=NOW() WHERE linea_id=?",
                [$nuevo, $deriva ? null : date("Y-m-d H:i:s"), (int)$pl["linea_id"]]
            );
            $actualizadas[] = ["linea_id" => (int)$pl["linea_id"], "estado" => $nuevo,
                               "confianza" => (float)$pl["confianza"]];
        }
        echo json_encode([
            "ok" => true, "camara" => $cid,
            "confidence" => round($conf, 3), "drift_px" => $drift,
            "estado" => $deriva ? "deriva" : "ok",
            "metodo" => $ver["metodo"] ?? "none",
            "fresca" => $fresca,
            "reencaje" => $reencaje,
            "pose_fiable" => $pose_fiable,
            "lineas" => $actualizadas,
        ], JSON_UNESCAPED_UNICODE);
        break;
    }

    case "guardar": {
        $body = json_decode((string)file_get_contents("php://input"), true);
        if (!is_array($body)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "Datos inválidos."]);
            break;
        }
        $lid = (int)($body["linea_id"] ?? 0);
        $r = lineas3d_guardar_linea($local, $lid, [
            "ax" => $body["ax"] ?? null, "az" => $body["az"] ?? null,
            "bx" => $body["bx"] ?? null, "bz" => $body["bz"] ?? null,
            "planta_id" => $body["planta_id"] ?? 0,
            "cota" => $body["cota"] ?? 0,
            "alto" => $body["alto"] ?? 2.0,
            "puntos" => $body["puntos"] ?? null,
            "confianza" => 1.0,
            "estado" => "verificada",
            "origen" => "manual",
            "verificada_en" => date("Y-m-d H:i:s"),
            "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
        ]);
        echo json_encode($r, JSON_UNESCAPED_UNICODE);
        break;
    }

    case "recalibrar": {
        $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
        $lid = (int)($body["linea_id"] ?? 0);
        $cid = (int)($body["camara"] ?? 0);
        if ($cid > 0) {
            $cam = DB::selectOne("SELECT id FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
            if (!$cam) {
                http_response_code(404);
                echo json_encode(["ok" => false, "error" => "Cámara no encontrada."]);
                break;
            }
            @unlink(lineas3d_ref_frame_path($cid));
            DB::execute("DELETE FROM plano3d_camara_calib WHERE camara_id = ? AND local_id = ?", [$cid, $local]);
            DB::execute(
                "UPDATE plano3d_lineas SET estado='pendiente', algoritmo_version=0 WHERE camara_id=? AND local_id=? AND origen<>'manual'",
                [$cid, $local]
            );
            echo json_encode(["ok" => true]);
            break;
        }
        if ($lid > 0) {
            $ok = lineas3d_borrar_linea($local, $lid);
            echo json_encode(["ok" => $ok]);
            break;
        }
        http_response_code(400);
        echo json_encode(["ok" => false, "error" => "Indica linea_id o camara."]);
        break;
    }

    case "frame": {
        $cid = (int)($_GET["camara"] ?? 0);
        $forzar = (string)($_GET["fresco"] ?? "") === "1";
        $r = l3da_frame_para_calibrar($local, $cid, $forzar);
        if (empty($r["ok"])) {
            http_response_code(404);
            header("Content-Type: text/plain; charset=utf-8");
            echo (string)($r["motivo"] ?? "Sin imagen");
            break;
        }
        $ruta = (string)$r["ruta"];
        $dim = @getimagesize($ruta);
        header("Content-Type: image/jpeg");
        header("Cache-Control: no-store");
        header("X-Frame-Origen: " . (string)($r["origen"] ?? ""));
        header("X-Frame-Edad: " . (int)($r["edad"] ?? 0));
        if (is_array($dim)) {
            header("X-Frame-Ancho: " . (int)$dim[0]);
            header("X-Frame-Alto: " . (int)$dim[1]);
        }
        header("Content-Length: " . (string)filesize($ruta));
        readfile($ruta);
        break;
    }

    /* ---------------- Autoubicación de cámaras (v3) ---------------- */

    case "autocalib_lanzar": {
        $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
        $cams = $body["camaras"] ?? [];
        if (!is_array($cams)) {
            $cams = [];
        }
        $r = l3da_lanzar($local, array_map("intval", $cams));
        echo json_encode($r, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_estado": {
        $st = l3da_en_marcha($local);
        echo json_encode([
            "ok"        => true,
            "disponible" => lineas3d_autocalib_ok(),
            "estado"    => $st["estado"],
            "vivo"      => (bool)$st["vivo"],
            "pid"       => (int)$st["pid"],
            "actual"    => (int)$st["actual"],
            "mensaje"   => (string)$st["mensaje"],
            "inicio"    => (int)$st["inicio"],
            "fin"       => (int)$st["fin"],
            "camaras"   => $st["camaras"] ?? [],
            "borradores" => lineas3d_autocalib_listar($local, ["borrador"]),
            "aplicadas" => lineas3d_autocalib_listar($local, ["aplicada", "auto", "revertida"]),
            "ajustes"   => lineas3d_ajustes($local),
            "resumen"   => lineas3d_resumen(lineas3d_datos_local($local)),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_cancelar": {
        $st = l3da_estado_leer($local);
        $st["cancelar"] = true;
        l3da_estado_escribir($local, $st);
        echo json_encode(["ok" => true], JSON_UNESCAPED_UNICODE);
        break;
    }

    case "autocalib_borradores": {
        echo json_encode([
            "ok"      => true,
            "listado" => lineas3d_autocalib_listar($local, ["borrador"]),
            "aplicadas" => lineas3d_autocalib_listar($local, ["aplicada", "auto"]),
            "ajustes" => lineas3d_ajustes($local),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_img": {
        $bid = (int)($_GET["id"] ?? 0);
        $tipo = (string)($_GET["tipo"] ?? "propuesta");
        $b = lineas3d_autocalib_obtener($local, $bid);
        if (!$b || empty($b["imagenes"][$tipo])) {
            http_response_code(404);
            header("Content-Type: text/plain; charset=utf-8");
            echo "sin imagen";
            break;
        }
        $nombre = basename((string)$b["imagenes"][$tipo]);
        $ruta = l3da_dir() . $nombre;
        if (!is_file($ruta)) {
            http_response_code(404);
            header("Content-Type: text/plain; charset=utf-8");
            echo "sin imagen";
            break;
        }
        header("Content-Type: image/jpeg");
        header("Cache-Control: private, max-age=120");
        header("Content-Length: " . (string)filesize($ruta));
        readfile($ruta);
        break;
    }

    case "autocalib_aplicar": {
        $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
        $bid = (int)($body["borrador_id"] ?? 0);
        $usuario = (string)($_SESSION["user"] ?? "");
        $r = l3da_aplicar($local, $bid, $usuario);
        if (empty($r["ok"])) {
            http_response_code(400);
            echo json_encode($r, JSON_UNESCAPED_UNICODE);
            break;
        }
        $payload = l3d_payload($local);
        $payload["recalculadas"] = (int)($r["recalculadas"] ?? 0);
        $payload["borradores"] = lineas3d_autocalib_listar($local, ["borrador"]);
        $payload["aplicadas"] = lineas3d_autocalib_listar($local, ["aplicada", "auto"]);
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_descartar": {
        $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
        $bid = (int)($body["borrador_id"] ?? 0);
        $b = lineas3d_autocalib_obtener($local, $bid);
        if (!$b) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Borrador no encontrado."], JSON_UNESCAPED_UNICODE);
            break;
        }
        if (is_array($b["imagenes"] ?? null)) {
            foreach ($b["imagenes"] as $nombre) {
                @unlink(l3da_dir() . basename((string)$nombre));
            }
        }
        $ok = lineas3d_autocalib_marcar($local, $bid, "descartada", (string)($_SESSION["user"] ?? ""));
        echo json_encode(["ok" => $ok, "borradores" => lineas3d_autocalib_listar($local, ["borrador"])],
            JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_revertir": {
        $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
        $cid = (int)($body["camara"] ?? 0);
        $r = l3da_revertir($local, $cid, (string)($_SESSION["user"] ?? ""));
        if (empty($r["ok"])) {
            http_response_code(400);
            echo json_encode($r, JSON_UNESCAPED_UNICODE);
            break;
        }
        $payload = l3d_payload($local);
        $payload["recalculadas"] = (int)($r["recalculadas"] ?? 0);
        $payload["aplicadas"] = lineas3d_autocalib_listar($local, ["aplicada", "auto"]);
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "autocalib_ajustes": {
        if (($_SERVER["REQUEST_METHOD"] ?? "GET") === "POST") {
            $body = json_decode((string)file_get_contents("php://input"), true) ?: [];
            $ok = lineas3d_ajustes_guardar($local, [
                "modo" => (string)($body["modo"] ?? "revisar"),
                "umbrales" => is_array($body["umbrales"] ?? null) ? $body["umbrales"] : [],
            ]);
            echo json_encode(["ok" => $ok, "ajustes" => lineas3d_ajustes($local)],
                JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            break;
        }
        echo json_encode(["ok" => true, "ajustes" => lineas3d_ajustes($local)],
            JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    default:
        http_response_code(400);
        echo json_encode(["ok" => false, "error" => "Acción no válida."]);
}
