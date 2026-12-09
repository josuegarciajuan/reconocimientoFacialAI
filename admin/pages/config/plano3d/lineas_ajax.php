<?php

/*
 * admin/pages/config/plano3d/lineas_ajax.php — Líneas de vigilancia en el 3D.
 *
 * Operaciones (GET/POST):
 *   a=listar                      → líneas + calibraciones + resumen del local
 *   a=preparar                    → genera propuestas geométricas de las líneas
 *                                    sin posición y crea fotogramas de referencia
 *   a=verificar&camara=N          → captura fresca de ESA cámara, compara con la
 *                                    referencia y actualiza el estado de sus líneas
 *   a=guardar    (JSON POST)      → corrección manual {linea_id, ax,az,bx,bz,planta_id,cota,alto}
 *   a=recalibrar (JSON POST)      → {linea_id} borra su posición; {camara} borra la
 *                                    referencia visual y la calibración óptica
 *
 * Seguridad: toda operación se acota al `local_id` de la sesión; las cámaras y
 * líneas ajenas responden 404. No se expone nunca la URL RTSP.
 */

@session_start();
require_once __DIR__ . "/../../../../config/rutas.php";
require_once __DIR__ . "/../../../../libs/db.php";
require_once __DIR__ . "/../../../../libs/plano3d.php";
require_once __DIR__ . "/../../../../libs/snapshots.php";
require_once __DIR__ . "/../../../../libs/lineas3d.php";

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

/** Ejecuta un módulo Python y devuelve el JSON decodificado (o null). */
function l3d_run_py(string $script, array $payload, int $timeout = 40): ?array
{
    $py = defined("RUTA_PYTHON") ? RUTA_PYTHON : "python3";
    $abs = rtrim(RUTA_PROYECTO, "/") . "/" . ltrim($script, "/");
    if (!is_file($abs)) {
        return null;
    }
    $tmp = tempnam(sys_get_temp_dir(), "rf_l3d_");
    if ($tmp === false) {
        return null;
    }
    @file_put_contents($tmp, json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
    $cmd = "timeout " . (int)$timeout . " " . escapeshellarg($py) . " " . escapeshellarg($abs)
        . " < " . escapeshellarg($tmp) . " 2>/dev/null";
    $out = [];
    $rc = 1;
    @exec($cmd, $out, $rc);
    @unlink($tmp);
    $raw = trim(implode("\n", $out));
    if ($raw === "") {
        return null;
    }
    $data = json_decode($raw, true);
    return is_array($data) ? $data : null;
}

/** Captura SÍNCRONA de un snapshot fresco (dofoto.py con timeout). Si falla,
 *  deja el snapshot anterior (no lo borra). Devuelve true si la imagen es fresca. */
function l3d_capturar_fresco(array $cam): bool
{
    $id = (int)$cam["id"];
    $url = (string)($cam["url_conexion"] ?? "");
    if ($id <= 0 || $url === "" || !defined("RUTA_PYTHON")) {
        return false;
    }
    $abs = snapshot_abs($id);
    $antes = is_file($abs) ? (int)filemtime($abs) : 0;
    $py = RUTA_PYTHON;
    $dofoto = rtrim(RUTA_PROYECTO, "/") . "/motor/dofoto.py";
    if (!is_file($dofoto)) {
        return false;
    }
    $cmd = "timeout 12 " . escapeshellarg($py) . " " . escapeshellarg($dofoto)
        . " " . escapeshellarg((string)$id) . " " . escapeshellarg($url)
        . " " . escapeshellarg(rtrim(RUTA_PROYECTO, "/")) . " 640 2>/dev/null";
    @exec($cmd);
    clearstatcache(true, $abs);
    $despues = is_file($abs) ? (int)filemtime($abs) : 0;
    return $despues > 0;
}

/** Construye el payload común del visor. */
function l3d_payload(int $local): array
{
    $maqueta = plano3d_cargar($local, $errs);
    $cam_map = lineas3d_camaras_maqueta($maqueta);
    $lineas = lineas3d_datos_local($local);
    $calib = lineas3d_calib_local($local);
    $hash = lineas3d_maqueta_hash($maqueta);

    // Nombres/ids reales de las cámaras con líneas.
    $ids = [];
    foreach ($lineas as $l) {
        $ids[(int)$l["camara_id"]] = true;
    }
    $camaras = [];
    foreach (array_keys($ids) as $cid) {
        $row = DB::selectOne("SELECT id, descripcion, url_conexion FROM camaras WHERE id = ? AND local_id = ?", [$cid, $local]);
        $pl = $cam_map[$cid] ?? null;
        $camaras[$cid] = [
            "id"       => $cid,
            "nombre"   => $pl ? $pl["nombre"] : (string)($row["descripcion"] ?? ""),
            "maqueta"  => $pl, // null si no está colocada en el 3D
        ];
    }
    return [
        "ok"        => true,
        "local"     => $local,
        "existe3d"  => $maqueta !== null,
        "hash"      => $hash,
        "camaras"   => $camaras,
        "calib"     => $calib,
        "lineas"    => $lineas,
        "resumen"   => lineas3d_resumen($lineas),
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
        $cam_map = lineas3d_camaras_maqueta($maqueta);
        $lineas = lineas3d_datos_local($local);
        $calib = lineas3d_calib_local($local);
        $hash = lineas3d_maqueta_hash($maqueta);

        // 1) Fotograma de referencia por cámara (el actual, fresco si se puede).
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
            $cam = DB::selectOne(
                "SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
                [$cid, $local]
            );
            if (!$cam) {
                continue;
            }
            l3d_capturar_fresco($cam);
            $snap = snapshot_abs($cid);
            if (is_file($snap)) {
                @copy($snap, $ref);
                $ref_creadas++;
            }
        }

        // 2) Propuestas para líneas sin posición 3D.
        $pendientes = [];
        foreach ($lineas as $l) {
            if (empty($l["pl3_id"])) {
                $pendientes[] = $l;
            }
        }
        $guardadas = 0;
        if ($pendientes) {
            $camaras_py = [];
            foreach ($cam_map as $cid => $c) {
                $camaras_py[(string)$cid] = $c + ["id" => $cid];
            }
            // FOV/calib por cámara para el cálculo.
            $calib_py = [];
            foreach ($calib as $cid => $c) {
                $calib_py[(string)$cid] = [
                    "pitch" => (float)$c["pitch"],
                    "fov_h" => (float)$c["fov_h"],
                    "fov_v" => (float)$c["fov_v"],
                ];
            }
            $res = l3d_run_py("motor/core/plano3d_geometry.py", [
                "maqueta" => $maqueta,
                "camaras" => $camaras_py,
                "calib"   => $calib_py,
                "lineas"  => $pendientes,
            ], 40);
            if ($res && !empty($res["lineas"])) {
                foreach ($res["lineas"] as $p) {
                    if (!empty($p["omitida"]) || empty($p["linea_id"])) {
                        continue;
                    }
                    $r = lineas3d_guardar_linea($local, (int)$p["linea_id"], $p);
                    if (!empty($r["ok"])) {
                        $guardadas++;
                    }
                }
            }
            // Guarda calibración óptica estimada por cámara si no existía.
            foreach ($cam_map as $cid => $c) {
                if (isset($calib[$cid])) {
                    continue;
                }
                lineas3d_calib_guardar($local, (int)$cid, [
                    "planta_id"   => $c["planta_id"],
                    "pitch"       => 0.0,
                    "fov_h"       => $c["fov"],
                    "fov_v"       => 0.0,
                    "cam_x"       => $c["x"],
                    "cam_z"       => $c["z"],
                    "cam_alto"    => $c["alto"],
                    "cam_rumbo"   => $c["rumbo"],
                    "maqueta_hash"=> $hash,
                    "confianza"   => 0.5,
                ]);
            }
        }
        $payload = l3d_payload($local);
        $payload["preparadas"] = $guardadas;
        $payload["referencias"] = $ref_creadas;
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "verificar": {
        $cid = (int)($_GET["camara"] ?? 0);
        $cam = DB::selectOne(
            "SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
            [$cid, $local]
        );
        if (!$cam) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        // Asegura referencia: si no existe, se crea con esta captura y se deja
        // "sin verificar" (no hay contra qué comparar todavía).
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
                "mensaje" => "Se guardó el fotograma de referencia; pulsa de nuevo para verificar.",
                "lineas" => [],
            ], JSON_UNESCAPED_UNICODE);
            break;
        }

        $ver = l3d_run_py("motor/core/plano3d_frame_verify.py", [
            "ref" => $ref,
            "cur" => $snap,
        ], 30);
        $conf = $ver && isset($ver["confidence"]) ? (float)$ver["confidence"] : 0.0;
        $drift = $ver["drift_px"] ?? null;
        $estado_cam = "sin_verificar";
        if ($ver && ($ver["metodo"] ?? "") === "orb" && $drift !== null) {
            $estado_cam = $conf >= 0.62 ? "verificada" : "deriva";
        } elseif ($conf >= 0.75) {
            $estado_cam = "verificada";
        }

        // Actualiza todas las líneas de esa cámara.
        $lineas_cam = DB::select("SELECT linea_id FROM plano3d_lineas WHERE camara_id = ? AND local_id = ?", [$cid, $local]);
        $actualizadas = [];
        foreach ($lineas_cam as $lc) {
            $lid = (int)$lc["linea_id"];
            $pl = DB::selectOne("SELECT * FROM plano3d_lineas WHERE linea_id = ?", [$lid]);
            if (!$pl) {
                continue;
            }
            $nuevo = $estado_cam;
            if ($estado_cam === "deriva") {
                $nuevo = "deriva";
            }
            $nueva_conf = $estado_cam === "verificada"
                ? max((float)$pl["confianza"], $conf)
                : min((float)$pl["confianza"], max(0.2, $conf));
            lineas3d_guardar_linea($local, $lid, [
                "ax" => (float)$pl["ax"], "az" => (float)$pl["az"],
                "bx" => (float)$pl["bx"], "bz" => (float)$pl["bz"],
                "cota" => (float)$pl["cota"], "alto" => (float)$pl["alto"],
                "planta_id" => (int)$pl["planta_id"],
                "confianza" => $nueva_conf,
                "estado" => $nuevo,
                "origen" => (string)$pl["origen"],
                "verificada_en" => $estado_cam === "verificada" ? date("Y-m-d H:i:s") : null,
            ]);
            $actualizadas[] = ["linea_id" => $lid, "estado" => $nuevo, "confianza" => $nueva_conf];
        }
        echo json_encode([
            "ok" => true,
            "camara" => $cid,
            "confidence" => round($conf, 3),
            "drift_px" => $drift,
            "estado" => $estado_cam,
            "metodo" => $ver["metodo"] ?? "none",
            "fresca" => $fresca,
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
            "confianza" => 1.0,
            "estado" => "verificada",
            "origen" => "manual",
            "verificada_en" => date("Y-m-d H:i:s"),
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
            // Sus líneas vuelven a pendiente (se conservan las posiciones hasta
            // que el usuario pulse «preparar» de nuevo).
            DB::execute(
                "UPDATE plano3d_lineas SET estado='pendiente', confianza=0 WHERE camara_id=? AND local_id=?",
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

    default:
        http_response_code(400);
        echo json_encode(["ok" => false, "error" => "Acción no válida."]);
}
