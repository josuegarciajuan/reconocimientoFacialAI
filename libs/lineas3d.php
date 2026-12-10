<?php

/*
 * libs/lineas3d.php — Líneas de vigilancia sobre el plano 3D (Fase 2026-12-09).
 *
 * Puente entre las líneas dibujadas sobre la imagen de cada cámara (`lineas`),
 * su representación en el plano 2D (`lineas_plano`) y su posición en la maqueta
 * 3D (`plano3d_lineas`). La calibración óptica por cámara vive en
 * `plano3d_camara_calib` (independiente de `camaras.calib`, que es de
 * reconocimiento facial).
 *
 * Este módulo SOLO accede a datos y normaliza. Los cálculos geométricos y la
 * verificación visual en directo se hacen en Python (motor/core/plano3d_*.py)
 * para no meter OpenCV ni trigonometría pesada en el proceso web.
 *
 * Contrato:
 *   - Todas las funciones PÚBLICAS acotan por `local_id`.
 *   - Si las tablas todavía no existen (migración pendiente) devuelven vacío en
 *     lugar de romper la pestaña Plano.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/plano3d.php";

/** Versión del algoritmo de geometría; cambia al rehacer los cálculos. */
if (!defined("LINEAS3D_ALGORITMO_VERSION")) {
    define("LINEAS3D_ALGORITMO_VERSION", 3);
}

/** ¿Están creadas las tablas del plano 3D de líneas? (cacheada por petición). */
function lineas3d_tablas_ok(?bool $recalcular = null): bool
{
    static $ok = null;
    if ($recalcular !== null) {
        $ok = $recalcular;
    }
    if ($ok !== null) {
        return $ok;
    }
    try {
        $fila = DB::selectOne("SHOW TABLES LIKE 'plano3d_lineas'");
        $fk = DB::selectOne("SHOW TABLES LIKE 'plano3d_camara_calib'");
        $ok = $fila !== null && $fk !== null;
        if ($ok) {
            // Requiere las columnas de la v2 (puntos/version, homografia/version).
            $c1 = DB::selectOne("SHOW COLUMNS FROM plano3d_lineas LIKE 'algoritmo_version'");
            $c2 = DB::selectOne("SHOW COLUMNS FROM plano3d_camara_calib LIKE 'homografia'");
            $c3 = DB::selectOne("SHOW COLUMNS FROM plano3d_camara_calib LIKE 'algoritmo_version'");
            $ok = $c1 !== null && $c2 !== null && $c3 !== null;
        }
    } catch (Throwable $e) {
        $ok = false;
    }
    return $ok;
}

/** Normaliza cadenas de una fila (BD latin1) a UTF-8 válido para json_encode. */
function lineas3d_utf8(array $row): array
{
    foreach ($row as $k => $v) {
        if (is_string($v) && $v !== "" && function_exists("mb_check_encoding") && !mb_check_encoding($v, "UTF-8")) {
            $row[$k] = mb_convert_encoding($v, "UTF-8", "latin1");
        }
    }
    return $row;
}

/** Directorio runtime de calibraciones visuales (gitignored). */
function lineas3d_runtime_dir(): string
{
    $dir = plano_dir() . "lineas3d";
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    return $dir;
}

/** Ruta de la foto de referencia de una cámara para verificación de deriva. */
function lineas3d_ref_frame_path(int $camara_id): string
{
    return lineas3d_runtime_dir() . "/cam" . (int)$camara_id . ".ref.jpg";
}

/** Huella estable de la maqueta (para invalidar calibraciones al cambiar el plano). */
function lineas3d_maqueta_hash(?array $maqueta): string
{
    if (!is_array($maqueta)) {
        return "";
    }
    // Solo lo que afecta a la geometría: plantas, contornos, muros y cámaras.
    $mini = [];
    foreach (($maqueta["plantas"] ?? []) as $pl) {
        $mini["plantas"][] = [
            "id" => (int)($pl["id"] ?? 0),
            "cota" => (float)($pl["cota"] ?? 0),
            "contorno" => $pl["contorno"] ?? [],
            "muros" => $pl["muros"] ?? [],
            "camaras" => array_map(static function ($c) {
                return [
                    "id" => (int)($c["id"] ?? 0),
                    "x" => (float)($c["x"] ?? 0),
                    "z" => (float)($c["z"] ?? 0),
                    "alto" => (float)($c["alto"] ?? 0),
                    "rumbo" => (float)($c["rumbo"] ?? 0),
                    "fov" => (float)($c["fov"] ?? 0),
                    "lente" => (string)($c["lente"] ?? "rectilinea"),
                ];
            }, (array)($pl["camaras"] ?? [])),
        ];
    }
    return hash("sha256", (string)json_encode($mini));
}

/**
 * Indexa las cámaras de la maqueta por id.
 * @return array<int, array{planta_id:int,x:float,z:float,alto:float,rumbo:float,fov:float}>
 */
function lineas3d_camaras_maqueta(?array $maqueta): array
{
    $out = [];
    foreach ((array)($maqueta["plantas"] ?? []) as $pl) {
        foreach ((array)($pl["camaras"] ?? []) as $c) {
            $id = (int)($c["id"] ?? 0);
            if ($id <= 0) {
                continue;
            }
            $out[$id] = [
                "planta_id" => (int)($pl["id"] ?? 0),
                "cota"      => (float)($pl["cota"] ?? 0),
                "x"         => (float)($c["x"] ?? 0),
                "z"         => (float)($c["z"] ?? 0),
                "alto"      => (float)($c["alto"] ?? 2.4),
                "rumbo"     => (float)($c["rumbo"] ?? 0),
                "fov"       => (float)($c["fov"] ?? 68),
                "alcance"   => (float)($c["alcance"] ?? 8.0),
                "nombre"    => (string)($c["nombre"] ?? ""),
                "num"       => (int)($c["num"] ?? 0),
                // Modelo de lente (v3). Opcional en la maqueta; por defecto
                // rectilínea, que es el comportamiento histórico.
                "lente"     => (string)($c["lente"] ?? "rectilinea"),
                "k1"        => (float)($c["k1"] ?? 0),
                "k2"        => (float)($c["k2"] ?? 0),
            ];
        }
    }
    return $out;
}

/**
 * Datos completos de las líneas de un local para el visor 3D.
 * Mezcla: `lineas` + `lineas_plano` (para el ancla 2D) + `plano3d_lineas`.
 * @return array<int, array<string,mixed>>
 */
function lineas3d_datos_local(int $local_id): array
{
    if ($local_id <= 0) {
        return [];
    }
    if (!lineas3d_tablas_ok()) {
        return [];
    }
    $filas = DB::select(
        "SELECT l.id AS linea_id, l.nombre AS linea_nombre,
                l.x1 AS img_x1, l.y1 AS img_y1, l.x2 AS img_x2, l.y2 AS img_y2,
                l.camara_id,
                lp.id AS plano_id, lp.x1 AS plano_x1, lp.y1 AS plano_y1,
                lp.x2 AS plano_x2, lp.y2 AS plano_y2,
                pl3.id AS pl3_id, pl3.planta_id, pl3.ax, pl3.az, pl3.bx, pl3.bz,
                pl3.cota, pl3.alto AS pl3_alto, pl3.confianza AS pl3_confianza,
                pl3.estado AS pl3_estado, pl3.origen AS pl3_origen,
                pl3.puntos, pl3.algoritmo_version AS pl3_algoritmo_version,
                pl3.verificada_en
           FROM lineas l
           JOIN camaras c ON c.id = l.camara_id AND c.local_id = ?
      LEFT JOIN lineas_plano lp ON lp.linea_id = l.id AND lp.eliminada = 0
      LEFT JOIN plano3d_lineas pl3 ON pl3.linea_id = l.id
          WHERE l.eliminada = 0
       ORDER BY l.camara_id ASC, l.id ASC",
        [$local_id]
    );
    return array_map("lineas3d_utf8", $filas);
}

/** Calibración óptica de todas las cámaras del local. */
function lineas3d_calib_local(int $local_id): array
{
    if ($local_id <= 0 || !lineas3d_tablas_ok()) {
        return [];
    }
    $filas = DB::select("SELECT * FROM plano3d_camara_calib WHERE local_id = ?", [$local_id]);
    $out = [];
    foreach ($filas as $f) {
        if (!empty($f["homografia"])) {
            $h = json_decode((string)$f["homografia"], true);
            $f["homografia"] = is_array($h) ? $h : null;
        } else {
            $f["homografia"] = null;
        }
        if (!empty($f["puntos"] ?? null) && is_string($f["puntos"])) {
            $p = json_decode((string)$f["puntos"], true);
            $f["puntos"] = is_array($p) ? $p : null;
        } elseif (isset($f["puntos"])) {
            $f["puntos"] = null;
        }
        $out[(int)$f["camara_id"]] = $f;
    }
    return $out;
}

/**
 * Guarda (inserta o actualiza) una línea 3D con validación estricta.
 * @return array{ok:bool,error?:string,id?:int}
 */
function lineas3d_guardar_linea(int $local_id, int $linea_id, array $d): array
{
    if ($local_id <= 0 || $linea_id <= 0) {
        return ["ok" => false, "error" => "Identificadores inválidos."];
    }
    if (!lineas3d_tablas_ok()) {
        return ["ok" => false, "error" => "Falta aplicar la migración del plano 3D."];
    }
    // La línea debe pertenecer a una cámara del local de la sesión.
    $row = DB::selectOne(
        "SELECT l.id, l.camara_id FROM lineas l
           JOIN camaras c ON c.id = l.camara_id
          WHERE l.id = ? AND c.local_id = ? AND l.eliminada = 0",
        [$linea_id, $local_id]
    );
    if (!$row) {
        return ["ok" => false, "error" => "La línea no pertenece a este local."];
    }
    $num = static function ($v, float $def = 0.0): float {
        return is_numeric($v) ? (float)$v : $def;
    };
    foreach (["ax", "az", "bx", "bz"] as $k) {
        if (!array_key_exists($k, $d) || !is_numeric($d[$k]) || !is_finite((float)$d[$k])) {
            return ["ok" => false, "error" => "Coordenada $k inválida."];
        }
    }
    $estado = (string)($d["estado"] ?? "pendiente");
    if (!in_array($estado, ["verificada", "sin_verificar", "pendiente", "deriva"], true)) {
        $estado = "pendiente";
    }
    $origen = (string)($d["origen"] ?? "auto");
    if (!in_array($origen, ["auto", "plano2d", "manual", "calibrada"], true)) {
        $origen = "auto";
    }
    $planta = (int)($d["planta_id"] ?? 0);
    $cota = $num($d["cota"] ?? 0);
    $alto = max(0.2, min(12.0, $num($d["alto"] ?? 2.0, 2.0)));
    $conf = max(0.0, min(1.0, $num($d["confianza"] ?? 0)));
    $verificada = !empty($d["verificada_en"]) ? (string)$d["verificada_en"] : null;
    $puntos = null;
    if (isset($d["puntos"]) && is_array($d["puntos"])) {
        $limpio = [];
        foreach ($d["puntos"] as $p) {
            if (is_array($p) && count($p) >= 2 && is_numeric($p[0]) && is_numeric($p[1])) {
                $limpio[] = [round((float)$p[0], 3), round((float)$p[1], 3)];
            }
        }
        $puntos = count($limpio) >= 2 ? json_encode($limpio, JSON_UNESCAPED_SLASHES) : null;
    } elseif (is_string($d["puntos"] ?? null) && $d["puntos"] !== "") {
        $puntos = $d["puntos"];
    }
    $algoritmo = (int)($d["algoritmo_version"] ?? LINEAS3D_ALGORITMO_VERSION);

    DB::beginTransaction();
    try {
        $cam = (int)$row["camara_id"];
        $existe = DB::selectOne("SELECT id FROM plano3d_lineas WHERE linea_id = ?", [$linea_id]);
        if ($existe) {
            DB::execute(
                "UPDATE plano3d_lineas
                    SET camara_id=?, local_id=?, planta_id=?, ax=?, az=?, bx=?, bz=?,
                        cota=?, alto=?, confianza=?, estado=?, origen=?, verificada_en=?,
                        puntos=?, algoritmo_version=?, updated=NOW()
                  WHERE linea_id=?",
                [$cam, $local_id, $planta, $num($d["ax"]), $num($d["az"]),
                 $num($d["bx"]), $num($d["bz"]), $cota, $alto, $conf, $estado, $origen,
                 $verificada, $puntos, $algoritmo, $linea_id]
            );
            $id = (int)$existe["id"];
        } else {
            $id = DB::insert(
                "INSERT INTO plano3d_lineas
                    (linea_id, camara_id, local_id, planta_id, ax, az, bx, bz,
                     cota, alto, confianza, estado, origen, verificada_en, puntos, algoritmo_version)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [$linea_id, $cam, $local_id, $planta, $num($d["ax"]), $num($d["az"]),
                 $num($d["bx"]), $num($d["bz"]), $cota, $alto, $conf, $estado, $origen,
                 $verificada, $puntos, $algoritmo]
            );
        }
        DB::commit();
    } catch (Throwable $e) {
        DB::rollBack();
        return ["ok" => false, "error" => "No se pudo guardar la línea: " . $e->getMessage()];
    }
    return ["ok" => true, "id" => $id];
}

/** Borra la posición 3D de una línea (vuelve a pendiente en el siguiente análisis). */
function lineas3d_borrar_linea(int $local_id, int $linea_id): bool
{
    if ($local_id <= 0 || $linea_id <= 0 || !lineas3d_tablas_ok()) {
        return false;
    }
    return DB::execute(
        "DELETE pl FROM plano3d_lineas pl
           JOIN camaras c ON c.id = pl.camara_id
          WHERE pl.linea_id = ? AND c.local_id = ?",
        [$linea_id, $local_id]
    ) >= 0;
}

/** Guarda la calibración óptica de una cámara del local. */
function lineas3d_calib_guardar(int $local_id, int $camara_id, array $d): bool
{
    if ($local_id <= 0 || $camara_id <= 0 || !lineas3d_tablas_ok()) {
        return false;
    }
    $cam = DB::selectOne("SELECT id FROM camaras WHERE id = ? AND local_id = ?", [$camara_id, $local_id]);
    if (!$cam) {
        return false;
    }
    $num = static function ($v, float $def = 0.0): float {
        return is_numeric($v) ? (float)$v : $def;
    };
    $homografia = null;
    if (isset($d["homografia"]) && is_array($d["homografia"]) && count($d["homografia"]) >= 9) {
        $vals = array_slice(array_values($d["homografia"]), 0, 9);
        $homografia = json_encode(array_map(static function ($v) {
            return round((float)$v, 8);
        }, $vals), JSON_UNESCAPED_SLASHES);
    } elseif (isset($d["homografia"]) && is_string($d["homografia"]) && $d["homografia"] !== "") {
        $homografia = $d["homografia"];
    }

    // Columnas base (siempre presentes) + columnas de la v3 si la migración
    // `2026-12-10-plano3d-autocalib.sql` ya está aplicada.
    $datos = [
        "local_id"     => $local_id,
        "planta_id"    => (int)($d["planta_id"] ?? 0),
        "pitch"        => max(-89.0, min(89.0, $num($d["pitch"] ?? 0))),
        "fov_h"        => max(10.0, min(170.0, $num($d["fov_h"] ?? 68, 68))),
        "fov_v"        => max(10.0, min(170.0, $num($d["fov_v"] ?? 43, 43))),
        "roll"         => max(-45.0, min(45.0, $num($d["roll"] ?? 0))),
        "cam_x"        => $num($d["cam_x"] ?? 0),
        "cam_z"        => $num($d["cam_z"] ?? 0),
        "cam_alto"     => $num($d["cam_alto"] ?? 2.4, 2.4),
        "cam_rumbo"    => $num($d["cam_rumbo"] ?? 0),
        "maqueta_hash" => substr((string)($d["maqueta_hash"] ?? ""), 0, 64),
        "confianza"    => max(0.0, min(1.0, $num($d["confianza"] ?? 0))),
        "homografia"   => $homografia,
        "algoritmo_version" => (int)($d["algoritmo_version"] ?? LINEAS3D_ALGORITMO_VERSION),
    ];
    $cols = lineas3d_calib_columnas();
    if (isset($cols["lente"])) {
        $lente = strtolower(trim((string)($d["lente"] ?? "")));
        if (!in_array($lente, ["rectilinea", "gran_angular", "ojo_de_pez", "equisolida"], true)) {
            $lente = "rectilinea";
        }
        $datos["lente"] = $lente;
    }
    foreach (["k1", "k2", "residuo_px"] as $k) {
        if (isset($cols[$k]) && isset($d[$k]) && is_numeric($d[$k])) {
            $datos[$k] = (float)$d[$k];
        }
    }
    if (isset($cols["cobertura"]) && isset($d["cobertura"]) && is_numeric($d["cobertura"])) {
        $datos["cobertura"] = max(0.0, min(1.0, (float)$d["cobertura"]));
    }
    if (isset($cols["aspecto"]) && isset($d["aspecto"]) && is_numeric($d["aspecto"])) {
        $asp = (float)$d["aspecto"];
        $datos["aspecto"] = ($asp > 0.05 && $asp < 20.0) ? $asp : 0.0;
    }
    if (isset($cols["metodo"])) {
        $metodo = strtolower(trim((string)($d["metodo"] ?? "")));
        if (!in_array($metodo, ["manual", "plano2d", "auto", "homografia"], true)) {
            $metodo = "";
        }
        $datos["metodo"] = $metodo;
    }
    if (isset($cols["pose_auto"])) {
        $datos["pose_auto"] = !empty($d["pose_auto"]) ? 1 : 0;
    }
    if (isset($cols["autocalib_en"])) {
        $datos["autocalib_en"] = !empty($d["autocalib_en"]) ? (string)$d["autocalib_en"] : null;
    }
    if (isset($cols["puntos"]) && isset($d["puntos"])) {
        // Pares de la calibración manual: [{img:[u,v], world:[x,y,z]}, ...]
        $pares = null;
        if (is_array($d["puntos"])) {
            $limpio = [];
            foreach ($d["puntos"] as $p) {
                if (!is_array($p) || !is_array($p["img"] ?? null) || !is_array($p["world"] ?? null)) {
                    continue;
                }
                $img = array_slice(array_values($p["img"]), 0, 2);
                $wd = array_slice(array_values($p["world"]), 0, 3);
                if (count($img) < 2 || count($wd) < 2) {
                    continue;
                }
                $fila = ["img" => [round((float)$img[0], 2), round((float)$img[1], 2)],
                         "world" => [round((float)$wd[0], 3), round((float)$wd[1], 3)]];
                if (count($wd) >= 3) {
                    $fila["world"][] = round((float)$wd[2], 3);
                }
                $limpio[] = $fila;
            }
            $pares = $limpio ? json_encode($limpio, JSON_UNESCAPED_SLASHES) : null;
        } elseif (is_string($d["puntos"]) && $d["puntos"] !== "") {
            $pares = $d["puntos"];
        }
        if ($pares !== null) {
            $datos["puntos"] = $pares;
        }
    }

    $campos = array_keys($datos);
    $marcas = implode(",", array_fill(0, count($campos), "?"));
    $updates = [];
    foreach ($campos as $c) {
        if ($c === "local_id") {
            continue;
        }
        $updates[] = "$c=VALUES($c)";
    }
    $updates[] = "updated=NOW()";
    $sql = "INSERT INTO plano3d_camara_calib (camara_id," . implode(",", $campos) . ")
            VALUES (?," . $marcas . ")
            ON DUPLICATE KEY UPDATE " . implode(", ", $updates);
    try {
        DB::execute($sql, array_merge([$camara_id], array_values($datos)));
        return true;
    } catch (Throwable $e) {
        return false;
    }
}

/** Columnas reales de `plano3d_camara_calib` (cacheada por petición). */
function lineas3d_calib_columnas(): array
{
    static $cols = null;
    if ($cols !== null) {
        return $cols;
    }
    $cols = [];
    try {
        foreach (DB::select("SHOW COLUMNS FROM plano3d_camara_calib") as $f) {
            $cols[(string)($f["Field"] ?? "")] = true;
        }
    } catch (Throwable $e) {
        $cols = [];
    }
    return $cols;
}

/** Estado agregado (verificadas / sin verificar / pendientes) de un local. */
function lineas3d_resumen(array $lineas): array
{
    $r = ["total" => 0, "verificadas" => 0, "sin_verificar" => 0, "pendientes" => 0, "deriva" => 0];
    foreach ($lineas as $l) {
        $r["total"]++;
        $e = (string)($l["pl3_estado"] ?? "");
        if ($e === "") {
            $r["pendientes"]++;
        } elseif ($e === "verificada") {
            $r["verificadas"]++;
        } elseif ($e === "sin_verificar") {
            $r["sin_verificar"]++;
        } elseif ($e === "deriva") {
            $r["deriva"]++;
        } else {
            $r["pendientes"]++;
        }
    }
    return $r;
}

/* -------------------------------------------------------------------------
 * Autoubicación de cámaras (v3, 2026-12-10)
 *
 * Borradores de pose calculados contra el directo, con sus métricas y las
 * líneas antes/después. Todo acotado por `local_id`. Si la migración
 * `2026-12-10-plano3d-autocalib.sql` no está aplicada, las funciones devuelven
 * vacío/false y el panel sigue funcionando.
 * ---------------------------------------------------------------------- */

/** ¿Están aplicadas las tablas/columnas de la autoubicación? (cacheada). */
function lineas3d_autocalib_ok(?bool $recalcular = null): bool
{
    static $ok = null;
    if ($recalcular !== null) {
        $ok = $recalcular;
    }
    if ($ok !== null) {
        return $ok;
    }
    try {
        $t = DB::selectOne("SHOW TABLES LIKE 'plano3d_autocalib'");
        $a = DB::selectOne("SHOW TABLES LIKE 'plano3d_ajustes'");
        $ok = $t !== null && $a !== null && isset(lineas3d_calib_columnas()["lente"]);
    } catch (Throwable $e) {
        $ok = false;
    }
    return $ok;
}

/** Modos válidos de aplicación de la autoubicación. */
function lineas3d_modos_autocalib(): array
{
    return ["revisar", "auto", "avisar"];
}

/** Ajustes del plano 3D de un local (modo + umbrales). */
function lineas3d_ajustes(int $local_id): array
{
    $def = [
        "modo" => "revisar",
        "umbrales" => [
            "residuo_px" => 6.0,
            "cobertura" => 0.55,
            "ambiguedad" => 0.12,
            "confianza" => 0.60,
        ],
    ];
    if ($local_id <= 0 || !lineas3d_autocalib_ok()) {
        return $def;
    }
    try {
        $fila = DB::selectOne("SELECT autocalib_modo, umbrales FROM plano3d_ajustes WHERE local_id = ?", [$local_id]);
    } catch (Throwable $e) {
        return $def;
    }
    if (!$fila) {
        return $def;
    }
    $modo = (string)($fila["autocalib_modo"] ?? "revisar");
    $def["modo"] = in_array($modo, lineas3d_modos_autocalib(), true) ? $modo : "revisar";
    $extra = json_decode((string)($fila["umbrales"] ?? ""), true);
    if (is_array($extra)) {
        foreach ($extra as $k => $v) {
            if (is_numeric($v) && isset($def["umbrales"][$k])) {
                $def["umbrales"][$k] = (float)$v;
            }
        }
    }
    return $def;
}

/** Guarda los ajustes del plano 3D de un local. */
function lineas3d_ajustes_guardar(int $local_id, array $d): bool
{
    if ($local_id <= 0 || !lineas3d_autocalib_ok()) {
        return false;
    }
    $modo = (string)($d["modo"] ?? "revisar");
    if (!in_array($modo, lineas3d_modos_autocalib(), true)) {
        return false;
    }
    $actual = lineas3d_ajustes($local_id);
    $umbrales = $actual["umbrales"];
    if (is_array($d["umbrales"] ?? null)) {
        foreach ($d["umbrales"] as $k => $v) {
            if (is_numeric($v) && isset($umbrales[$k])) {
                $umbrales[$k] = (float)$v;
            }
        }
    }
    try {
        DB::execute(
            "INSERT INTO plano3d_ajustes (local_id, autocalib_modo, umbrales)
             VALUES (?,?,?)
             ON DUPLICATE KEY UPDATE autocalib_modo=VALUES(autocalib_modo),
                                     umbrales=VALUES(umbrales), updated=NOW()",
            [$local_id, $modo, json_encode($umbrales, JSON_UNESCAPED_SLASHES)]
        );
        return true;
    } catch (Throwable $e) {
        return false;
    }
}

/** ¿La cámara pertenece al local? Devuelve la fila de `camaras` o null. */
function lineas3d_camara_del_local(int $local_id, int $camara_id): ?array
{
    if ($local_id <= 0 || $camara_id <= 0) {
        return null;
    }
    try {
        return DB::selectOne(
            "SELECT id, descripcion FROM camaras WHERE id = ? AND local_id = ?",
            [$camara_id, $local_id]
        );
    } catch (Throwable $e) {
        return null;
    }
}

/**
 * Crea un borrador de autoubicación.
 * @return int|false id del borrador
 */
function lineas3d_autocalib_crear(int $local_id, int $camara_id, array $d)
{
    if ($local_id <= 0 || $camara_id <= 0 || !lineas3d_autocalib_ok()) {
        return false;
    }
    $enc = static function ($v): ?string {
        if ($v === null || $v === "") {
            return null;
        }
        if (is_string($v)) {
            return $v;
        }
        return json_encode($v, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    };
    $lente = strtolower(trim((string)($d["lente"] ?? "rectilinea")));
    if (!in_array($lente, ["rectilinea", "gran_angular", "ojo_de_pez", "equisolida"], true)) {
        $lente = "rectilinea";
    }
    $estado = (string)($d["estado"] ?? "borrador");
    if (!in_array($estado, ["borrador", "aplicada", "descartada", "revertida", "auto", "error"], true)) {
        $estado = "borrador";
    }
    try {
        return (int)DB::insert(
            "INSERT INTO plano3d_autocalib
                (local_id, camara_id, planta_id, estado, pose, lente, k1, k2,
                 residuo_px, cobertura, ambiguedad, confianza, maqueta_hash,
                 imagenes, pose_anterior, lineas_antes, lineas_despues, mensaje)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                $local_id, $camara_id, (int)($d["planta_id"] ?? 0), $estado,
                $enc($d["pose"] ?? null), $lente,
                is_numeric($d["k1"] ?? null) ? (float)$d["k1"] : 0.0,
                is_numeric($d["k2"] ?? null) ? (float)$d["k2"] : 0.0,
                max(0.0, is_numeric($d["residuo_px"] ?? null) ? (float)$d["residuo_px"] : 0.0),
                max(0.0, min(1.0, is_numeric($d["cobertura"] ?? null) ? (float)$d["cobertura"] : 0.0)),
                max(0.0, min(1.0, is_numeric($d["ambiguedad"] ?? null) ? (float)$d["ambiguedad"] : 0.0)),
                max(0.0, min(1.0, is_numeric($d["confianza"] ?? null) ? (float)$d["confianza"] : 0.0)),
                substr((string)($d["maqueta_hash"] ?? ""), 0, 64),
                $enc($d["imagenes"] ?? null),
                $enc($d["pose_anterior"] ?? null),
                $enc($d["lineas_antes"] ?? null),
                $enc($d["lineas_despues"] ?? null),
                substr((string)($d["mensaje"] ?? ""), 0, 255),
            ]
        );
    } catch (Throwable $e) {
        return false;
    }
}

/** Decodifica los campos JSON de una fila de `plano3d_autocalib`. */
function lineas3d_autocalib_fila(array $f): array
{
    foreach (["pose", "imagenes", "pose_anterior", "lineas_antes", "lineas_despues"] as $k) {
        if (isset($f[$k]) && is_string($f[$k]) && $f[$k] !== "") {
            $j = json_decode($f[$k], true);
            $f[$k] = is_array($j) ? $j : null;
        } else {
            $f[$k] = null;
        }
    }
    foreach (["k1", "k2", "residuo_px", "cobertura", "ambiguedad", "confianza"] as $k) {
        $f[$k] = (float)($f[$k] ?? 0);
    }
    foreach (["id", "local_id", "camara_id", "planta_id"] as $k) {
        if (isset($f[$k])) {
            $f[$k] = (int)$f[$k];
        }
    }
    return lineas3d_utf8($f);
}

/**
 * Borradores (o cualquier estado) de un local.
 * @param string[] $estados
 */
function lineas3d_autocalib_listar(int $local_id, array $estados = ["borrador"], ?int $camara_id = null): array
{
    $estados = array_values(array_intersect($estados, ["borrador", "aplicada", "descartada", "revertida", "auto", "error"]));
    if ($local_id <= 0 || !$estados || !lineas3d_autocalib_ok()) {
        return [];
    }
    $marcas = implode(",", array_fill(0, count($estados), "?"));
    $sql = "SELECT * FROM plano3d_autocalib WHERE local_id = ? AND estado IN ($marcas)";
    $args = array_merge([$local_id], $estados);
    if ($camara_id !== null && $camara_id > 0) {
        $sql .= " AND camara_id = ?";
        $args[] = $camara_id;
    }
    $sql .= " ORDER BY id DESC LIMIT 200";
    try {
        $filas = DB::select($sql, $args);
    } catch (Throwable $e) {
        return [];
    }
    return array_map("lineas3d_autocalib_fila", $filas);
}

/** Un borrador del local (o null si no existe o es de otro local). */
function lineas3d_autocalib_obtener(int $local_id, int $id): ?array
{
    if ($local_id <= 0 || $id <= 0 || !lineas3d_autocalib_ok()) {
        return null;
    }
    try {
        $fila = DB::selectOne(
            "SELECT * FROM plano3d_autocalib WHERE id = ? AND local_id = ?",
            [$id, $local_id]
        );
    } catch (Throwable $e) {
        return null;
    }
    return $fila ? lineas3d_autocalib_fila($fila) : null;
}

/** Cambia el estado de un borrador (aplicada / descartada / revertida…). */
function lineas3d_autocalib_marcar(int $local_id, int $id, string $estado, string $por = ""): bool
{
    if ($local_id <= 0 || $id <= 0 || !lineas3d_autocalib_ok()) {
        return false;
    }
    if (!in_array($estado, ["borrador", "aplicada", "descartada", "revertida", "auto", "error"], true)) {
        return false;
    }
    try {
        return DB::execute(
            "UPDATE plano3d_autocalib
                SET estado = ?, decidida_en = NOW(), decidida_por = ?
              WHERE id = ? AND local_id = ?",
            [$estado, substr($por, 0, 64), $id, $local_id]
        ) >= 0;
    } catch (Throwable $e) {
        return false;
    }
}

/** Última autoubicación aplicada de una cámara (para revertir). */
function lineas3d_autocalib_ultima(int $local_id, int $camara_id): ?array
{
    if ($local_id <= 0 || $camara_id <= 0 || !lineas3d_autocalib_ok()) {
        return null;
    }
    try {
        $fila = DB::selectOne(
            "SELECT * FROM plano3d_autocalib
              WHERE local_id = ? AND camara_id = ? AND estado IN ('aplicada','auto')
              ORDER BY id DESC LIMIT 1",
            [$local_id, $camara_id]
        );
    } catch (Throwable $e) {
        return null;
    }
    return $fila ? lineas3d_autocalib_fila($fila) : null;
}

/** Copia de las líneas 3D de una cámara (para guardar el «antes/después»). */
function lineas3d_lineas_snapshot(int $local_id, int $camara_id): array
{
    if ($local_id <= 0 || $camara_id <= 0 || !lineas3d_tablas_ok()) {
        return [];
    }
    try {
        $filas = DB::select(
            "SELECT linea_id, planta_id, ax, az, bx, bz, cota, alto, confianza, estado, origen, puntos
               FROM plano3d_lineas WHERE local_id = ? AND camara_id = ? ORDER BY linea_id",
            [$local_id, $camara_id]
        );
    } catch (Throwable $e) {
        return [];
    }
    return array_map(static function ($f) {
        foreach (["ax", "az", "bx", "bz", "cota", "alto", "confianza"] as $k) {
            $f[$k] = round((float)($f[$k] ?? 0), 3);
        }
        return $f;
    }, $filas);
}

/** Restaura las líneas 3D de una cámara desde un snapshot (revertir). */
function lineas3d_lineas_restaurar(int $local_id, int $camara_id, array $snapshot): int
{
    if ($local_id <= 0 || $camara_id <= 0 || !is_array($snapshot)) {
        return 0;
    }
    if (!lineas3d_camara_del_local($local_id, $camara_id)) {
        return 0;
    }
    $n = 0;
    foreach ($snapshot as $fila) {
        if (!is_array($fila) || empty($fila["linea_id"])) {
            continue;
        }
        $r = lineas3d_guardar_linea($local_id, (int)$fila["linea_id"], [
            "ax" => $fila["ax"] ?? 0, "az" => $fila["az"] ?? 0,
            "bx" => $fila["bx"] ?? 0, "bz" => $fila["bz"] ?? 0,
            "planta_id" => $fila["planta_id"] ?? 0,
            "cota" => $fila["cota"] ?? 0,
            "alto" => $fila["alto"] ?? 2.0,
            "puntos" => isset($fila["puntos"]) && is_string($fila["puntos"])
                ? json_decode($fila["puntos"], true) : null,
            "confianza" => $fila["confianza"] ?? 0,
            "estado" => $fila["estado"] ?? "pendiente",
            "origen" => $fila["origen"] ?? "auto",
            "algoritmo_version" => LINEAS3D_ALGORITMO_VERSION,
        ]);
        if (!empty($r["ok"])) {
            $n++;
        }
    }
    return $n;
}

/** Actualiza campos concretos de un borrador (whitelist). */
function lineas3d_autocalib_actualizar(int $local_id, int $id, array $campos): bool
{
    if ($local_id <= 0 || $id <= 0 || !lineas3d_autocalib_ok()) {
        return false;
    }
    $permitidos = ["imagenes", "pose_anterior", "lineas_antes", "lineas_despues",
                   "mensaje", "pose", "lente", "k1", "k2", "residuo_px",
                   "cobertura", "ambiguedad", "confianza", "maqueta_hash", "estado"];
    $sets = [];
    $args = [];
    foreach ($permitidos as $k) {
        if (!array_key_exists($k, $campos)) {
            continue;
        }
        $sets[] = "$k = ?";
        $args[] = $campos[$k];
    }
    if (!$sets) {
        return false;
    }
    $args[] = $id;
    $args[] = $local_id;
    try {
        return DB::execute(
            "UPDATE plano3d_autocalib SET " . implode(", ", $sets)
            . " WHERE id = ? AND local_id = ?",
            $args
        ) >= 0;
    } catch (Throwable $e) {
        return false;
    }
}
