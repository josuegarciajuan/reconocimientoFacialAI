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
 * Seguridad: toda operación se acota al `local_id` de la sesión; cámaras y
 * líneas ajenas responden 404. Nunca se expone la URL RTSP.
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

/** Captura SÍNCRONA de un snapshot fresco (dofoto.py con timeout). */
function l3d_capturar_fresco(array $cam): bool
{
    $id = (int)$cam["id"];
    $url = (string)($cam["url_conexion"] ?? "");
    if ($id <= 0 || $url === "" || !defined("RUTA_PYTHON")) {
        return false;
    }
    $abs = snapshot_abs($id);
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
    return is_file($abs) && filemtime($abs) > 0;
}

/**
 * Aspecto real (ancho/alto) del último fotograma de una cámara.
 *
 * El lienzo del trazador es 4:3, pero las cámaras no: sin este dato el FOV
 * vertical se deriva mal y las líneas se van al suelo antes o después de
 * tiempo. Si no hay imagen se devuelve 0 y el módulo usa el lienzo.
 */
function l3d_aspecto_camara(int $cid): float
{
    static $cache = [];
    if (array_key_exists($cid, $cache)) {
        return $cache[$cid];
    }
    $cache[$cid] = 0.0;
    if (!function_exists("snapshot_abs")) {
        return 0.0;
    }
    $ruta = snapshot_abs($cid);
    if (!is_file($ruta)) {
        return 0.0;
    }
    $dim = @getimagesize($ruta);
    if (!is_array($dim) || (int)$dim[1] <= 0) {
        return 0.0;
    }
    $aspecto = (float)$dim[0] / (float)$dim[1];
    $cache[$cid] = ($aspecto > 0.05 && $aspecto < 20.0) ? $aspecto : 0.0;
    return $cache[$cid];
}

/** Cámaras de la maqueta listas para el módulo de geometría. */
function l3d_camaras_py(?array $maqueta): array
{
    $out = [];
    foreach (lineas3d_camaras_maqueta($maqueta) as $cid => $c) {
        $asp = l3d_aspecto_camara((int)$cid);
        $fila = $c + ["id" => $cid];
        if ($asp > 0.05) {
            $fila["aspecto"] = $asp;
        }
        $out[(string)$cid] = $fila;
    }
    return $out;
}

/**
 * Opciones del encaje a muros/puertas, tomadas de la petición.
 * `?snap=0` lo desactiva; `?snap_tol=0.5` y `?snap_angulo=10` lo ajustan.
 */
function l3d_snap_opciones(): array
{
    $opts = ["activo" => true, "tol" => 0.35, "angulo" => 8.0];
    if (isset($_GET["snap"]) && (string)$_GET["snap"] === "0") {
        $opts["activo"] = false;
    }
    if (isset($_GET["snap_tol"]) && is_numeric($_GET["snap_tol"])) {
        $opts["tol"] = max(0.05, min(3.0, (float)$_GET["snap_tol"]));
    }
    if (isset($_GET["snap_angulo"]) && is_numeric($_GET["snap_angulo"])) {
        $opts["angulo"] = max(0.0, min(45.0, (float)$_GET["snap_angulo"]));
    }
    return $opts;
}

/** Calibraciones listas para el módulo de geometría (incluye homografía). */
function l3d_calib_py(array $calib): array
{
    $out = [];
    foreach ($calib as $cid => $c) {
        $out[(string)$cid] = [
            "pitch"      => (float)($c["pitch"] ?? 0),
            "fov_h"      => (float)($c["fov_h"] ?? 68),
            "fov_v"      => (float)($c["fov_v"] ?? 43),
            "roll"       => (float)($c["roll"] ?? 0),
            "homografia" => $c["homografia"] ?? null,
            // v3: modelo de lente (columnas opcionales; si no existen, defaults).
            "lente"      => (string)($c["lente"] ?? ""),
            "k1"         => (float)($c["k1"] ?? 0),
            "k2"         => (float)($c["k2"] ?? 0),
        ];
    }
    return $out;
}

/**
 * Recalcula la geometría 3D de un conjunto de líneas y la guarda.
 * @param array $lineas filas de lineas3d_datos_local()
 * @return int nº de líneas guardadas
 */
function l3d_recalcular(int $local, array $lineas, ?array $maqueta, array $calib): int
{
    if (!$lineas || $maqueta === null) {
        return 0;
    }
    $res = l3d_run_py("motor/core/plano3d_geometry.py", [
        "maqueta" => $maqueta,
        "camaras" => l3d_camaras_py($maqueta),
        "calib"   => l3d_calib_py($calib),
        "lineas"  => array_values($lineas),
        "snap"    => l3d_snap_opciones(),
    ], 60);
    if (!$res || empty($res["lineas"])) {
        return 0;
    }
    $n = 0;
    foreach ($res["lineas"] as $p) {
        if (!empty($p["omitida"]) || empty($p["linea_id"])) {
            continue;
        }
        $r = lineas3d_guardar_linea($local, (int)$p["linea_id"], $p);
        if (!empty($r["ok"])) {
            $n++;
        }
    }
    return $n;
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

        /* La verificación de directo SOLO ajusta el estado de líneas cuya
           geometría ya era fiable (plano2d/calibrada/manual). Nunca asciende
           una geometría automática dudosa ni reescribe su confianza. */
        $lineas_cam = DB::select("SELECT * FROM plano3d_lineas WHERE camara_id = ? AND local_id = ?", [$cid, $local]);
        $actualizadas = [];
        foreach ($lineas_cam as $pl) {
            $origen = (string)$pl["origen"];
            $estado = (string)$pl["estado"];
            if ($origen === "auto" || $estado === "pendiente") {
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

    default:
        http_response_code(400);
        echo json_encode(["ok" => false, "error" => "Acción no válida."]);
}
