<?php

/*
 * libs/lineas3d_geo.php — Puente PHP ↔ Python de la geometría y la
 * autoubicación de cámaras del plano 3D.
 *
 * Aquí vive todo lo que habla con los módulos de `motor/core/plano3d_*.py`:
 *
 *   - ejecutar un módulo Python leyendo/escribiendo JSON por stdin/stdout;
 *   - preparar el payload (cámaras, calibraciones, opciones de encaje);
 *   - recalcular la geometría de las líneas de un local o de una cámara;
 *   - capturar fotogramas y autoubicar una cámara contra su directo;
 *   - aplicar/revertir una pose propuesta y guardar el rastro en
 *     `plano3d_autocalib`.
 *
 * Todas las funciones PÚBLICAS acotan por `local_id` y ninguna expone la URL
 * RTSP. Los ficheros de trabajo viven en `admin/pages/config/planos/lineas3d/`
 * (runtime, gitignored).
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/plano3d.php";
require_once __DIR__ . "/snapshots.php";
require_once __DIR__ . "/lineas3d.php";

/* =========================================================================
 * Ejecución de módulos Python
 * ====================================================================== */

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

/**
 * Ejecuta un script Python con argumentos (no JSON por stdin).
 * @return array{rc:int,out:string}
 */
function l3d_run_py_args(string $script, array $args, int $timeout = 60): array
{
    $py = defined("RUTA_PYTHON") ? RUTA_PYTHON : "python3";
    $abs = rtrim(RUTA_PROYECTO, "/") . "/" . ltrim($script, "/");
    if (!is_file($abs)) {
        return ["rc" => 127, "out" => "no existe $script"];
    }
    $cmd = "timeout " . (int)$timeout . " " . escapeshellarg($py) . " " . escapeshellarg($abs);
    foreach ($args as $a) {
        $cmd .= " " . escapeshellarg((string)$a);
    }
    $cmd .= " 2>/dev/null";
    $out = [];
    $rc = 1;
    @exec($cmd, $out, $rc);
    return ["rc" => (int)$rc, "out" => trim(implode("\n", $out))];
}

/* =========================================================================
 * Payload y recálculo de líneas
 * ====================================================================== */

/** Captura SÍNCRONA de un snapshot fresco (dofoto.py con timeout). */
function l3d_capturar_fresco(array $cam): bool
{
    $id = (int)($cam["id"] ?? 0);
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

/** Aspecto de una imagen concreta (0 si no se puede leer). */
function l3d_aspecto_de_imagen(string $ruta): float
{
    if (!is_file($ruta)) {
        return 0.0;
    }
    $dim = @getimagesize($ruta);
    if (!is_array($dim) || (int)$dim[1] <= 0) {
        return 0.0;
    }
    $a = (float)$dim[0] / (float)$dim[1];
    return ($a > 0.05 && $a < 20.0) ? $a : 0.0;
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
 * Opciones del encaje a muros/puertas.
 * `?snap=0` lo desactiva; `?snap_tol=0.5` y `?snap_angulo=10` lo ajustan.
 */
function l3d_snap_opciones(?array $override = null): array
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
    if (is_array($override)) {
        foreach (["activo", "tol", "angulo"] as $k) {
            if (isset($override[$k])) {
                $opts[$k] = $override[$k];
            }
        }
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
            // v3: pose autoubicada (si aplica, manda sobre el croquis).
            "pose_auto"  => (int)($c["pose_auto"] ?? 0),
            "rumbo"      => isset($c["cam_rumbo"]) ? (float)$c["cam_rumbo"] : null,
            "cam_x"      => isset($c["cam_x"]) ? (float)$c["cam_x"] : null,
            "cam_z"      => isset($c["cam_z"]) ? (float)$c["cam_z"] : null,
            "cam_alto"   => isset($c["cam_alto"]) ? (float)$c["cam_alto"] : null,
            "aspecto"    => isset($c["aspecto"]) ? (float)$c["aspecto"] : 0,
        ];
    }
    return $out;
}

/**
 * Recalcula la geometría 3D de un conjunto de líneas y la guarda.
 * @param array $lineas filas de lineas3d_datos_local()
 * @return int nº de líneas guardadas
 */
function l3d_recalcular(int $local, array $lineas, ?array $maqueta, array $calib, ?array $snap = null): int
{
    if (!$lineas || $maqueta === null) {
        return 0;
    }
    $res = l3d_run_py("motor/core/plano3d_geometry.py", [
        "maqueta" => $maqueta,
        "camaras" => l3d_camaras_py($maqueta),
        "calib"   => l3d_calib_py($calib),
        "lineas"  => array_values($lineas),
        "snap"    => l3d_snap_opciones($snap),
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

/* =========================================================================
 * Autoubicación de cámaras
 * ====================================================================== */

/** Directorio de trabajo (runtime) de las líneas y la autoubicación. */
function l3da_dir(int $local = 0): string
{
    $base = defined("RUTA_PROYECTO")
        ? rtrim(RUTA_PROYECTO, "/") . "/admin/pages/config/planos/"
        : __DIR__ . "/../admin/pages/config/planos/";
    $dir = $base . "lineas3d/";
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    return $dir;
}

/** Rutas de los fotogramas de trabajo de una cámara. */
function l3da_frames(int $cid): array
{
    $out = [];
    foreach (glob(l3da_dir() . "cam{$cid}_auto_*.jpg") ?: [] as $f) {
        $out[] = $f;
    }
    sort($out, SORT_NATURAL);
    return $out;
}

/** Rutas de las previsualizaciones de un borrador. */
function l3da_preview_paths(int $cid, int $bid, string $tipo): string
{
    $tipo = in_array($tipo, ["actual", "propuesta"], true) ? $tipo : "propuesta";
    return l3da_dir() . "cam{$cid}_d{$bid}_{$tipo}.jpg";
}

/** Estado del trabajo de autoubicación de un local. */
function l3da_estado_path(int $local): string
{
    return l3da_dir() . "plano3d_{$local}.autocalib.estado.json";
}

function l3da_estado_leer(int $local): array
{
    $base = ["estado" => "nada", "inicio" => 0, "fin" => 0, "pid" => 0,
             "actual" => 0, "cancelar" => false, "camaras" => [], "mensaje" => ""];
    $path = l3da_estado_path($local);
    if (!is_file($path)) {
        return $base;
    }
    $d = json_decode((string)@file_get_contents($path), true);
    return is_array($d) ? array_merge($base, $d) : $base;
}

function l3da_estado_escribir(int $local, array $st): void
{
    $path = l3da_estado_path($local);
    $tmp = $path . ".tmp";
    @file_put_contents($tmp, json_encode($st, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
    @rename($tmp, $path);
}

/** Marca de cancelación (la lee el proceso en segundo plano). */
function l3da_lock_path(int $local): string
{
    return l3da_dir() . "plano3d_{$local}.autocalib.lock";
}

/** ¿Hay un trabajo vivo? (PID del estado). */
function l3da_en_marcha(int $local): array
{
    $st = l3da_estado_leer($local);
    $pid = (int)($st["pid"] ?? 0);
    $vivo = $pid > 0 && is_dir("/proc/" . $pid);
    return $st + ["vivo" => $vivo, "pid" => $pid];
}

/** Planta de la maqueta que contiene la cámara (o la primera). */
function l3da_planta_de(?array $maqueta, int $cid): array
{
    $cams = lineas3d_camaras_maqueta($maqueta);
    $planta_id = (int)($cams[$cid]["planta_id"] ?? 0);
    foreach ((array)($maqueta["plantas"] ?? []) as $pl) {
        if ((int)($pl["id"] ?? -1) === $planta_id) {
            return $pl;
        }
    }
    return (array)(($maqueta["plantas"] ?? [[]])[0] ?? []);
}

/**
 * Cámara lista para el autocalibrador: maqueta + calibración aplicada.
 * La calibración manda (si viene de una autoubicación o tiene homografía).
 */
function l3da_camara_para_ajuste(int $local, int $cid, ?array $maqueta): ?array
{
    $cams = lineas3d_camaras_maqueta($maqueta);
    $base = $cams[$cid] ?? null;
    if (!$base) {
        return null;
    }
    $calib = lineas3d_calib_local($local);
    $c = $calib[$cid] ?? null;
    $cam = [
        "id" => $cid,
        "planta_id" => (int)$base["planta_id"],
        "cota" => (float)$base["cota"],
        "x" => (float)$base["x"],
        "z" => (float)$base["z"],
        "alto" => (float)$base["alto"],
        "rumbo" => (float)$base["rumbo"],
        "fov" => (float)$base["fov"],
        "alcance" => (float)$base["alcance"],
        "lente" => (string)($base["lente"] ?? "rectilinea"),
        "k1" => (float)($base["k1"] ?? 0),
        "k2" => (float)($base["k2"] ?? 0),
    ];
    if ($c) {
        // Pose aplicada (homografía o autoubicación previa): es la referencia.
        $tiene_pose = !empty($c["homografia"]) || !empty($c["pose_auto"]);
        if ($tiene_pose) {
            foreach (["pitch", "roll"] as $k) {
                if (isset($c[$k])) {
                    $cam[$k] = (float)$c[$k];
                }
            }
            foreach (["cam_x" => "x", "cam_z" => "z", "cam_alto" => "alto",
                      "cam_rumbo" => "rumbo"] as $origen => $destino) {
                if (isset($c[$origen]) && (float)$c[$origen] != 0.0) {
                    $cam[$destino] = (float)$c[$origen];
                }
            }
            if (!empty($c["fov_h"])) {
                $cam["fov"] = (float)$c["fov_h"];
            }
            if (!empty($c["lente"])) {
                $cam["lente"] = (string)$c["lente"];
            }
        } elseif (isset($c["pitch"])) {
            $cam["pitch"] = (float)$c["pitch"];
        }
    }
    return $cam;
}

/** Limpia los fotogramas de trabajo antiguos de una cámara. */
function l3da_limpiar_frames(int $cid): void
{
    foreach (glob(l3da_dir() . "cam{$cid}_auto_*.jpg") ?: [] as $f) {
        @unlink($f);
    }
}

/**
 * Autoubica UNA cámara: captura, ajusta, previsualiza y guarda el borrador.
 *
 * @return array resultado normalizado para la interfaz
 */
function l3da_analizar(int $local, int $cid, array $opts = []): array
{
    $res = ["ok" => false, "camara" => $cid, "paso" => "inicio", "mensaje" => ""];
    if ($local <= 0 || $cid <= 0) {
        return $res + ["mensaje" => "Identificadores inválidos."];
    }
    if (!lineas3d_autocalib_ok()) {
        return $res + ["mensaje" => "Falta aplicar la migración 2026-12-10-plano3d-autocalib.sql."];
    }
    $cam_row = DB::selectOne(
        "SELECT id, descripcion, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
        [$cid, $local]
    );
    if (!$cam_row) {
        return $res + ["mensaje" => "Cámara no encontrada en este local."];
    }
    $maqueta = plano3d_cargar($local, $errs);
    if ($maqueta === null) {
        return $res + ["mensaje" => "El local no tiene maqueta 3D."];
    }
    $cam = l3da_camara_para_ajuste($local, $cid, $maqueta);
    if ($cam === null) {
        return $res + ["mensaje" => "La cámara no está colocada en la maqueta."];
    }
    $planta = l3da_planta_de($maqueta, $cid);
    $cota = (float)($planta["cota"] ?? 0);

    // 1) Fotogramas frescos.
    l3da_limpiar_frames($cid);
    $r = l3d_run_py_args("motor/capturar_frames.py", [
        $cid, (string)$cam_row["url_conexion"], rtrim(RUTA_PROYECTO, "/"),
        l3da_dir(), 3, 1280, 350,
    ], 60);
    $frames = l3da_frames($cid);
    if (!$frames) {
        return $res + ["paso" => "capturando",
                       "mensaje" => "No se pudo capturar ninguna imagen de la cámara."];
    }

    // 2) Ajuste de pose.
    $aspecto = l3d_aspecto_de_imagen($frames[0]);
    $cam_py = $cam;
    $cam_py["aspecto"] = $aspecto > 0.05 ? $aspecto : 0.0;
    $ajuste = l3d_run_py("motor/core/plano3d_autocalib.py", [
        "accion"   => "autocalibrar",
        "camara"   => $cam_py,
        "planta"   => $planta,
        "cota"     => $cota,
        "frames"   => $frames,
        "opts"     => $opts,
    ], 180);
    if (!$ajuste || empty($ajuste["ok"])) {
        $motivo = is_array($ajuste) ? (string)($ajuste["error"] ?? $ajuste["motivo"] ?? "") : "";
        return $res + ["paso" => "analizando",
                       "mensaje" => $motivo !== "" ? $motivo : "El ajuste no devolvió resultados."];
    }

    // 3) Previsualizaciones: pose actual vs. pose propuesta.
    $lineas = array_values(array_filter(lineas3d_datos_local($local), static function ($l) use ($cid) {
        return (int)$l["camara_id"] === $cid;
    }));
    $lineas_py = array_map(static function ($l) {
        return [
            "ax" => $l["pl3_id"] ? (float)$l["ax"] : null,
            "az" => $l["pl3_id"] ? (float)$l["az"] : null,
            "bx" => $l["pl3_id"] ? (float)$l["bx"] : null,
            "bz" => $l["pl3_id"] ? (float)$l["bz"] : null,
        ];
    }, $lineas);

    $bid_tmp = (int)(microtime(true) * 1000) % 100000000;
    $img_actual = l3da_preview_paths($cid, $bid_tmp, "actual");
    $img_prop = l3da_preview_paths($cid, $bid_tmp, "propuesta");
    foreach ([["actual", $cam, $img_actual], ["propuesta", $ajuste["pose"], $img_prop]] as $pv) {
        l3d_run_py("motor/core/plano3d_autocalib.py", [
            "accion" => "preview",
            "frame"  => $frames[0],
            "salida" => $pv[2],
            "planta" => $planta,
            "cota"   => $cota,
            "pose"   => array_merge($cam, $pv[1]),
            "lineas" => $lineas_py,
            "color"  => $pv[0] === "actual" ? [80, 80, 235] : [60, 200, 60],
        ], 60);
    }

    // 4) Borrador con todo el rastro.
    $hash = lineas3d_maqueta_hash($maqueta);
    $pose_anterior = null;
    $calib = lineas3d_calib_local($local);
    if (isset($calib[$cid])) {
        $pose_anterior = $calib[$cid];
    }
    $borrador = lineas3d_autocalib_crear($local, $cid, [
        "planta_id"     => (int)($cam["planta_id"] ?? 0),
        "estado"        => "borrador",
        "pose"          => $ajuste["pose"],
        "lente"         => $ajuste["lente"] ?? "rectilinea",
        "k1"            => $ajuste["k1"] ?? 0,
        "k2"            => $ajuste["k2"] ?? 0,
        "residuo_px"    => $ajuste["residuo_px"] ?? 0,
        "cobertura"     => $ajuste["cobertura"] ?? 0,
        "ambiguedad"    => $ajuste["ambiguedad"] ?? 0,
        "confianza"     => $ajuste["confianza"] ?? 0,
        "maqueta_hash"  => $hash,
        "imagenes"      => ["actual" => basename($img_actual),
                            "propuesta" => basename($img_prop)],
        "pose_anterior" => $pose_anterior ? [
            "x" => $cam["x"], "z" => $cam["z"], "alto" => $cam["alto"],
            "rumbo" => $cam["rumbo"], "pitch" => $cam["pitch"] ?? null,
            "roll" => $cam["roll"] ?? 0, "fov" => $cam["fov"],
            "lente" => $cam["lente"] ?? "rectilinea",
        ] : null,
        "lineas_antes"  => lineas3d_lineas_snapshot($local, $cid),
        "mensaje"       => (string)($ajuste["motivo"] ?? ""),
    ]);
    if (!$borrador) {
        return $res + ["paso" => "guardando",
                       "mensaje" => "No se pudo guardar el borrador."];
    }
    // Renombra las previsualizaciones con el id real del borrador.
    $img_actual2 = l3da_preview_paths($cid, (int)$borrador, "actual");
    $img_prop2 = l3da_preview_paths($cid, (int)$borrador, "propuesta");
    @rename($img_actual, $img_actual2);
    @rename($img_prop, $img_prop2);
    lineas3d_autocalib_actualizar($local, (int)$borrador, [
        "imagenes" => json_encode(["actual" => basename($img_actual2),
                                   "propuesta" => basename($img_prop2)],
                                  JSON_UNESCAPED_SLASHES),
    ]);

    $out = [
        "ok" => true,
        "camara" => $cid,
        "camara_nombre" => (string)($cam_row["descripcion"] ?? ""),
        "paso" => "listo",
        "borrador_id" => (int)$borrador,
        "pose" => $ajuste["pose"],
        "pose_actual" => ["x" => $cam["x"], "z" => $cam["z"], "alto" => $cam["alto"],
                          "rumbo" => $cam["rumbo"], "pitch" => $cam["pitch"] ?? null,
                          "fov" => $cam["fov"], "lente" => $cam["lente"] ?? "rectilinea"],
        "lente" => $ajuste["lente"] ?? "rectilinea",
        "residuo_px" => (float)($ajuste["residuo_px"] ?? 0),
        "cobertura" => (float)($ajuste["cobertura"] ?? 0),
        "ambiguedad" => (float)($ajuste["ambiguedad"] ?? 0),
        "confianza" => (float)($ajuste["confianza"] ?? 0),
        "desplazamiento_m" => (float)($ajuste["desplazamiento_m"] ?? 0),
        "delta" => $ajuste["delta"] ?? [],
        "motivo" => (string)($ajuste["motivo"] ?? ""),
        "mensaje" => (string)($ajuste["motivo"] ?? ""),
        "imagenes" => ["actual" => basename($img_actual2),
                       "propuesta" => basename($img_prop2)],
    ];

    // 5) Modo automático: aplicar si pasa los umbrales del local.
    $ajustes = lineas3d_ajustes($local);
    if ($ajustes["modo"] === "auto" && l3da_apto_auto($out, $ajustes["umbrales"])) {
        $aplicado = l3da_aplicar($local, (int)$borrador, "auto");
        if (!empty($aplicado["ok"])) {
            $out["aplicado"] = true;
            $out["lineas_recalculadas"] = $aplicado["recalculadas"] ?? 0;
        }
    }
    return $out;
}

/** ¿El resultado es lo bastante fiable para aplicarlo solo? */
function l3da_apto_auto(array $r, array $u): bool
{
    return (float)($r["residuo_px"] ?? 99) <= (float)($u["residuo_px"] ?? 6.0)
        && (float)($r["cobertura"] ?? 0) >= (float)($u["cobertura"] ?? 0.55)
        && (float)($r["ambiguedad"] ?? 1) <= (float)($u["ambiguedad"] ?? 0.12)
        && (float)($r["confianza"] ?? 0) >= (float)($u["confianza"] ?? 0.60);
}

/**
 * Aplica un borrador: guarda la pose en la calibración y recalcula las líneas
 * de esa cámara (nunca las `manual`).
 */
function l3da_aplicar(int $local, int $bid, string $por = ""): array
{
    if ($local <= 0 || $bid <= 0 || !lineas3d_autocalib_ok()) {
        return ["ok" => false, "error" => "Borrador no válido."];
    }
    $b = lineas3d_autocalib_obtener($local, $bid);
    if (!$b) {
        return ["ok" => false, "error" => "Borrador no encontrado en este local."];
    }
    if ((string)$b["estado"] === "aplicada" || (string)$b["estado"] === "auto") {
        return ["ok" => true, "recalculadas" => 0, "mensaje" => "Ya estaba aplicado."];
    }
    $pose = is_array($b["pose"]) ? $b["pose"] : null;
    if (!$pose) {
        return ["ok" => false, "error" => "El borrador no tiene pose."];
    }
    $cid = (int)$b["camara_id"];
    $maqueta = plano3d_cargar($local, $errs);
    if ($maqueta === null) {
        return ["ok" => false, "error" => "El local no tiene maqueta 3D."];
    }
    $cam = lineas3d_camaras_maqueta($maqueta)[$cid] ?? null;
    if (!$cam) {
        return ["ok" => false, "error" => "La cámara ya no está en la maqueta."];
    }
    $antes = lineas3d_lineas_snapshot($local, $cid);
    $aspecto = (float)($pose["aspecto"] ?? 0);
    if ($aspecto <= 0.05) {
        $aspecto = l3d_aspecto_camara($cid);
    }
    $fov_h = (float)($pose["fov"] ?? $cam["fov"]);
    $fov_v = $aspecto > 0.05
        ? rad2deg(2 * atan(tan(deg2rad($fov_h) / 2) / $aspecto))
        : 0.0;
    $ok = lineas3d_calib_guardar($local, $cid, [
        "planta_id" => (int)$cam["planta_id"],
        "pitch"     => (float)($pose["pitch"] ?? 0),
        "fov_h"     => $fov_h,
        "fov_v"     => $fov_v,
        "roll"      => (float)($pose["roll"] ?? 0),
        "cam_x"     => (float)($pose["x"] ?? $cam["x"]),
        "cam_z"     => (float)($pose["z"] ?? $cam["z"]),
        "cam_alto"  => (float)($pose["alto"] ?? $cam["alto"]),
        "cam_rumbo" => (float)($pose["rumbo"] ?? $cam["rumbo"]),
        "maqueta_hash" => lineas3d_maqueta_hash($maqueta),
        "confianza" => (float)($b["confianza"] ?? 0),
        "lente"     => (string)($b["lente"] ?? "rectilinea"),
        "k1"        => (float)($b["k1"] ?? 0),
        "k2"        => (float)($b["k2"] ?? 0),
        "aspecto"   => $aspecto,
        "residuo_px" => (float)($b["residuo_px"] ?? 0),
        "cobertura" => (float)($b["cobertura"] ?? 0),
        "metodo"    => "auto",
        "pose_auto" => 1,
        "autocalib_en" => date("Y-m-d H:i:s"),
        "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
    ]);
    if (!$ok) {
        return ["ok" => false, "error" => "No se pudo guardar la calibración."];
    }
    // Recalcula SOLO las líneas de esa cámara y respeta las manuales.
    $calib = lineas3d_calib_local($local);
    $propias = array_values(array_filter(lineas3d_datos_local($local), static function ($l) use ($cid) {
        return (int)$l["camara_id"] === $cid && (string)($l["pl3_origen"] ?? "") !== "manual";
    }));
    $n = l3d_recalcular($local, $propias, $maqueta, $calib);
    $despues = lineas3d_lineas_snapshot($local, $cid);
    lineas3d_autocalib_actualizar($local, $bid, [
        "lineas_antes" => json_encode($antes, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE),
        "lineas_despues" => json_encode($despues, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE),
        "confianza" => (float)($b["confianza"] ?? 0),
    ]);
    $estado = (string)$b["estado"] === "auto" || $por === "auto" ? "auto" : "aplicada";
    lineas3d_autocalib_marcar($local, $bid, $estado, $por);
    return ["ok" => true, "recalculadas" => $n,
            "lineas_antes" => $antes, "lineas_despues" => $despues];
}

/** Revierte la última autoubicación aplicada de una cámara. */
function l3da_revertir(int $local, int $cid, string $por = ""): array
{
    $b = lineas3d_autocalib_ultima($local, $cid);
    if (!$b) {
        return ["ok" => false, "error" => "No hay ninguna autoubicación aplicada en esa cámara."];
    }
    $maqueta = plano3d_cargar($local, $errs);
    if ($maqueta === null) {
        return ["ok" => false, "error" => "El local no tiene maqueta 3D."];
    }
    $cam = lineas3d_camaras_maqueta($maqueta)[$cid] ?? null;
    if (!$cam) {
        return ["ok" => false, "error" => "La cámara ya no está en la maqueta."];
    }
    // Vuelve a la pose de la maqueta y borra la pose automática.
    $anterior = is_array($b["pose_anterior"]) ? $b["pose_anterior"] : null;
    lineas3d_calib_guardar($local, $cid, [
        "planta_id" => (int)$cam["planta_id"],
        "pitch"     => $anterior["pitch"] ?? null,
        "fov_h"     => $anterior["fov"] ?? $cam["fov"],
        "fov_v"     => 0.0,
        "roll"      => $anterior["roll"] ?? 0,
        "cam_x"     => $cam["x"], "cam_z" => $cam["z"],
        "cam_alto"  => $cam["alto"], "cam_rumbo" => $cam["rumbo"],
        "maqueta_hash" => lineas3d_maqueta_hash($maqueta),
        "confianza" => 0.4,
        "lente"     => (string)($anterior["lente"] ?? $cam["lente"] ?? "rectilinea"),
        "metodo"    => "plano2d",
        "pose_auto" => 0,
        "autocalib_en" => null,
        "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
    ]);
    // Restaura las líneas tal y como estaban antes de aplicar.
    $n = 0;
    if (is_array($b["lineas_antes"]) && $b["lineas_antes"]) {
        $n = lineas3d_lineas_restaurar($local, $cid, $b["lineas_antes"]);
    } else {
        $calib = lineas3d_calib_local($local);
        $propias = array_values(array_filter(lineas3d_datos_local($local), static function ($l) use ($cid) {
            return (int)$l["camara_id"] === $cid;
        }));
        $n = l3d_recalcular($local, $propias, $maqueta, $calib);
    }
    lineas3d_autocalib_marcar($local, (int)$b["id"], "revertida", $por);
    return ["ok" => true, "recalculadas" => $n];
}

/** ¿Hay un trabajo vivo? Devuelve el estado del lock. */
function l3da_bloqueado(int $local): bool
{
    $lock = l3da_lock_path($local);
    $fh = @fopen($lock, "c");
    if (!$fh) {
        return false;
    }
    $libre = flock($fh, LOCK_EX | LOCK_NB);
    if ($libre) {
        flock($fh, LOCK_UN);
    }
    fclose($fh);
    return !$libre;
}

/**
 * Lanza la autoubicación en segundo plano (una o varias cámaras).
 * @param array $camaras ids; vacío = todas las cámaras colocadas en la maqueta
 */
function l3da_lanzar(int $local, array $camaras = []): array
{
    if ($local <= 0) {
        return ["ok" => false, "error" => "Local no válido."];
    }
    if (!lineas3d_autocalib_ok()) {
        return ["ok" => false, "error" => "Falta aplicar la migración 2026-12-10-plano3d-autocalib.sql."];
    }
    if (l3da_bloqueado($local)) {
        $st = l3da_estado_leer($local);
        return ["ok" => true, "estado" => $st, "mensaje" => "Ya hay un trabajo en marcha."];
    }
    $maqueta = plano3d_cargar($local, $errs);
    if ($maqueta === null) {
        return ["ok" => false, "error" => "El local no tiene maqueta 3D."];
    }
    $colocadas = array_keys(lineas3d_camaras_maqueta($maqueta));
    $ids = [];
    if ($camaras) {
        foreach ($camaras as $c) {
            $c = (int)$c;
            if (in_array($c, $colocadas, true)) {
                $ids[] = $c;
            }
        }
    } else {
        $ids = $colocadas;
    }
    if (!$ids) {
        return ["ok" => false, "error" => "No hay cámaras colocadas en la maqueta."];
    }

    $st = [
        "estado" => "ejecutando", "inicio" => time(), "fin" => 0, "pid" => 0,
        "actual" => 0, "cancelar" => false, "mensaje" => "Preparando la autoubicación…",
        "camaras" => array_map(static function ($id) {
            return ["id" => $id, "paso" => "en_cola", "mensaje" => "", "borrador_id" => 0];
        }, $ids),
    ];
    l3da_estado_escribir($local, $st);

    $runner = __DIR__ . "/../admin/pages/config/plano3d/autocalib_run.php";
    if (!is_file($runner)) {
        return ["ok" => false, "error" => "Falta el ejecutor autocalib_run.php."];
    }
    $php = PHP_BINARY !== "" ? PHP_BINARY : "php";
    $log = l3da_dir() . "plano3d_{$local}.autocalib.log";
    $cmd = "setsid nohup " . escapeshellarg($php) . " " . escapeshellarg($runner)
        . " " . $local . " " . escapeshellarg(implode(",", $ids))
        . " >> " . escapeshellarg($log) . " 2>&1 < /dev/null & echo $!";
    $pid = (int)shell_exec($cmd);
    $st = l3da_estado_leer($local);
    $st["pid"] = $pid;
    if ($pid <= 0) {
        $st["estado"] = "error";
        $st["mensaje"] = "No se pudo lanzar el proceso.";
    }
    l3da_estado_escribir($local, $st);
    return ["ok" => $pid > 0, "pid" => $pid, "camaras" => $ids,
            "estado" => $st, "error" => $pid > 0 ? "" : "No se pudo lanzar el proceso."];
}

/* =========================================================================
 * Fotograma para la calibración (imagen fresca, acotada por local)
 * ====================================================================== */

/**
 * Devuelve un fotograma utilizable de la cámara para calibrar a mano.
 *
 * Reutiliza el último fotograma de trabajo si es reciente; si no, captura uno
 * nuevo con `capturar_frames.py` (1280 px). Si la captura falla, cae al
 * snapshot de la rejilla de cámaras. Nunca abre dos streams a la vez sobre la
 * misma cámara (flock por cámara).
 *
 * @return array{ok:bool,ruta?:string,origen?:string,edad?:int,motivo?:string}
 */
function l3da_frame_para_calibrar(int $local, int $cid, bool $forzar = false, int $edad_max = 20): array
{
    if ($local <= 0 || $cid <= 0) {
        return ["ok" => false, "motivo" => "Identificadores inválidos."];
    }
    $cam = DB::selectOne(
        "SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
        [$cid, $local]
    );
    if (!$cam) {
        return ["ok" => false, "motivo" => "Cámara no encontrada en este local."];
    }

    // 1) Fotograma de trabajo reciente (rápido, sin abrir stream).
    $frescos = l3da_frames($cid);
    if (!$forzar && $frescos) {
        $ultimo = end($frescos);
        $edad = time() - (int)@filemtime($ultimo);
        if ($edad <= $edad_max) {
            return ["ok" => true, "ruta" => $ultimo, "origen" => "fresco", "edad" => $edad];
        }
    }

    // 2) Captura nueva (un proceso por cámara, con timeout).
    $t0 = time();
    $lock = l3da_dir() . "cam{$cid}.captura.lock";
    $destino = l3da_dir();
    $py = defined("RUTA_PYTHON") ? RUTA_PYTHON : "python3";
    $script = rtrim(RUTA_PROYECTO, "/") . "/motor/capturar_frames.py";
    if (is_file($script) && (string)$cam["url_conexion"] !== "") {
        $cmd = "timeout 15 " . escapeshellarg($py) . " " . escapeshellarg($script)
            . " " . escapeshellarg((string)$cid)
            . " " . escapeshellarg((string)$cam["url_conexion"])
            . " " . escapeshellarg(rtrim(RUTA_PROYECTO, "/"))
            . " " . escapeshellarg($destino)
            . " 1 1280 0 2>/dev/null";
        // flock -n: si ya hay una captura en marcha, no se duplica.
        @exec("flock -n " . escapeshellarg($lock) . " " . $cmd);
        // El nombre del fichero se reutiliza, así que se mira la fecha.
        $mejor = null;
        $mejor_mt = 0;
        foreach (l3da_frames($cid) as $f) {
            $mt = (int)@filemtime($f);
            if (is_file($f) && $mt >= $t0 && $mt >= $mejor_mt) {
                $mejor = $f;
                $mejor_mt = $mt;
            }
        }
        if ($mejor !== null) {
            return ["ok" => true, "ruta" => $mejor, "origen" => "fresco", "edad" => 0];
        }
    }

    // 3) Último recurso: el snapshot de la rejilla.
    $snap = snapshot_abs($cid);
    if (is_file($snap)) {
        return ["ok" => true, "ruta" => $snap, "origen" => "snapshot",
                "edad" => max(0, time() - (int)@filemtime($snap))];
    }
    // 4) Intento síncrono con dofoto (deja el snapshot compartido).
    if (l3d_capturar_fresco($cam) && is_file($snap)) {
        return ["ok" => true, "ruta" => $snap, "origen" => "snapshot", "edad" => 0];
    }
    return ["ok" => false, "motivo" => "No se pudo obtener ninguna imagen de la cámara."];
}
