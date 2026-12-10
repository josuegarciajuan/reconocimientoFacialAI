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
    $args = [
        $local_id, (int)($d["planta_id"] ?? 0),
        max(-89.0, min(89.0, $num($d["pitch"] ?? 0))),
        max(10.0, min(170.0, $num($d["fov_h"] ?? 68, 68))),
        max(10.0, min(170.0, $num($d["fov_v"] ?? 43, 43))),
        max(-45.0, min(45.0, $num($d["roll"] ?? 0))),
        $num($d["cam_x"] ?? 0), $num($d["cam_z"] ?? 0),
        $num($d["cam_alto"] ?? 2.4, 2.4), $num($d["cam_rumbo"] ?? 0),
        substr((string)($d["maqueta_hash"] ?? ""), 0, 64),
        max(0.0, min(1.0, $num($d["confianza"] ?? 0))),
        $homografia,
        (int)($d["algoritmo_version"] ?? LINEAS3D_ALGORITMO_VERSION),
    ];
    try {
        DB::execute(
            "INSERT INTO plano3d_camara_calib
                (camara_id, local_id, planta_id, pitch, fov_h, fov_v, roll,
                 cam_x, cam_z, cam_alto, cam_rumbo, maqueta_hash, confianza,
                 homografia, algoritmo_version)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
             ON DUPLICATE KEY UPDATE
                local_id=VALUES(local_id), planta_id=VALUES(planta_id),
                pitch=VALUES(pitch), fov_h=VALUES(fov_h), fov_v=VALUES(fov_v),
                roll=VALUES(roll), cam_x=VALUES(cam_x), cam_z=VALUES(cam_z),
                cam_alto=VALUES(cam_alto), cam_rumbo=VALUES(cam_rumbo),
                maqueta_hash=VALUES(maqueta_hash), confianza=VALUES(confianza),
                homografia=VALUES(homografia), algoritmo_version=VALUES(algoritmo_version),
                updated=NOW()",
            array_merge([$camara_id], $args)
        );
        return true;
    } catch (Throwable $e) {
        return false;
    }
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
