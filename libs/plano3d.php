<?php

/*
 * libs/plano3d.php — Plano 3D del local (Fase 2026-12-07).
 *
 * Un local puede tener, además del plano 2D (imagen subida / croquis dibujado),
 * una MAQUETA 3D descrita en un JSON editable: `plano3d_<local_id>.json` dentro
 * de admin/pages/config/planos/.
 *
 * El JSON es la pieza central del visor (three.js) y del generador automático:
 *   - Se puede generar con el botón «Generar plano 3D» (texto libre + croquis
 *     + snapshots de cámara) o escribirlo/retocarlo a mano.
 *   - Nunca se guarda un JSON que no pase `plano3d_validar()`.
 *   - Antes de sobrescribir se copia el anterior a planos/historial/.
 *
 * Unidades del JSON: metros. Ejes (como en la imagen del croquis):
 *   x -> derecha/en este, z -> abajo/sur. La altura es y.
 * `rumbo` de una cámara: grados en sentido horario visto desde arriba,
 *   0 = +x (este), 90 = +z (sur), 180 = -x, 270 = -z.
 *
 * Estados del trabajo de generación (`plano3d_<local>.estado.json`):
 *   { estado: 'nada'|'generando'|'listo'|'error', paso, progreso, mensaje,
 *     pid, inicio, fin }
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/planos.php";

/** Extensiones admitidas en el navegador para el plano 3D. */
function plano3d_version(): int
{
    return 1;
}

/** Ruta absoluta del JSON de la maqueta del local. */
function plano3d_path(int $local_id): string
{
    return plano_dir() . "plano3d_" . (int)$local_id . ".json";
}

/** Ruta absoluta del JSON de estado del generador. */
function plano3d_estado_path(int $local_id): string
{
    return plano_dir() . "plano3d_" . (int)$local_id . ".estado.json";
}

/** Ruta absoluta del texto libre guardado (última descripción). */
function plano3d_texto_path(int $local_id): string
{
    return plano_dir() . "plano3d_" . (int)$local_id . ".texto.txt";
}

/** URL relativa (desde /admin) del JSON de la maqueta. */
function plano3d_url(int $local_id): string
{
    $file = "plano3d_" . (int)$local_id . ".json";
    return is_file(plano_dir() . $file) ? "pages/config/planos/" . $file : "";
}

/** ¿Existe maqueta 3D para el local? */
function plano3d_existe(int $local_id): bool
{
    return is_file(plano3d_path($local_id));
}

/* =========================================================================
 * Lectura / escritura
 * ========================================================================= */

/**
 * Carga la maqueta del local (o null si no existe / no es válida).
 * El segundo parámetro devuelve los errores de validación si los hubiera.
 */
function plano3d_cargar(int $local_id, ?array &$errores = null): ?array
{
    $errores = [];
    $path = plano3d_path($local_id);
    if (!is_file($path)) {
        $errores[] = "No existe la maqueta 3D del local.";
        return null;
    }
    $raw = @file_get_contents($path);
    $data = json_decode((string)$raw, true);
    if (!is_array($data)) {
        $errores[] = "El JSON de la maqueta no es válido.";
        return null;
    }
    $errs = plano3d_validar($data);
    if ($errs) {
        $errores = $errs;
        return null;
    }
    return $data;
}

/**
 * Guarda la maqueta de forma atómica, conservando la anterior en historial/.
 * Devuelve [ok, errores].
 */
function plano3d_guardar(int $local_id, array $data): array
{
    $errs = plano3d_validar($data);
    if ($errs) {
        return [false, $errs];
    }

    $data["local_id"] = (int)$local_id;
    $data["version"] = plano3d_version();
    $data["actualizado"] = date("c");

    $dir = plano_dir();
    if (!is_dir($dir)) {
        @mkdir($dir, 0777, true);
    }
    $path = plano3d_path($local_id);

    if (is_file($path)) {
        $hist = $dir . "historial/";
        if (!is_dir($hist)) {
            @mkdir($hist, 0777, true);
        }
        @copy($path, $hist . "plano3d_" . (int)$local_id . "_" . date("Ymd_His") . ".json");
    }

    $json = json_encode($data, JSON_PRETTY_PRINT | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    if ($json === false) {
        return [false, ["No se pudo serializar la maqueta."]];
    }
    $tmp = $path . ".tmp";
    if (@file_put_contents($tmp, $json) === false || !@rename($tmp, $path)) {
        @unlink($tmp);
        return [false, ["No se pudo escribir la maqueta en disco."]];
    }
    @chmod($path, 0664);
    return [true, []];
}

/* =========================================================================
 * Validación y normalización
 * ========================================================================= */

/** Coacciona a número (float) con valor por defecto. */
function plano3d_num($v, float $def = 0.0): float
{
    return is_numeric($v) ? (float)$v : $def;
}

/** Normaliza un punto [x, z]. */
function plano3d_punto($p): ?array
{
    if (!is_array($p) || count($p) < 2) {
        return null;
    }
    $x = array_values($p);
    return [round(plano3d_num($x[0]), 3), round(plano3d_num($x[1]), 3)];
}

/**
 * Valida y normaliza una maqueta. Devuelve [] si es correcta.
 * Rellena valores por defecto razonables (no falla por campos opcionales).
 */
function plano3d_validar(array &$data): array
{
    $errores = [];

    if (!isset($data["plantas"]) || !is_array($data["plantas"]) || !count($data["plantas"])) {
        return ["La maqueta necesita al menos una planta."];
    }
    if (count($data["plantas"]) > 8) {
        return ["Demasiadas plantas en la maqueta (máximo 8)."];
    }

    $data["unidades"] = "m";
    $data["nombre"] = isset($data["nombre"]) ? (string)$data["nombre"] : "Local " . (int)($data["local_id"] ?? 0);
    $data["escala_px_m"] = plano3d_num($data["escala_px_m"] ?? 0.0125, 0.0125);

    $plantas_out = [];
    $ids_vistos = [];
    $cams_vistas = [];

    foreach ($data["plantas"] as $i => $pl) {
        if (!is_array($pl)) {
            $errores[] = "Planta " . ($i + 1) . ": formato incorrecto.";
            continue;
        }
        $id = isset($pl["id"]) ? (int)$pl["id"] : $i;
        if (isset($ids_vistos[$id])) {
            $errores[] = "Planta repetida: id " . $id . ".";
            continue;
        }
        $ids_vistos[$id] = true;

        $planta = [
            "id"     => $id,
            "nombre" => isset($pl["nombre"]) ? (string)$pl["nombre"] : "Planta " . $id,
            "cota"   => round(plano3d_num($pl["cota"] ?? 0), 3),
            "alto"   => round(max(1.8, min(12.0, plano3d_num($pl["alto"] ?? 2.7, 2.7))), 3),
            "contorno" => [],
            "huecos"     => [],
            "salas"      => [],
            "muros"      => [],
            "puertas"    => [],
            "escaleras"  => [],
            "mobiliario" => [],
            "camaras"    => [],
        ];

        // Contorno del forjado.
        if (isset($pl["contorno"]) && is_array($pl["contorno"])) {
            foreach ($pl["contorno"] as $p) {
                $pt = plano3d_punto($p);
                if ($pt) {
                    $planta["contorno"][] = $pt;
                }
            }
        }
        if (count($planta["contorno"]) < 3) {
            $errores[] = "Planta " . $id . ": el contorno necesita al menos 3 puntos.";
            continue;
        }

        // Huecos sin forjado (hueco de escalera, patio): polígonos en metros.
        foreach ((array)($pl["huecos"] ?? []) as $h) {
            if (!is_array($h)) {
                continue;
            }
            $poly = [];
            foreach ($h as $p) {
                $pt = plano3d_punto($p);
                if ($pt) {
                    $poly[] = $pt;
                }
            }
            if (count($poly) >= 3) {
                $planta["huecos"][] = $poly;
            }
        }

        // Salas: código, nombre y contorno (polígono en metros).
        foreach ((array)($pl["salas"] ?? []) as $s) {
            if (!is_array($s)) {
                continue;
            }
            $poly = [];
            foreach ((array)($s["contorno"] ?? []) as $p) {
                $pt = plano3d_punto($p);
                if ($pt) {
                    $poly[] = $pt;
                }
            }
            if (count($poly) < 3) {
                continue;
            }
            $planta["salas"][] = [
                "codigo"   => (string)($s["codigo"] ?? ""),
                "nombre"   => (string)($s["nombre"] ?? ""),
                "color"    => preg_match('/^#[0-9a-fA-F]{6}$/', (string)($s["color"] ?? "")) ? $s["color"] : "",
                "contorno" => $poly,
            ];
        }

        // Muros: segmentos con grosor y alto.
        foreach ((array)($pl["muros"] ?? []) as $m) {
            if (!is_array($m)) {
                continue;
            }
            $x1 = round(plano3d_num($m["x1"] ?? null), 3);
            $z1 = round(plano3d_num($m["z1"] ?? null), 3);
            $x2 = round(plano3d_num($m["x2"] ?? null), 3);
            $z2 = round(plano3d_num($m["z2"] ?? null), 3);
            if (abs($x2 - $x1) < 0.01 && abs($z2 - $z1) < 0.01) {
                continue;
            }
            $planta["muros"][] = [
                "x1" => $x1, "z1" => $z1, "x2" => $x2, "z2" => $z2,
                "alto"    => round(max(0.3, min(12.0, plano3d_num($m["alto"] ?? $planta["alto"], $planta["alto"]))), 3),
                "grosor"  => round(max(0.04, min(1.0, plano3d_num($m["grosor"] ?? 0.12, 0.12))), 3),
            ];
        }

        // Puertas: huecos marcados sobre un muro.
        foreach ((array)($pl["puertas"] ?? []) as $p) {
            if (!is_array($p)) {
                continue;
            }
            $planta["puertas"][] = [
                "x"     => round(plano3d_num($p["x"] ?? null), 3),
                "z"     => round(plano3d_num($p["z"] ?? null), 3),
                "ancho" => round(max(0.5, min(3.0, plano3d_num($p["ancho"] ?? 0.9, 0.9))), 3),
                "eje"   => (($p["eje"] ?? "x") === "z") ? "z" : "x",
            ];
        }

        // Escaleras: huella (rectángulo) y recorrido entre cotas.
        foreach ((array)($pl["escaleras"] ?? []) as $e) {
            if (!is_array($e)) {
                continue;
            }
            $planta["escaleras"][] = [
                "x0"      => round(plano3d_num($e["x0"] ?? null), 3),
                "z0"      => round(plano3d_num($e["z0"] ?? null), 3),
                "x1"      => round(plano3d_num($e["x1"] ?? null), 3),
                "z1"      => round(plano3d_num($e["z1"] ?? null), 3),
                "cota_ini"=> round(plano3d_num($e["cota_ini"] ?? 0), 3),
                "cota_fin"=> round(plano3d_num($e["cota_fin"] ?? $planta["cota"], $planta["cota"]), 3),
                "peldaños"=> (int)max(3, min(40, plano3d_num($e["peldaños"] ?? 14, 14))),
                "sube"    => in_array(($e["sube"] ?? ""), ["n", "s", "e", "o"], true) ? $e["sube"] : "n",
            ];
        }

        // Mobiliario: mesas (con sillas), armarios, fotocopiadora, mostrador, cafetera.
        foreach ((array)($pl["mobiliario"] ?? []) as $m) {
            if (!is_array($m)) {
                continue;
            }
            $tipo = (string)($m["tipo"] ?? "mesa");
            if (!in_array($tipo, ["mesa", "armario", "fotocopiadora", "mostrador", "cafetera", "estanteria", "planta", "nevera"], true)) {
                $tipo = "mesa";
            }
            $item = [
                "tipo" => $tipo,
                "x"    => round(plano3d_num($m["x"] ?? null), 3),
                "z"    => round(plano3d_num($m["z"] ?? null), 3),
                "w"    => round(max(0.2, min(20.0, plano3d_num($m["w"] ?? 1.6, 1.6))), 3),
                "d"    => round(max(0.2, min(20.0, plano3d_num($m["d"] ?? 0.8, 0.8))), 3),
                "alto" => round(max(0.1, min(4.0, plano3d_num($m["alto"] ?? 0.74, 0.74))), 3),
                "giro" => (int)round(plano3d_num($m["giro"] ?? 0)) % 360,
                "sillas" => [],
            ];
            foreach ((array)($m["sillas"] ?? []) as $si) {
                if (!is_array($si)) {
                    continue;
                }
                $item["sillas"][] = [
                    "x"    => round(plano3d_num($si["x"] ?? null), 3),
                    "z"    => round(plano3d_num($si["z"] ?? null), 3),
                    "giro" => (int)round(plano3d_num($si["giro"] ?? 0)) % 360,
                ];
            }
            $planta["mobiliario"][] = $item;
        }

        // Cámaras: id real de BD + posición en el mundo + rumbo + FOV.
        foreach ((array)($pl["camaras"] ?? []) as $c) {
            if (!is_array($c)) {
                continue;
            }
            $cid = (int)($c["id"] ?? 0);
            if ($cid <= 0) {
                $errores[] = "Planta " . $id . ": cámara sin id de BD.";
                continue;
            }
            if (isset($cams_vistas[$cid])) {
                $errores[] = "Cámara " . $cid . " repetida en la maqueta.";
                continue;
            }
            $cams_vistas[$cid] = true;
            $cam = [
                "id"     => $cid,
                "num"    => (int)($c["num"] ?? 0),
                "nombre" => (string)($c["nombre"] ?? ""),
                "x"      => round(plano3d_num($c["x"] ?? null), 3),
                "z"      => round(plano3d_num($c["z"] ?? null), 3),
                "alto"   => round(max(0.5, min(6.0, plano3d_num($c["alto"] ?? 2.4, 2.4))), 3),
                "rumbo"  => ((int)round(plano3d_num($c["rumbo"] ?? 0)) % 360 + 360) % 360,
                "fov"    => (int)max(20, min(150, plano3d_num($c["fov"] ?? 68, 68))),
                "alcance"=> round(max(1.0, min(60.0, plano3d_num($c["alcance"] ?? 8.0, 8.0))), 3),
                "plano_px" => null,
                "vista"  => isset($c["vista"]) ? mb_substr((string)$c["vista"], 0, 600) : "",
            ];
            $px = $c["plano_px"] ?? null;
            if (is_array($px) && count($px) >= 2) {
                $cam["plano_px"] = [(int)round(plano3d_num($px[0])), (int)round(plano3d_num($px[1]))];
            }
            $planta["camaras"][] = $cam;
        }

        $plantas_out[] = $planta;
    }

    if ($errores) {
        return $errores;
    }
    if (!$plantas_out) {
        return ["La maqueta no tiene plantas válidas."];
    }
    usort($plantas_out, function ($a, $b) {
        return $a["cota"] <=> $b["cota"];
    });
    $data["plantas"] = $plantas_out;
    return [];
}

/* =========================================================================
 * Estado del generador (trabajo en segundo plano)
 * ========================================================================= */

function plano3d_estado_leer(int $local_id): array
{
    $base = [
        "estado" => "nada",
        "paso" => "",
        "progreso" => 0,
        "mensaje" => "",
        "pid" => 0,
        "inicio" => 0,
        "fin" => 0,
    ];
    $path = plano3d_estado_path($local_id);
    if (!is_file($path)) {
        return $base;
    }
    $data = json_decode((string)@file_get_contents($path), true);
    if (!is_array($data)) {
        return $base;
    }
    $st = array_merge($base, $data);

    // Un trabajo marcado como "generando" cuyo proceso ya no existe se da por muerto.
    if ($st["estado"] === "generando") {
        $pid = (int)$st["pid"];
        if ($pid > 0 && !is_dir("/proc/" . $pid)) {
            $st["estado"] = "error";
            $st["mensaje"] = "El proceso de generación terminó sin avisar. Revisa el log.";
        }
    }
    return $st;
}

function plano3d_estado_escribir(int $local_id, array $st): void
{
    $path = plano3d_estado_path($local_id);
    $dir = dirname($path);
    if (!is_dir($dir)) {
        @mkdir($dir, 0777, true);
    }
    $tmp = $path . ".tmp";
    @file_put_contents($tmp, json_encode($st, JSON_UNESCAPED_UNICODE));
    @rename($tmp, $path);
}

/** Texto libre guardado para este local ("" si no hay). */
function plano3d_texto_leer(int $local_id): string
{
    $path = plano3d_texto_path($local_id);
    return is_file($path) ? (string)@file_get_contents($path) : "";
}

function plano3d_texto_guardar(int $local_id, string $texto): bool
{
    $path = plano3d_texto_path($local_id);
    return (bool)@file_put_contents($path, $texto);
}

/* =========================================================================
 * Inventario de cámaras para el generador
 * ========================================================================= */

/**
 * Número de croquis (el que se escribe dentro del triángulo rosa) por nombre
 * de cámara. Es una convención de panel: si un local usa otros nombres, el
 * número se puede corregir luego en el JSON.
 */
function plano3d_nums_por_nombre(): array
{
    return [
        "archivo"   => 1,
        "escaleras" => 2,
        "fichar"    => 3,
        "fran2"     => 4,
        "juntas"    => 5,
        "laura"     => 6,
        "lorenzo"   => 7,
        "oscar"     => 8,
        "paco"      => 9,
        "pepe"      => 10,
        "puerta"    => 11,
        "fran"      => 12,
    ];
}

/** Número de croquis de una cámara por su descripción (0 si no se conoce). */
function plano3d_num_camara(string $nombre): int
{
    $norm = strtolower(trim($nombre));
    $mapa = plano3d_nums_por_nombre();
    if (isset($mapa[$norm])) {
        return (int)$mapa[$norm];
    }
    // Coincidencia parcial ("Fran 2", "Baño"…): primer nombre contenido.
    foreach ($mapa as $clave => $num) {
        if ($clave !== "" && strpos($norm, $clave) !== false) {
            return (int)$num;
        }
    }
    return 0;
}

/**
 * Inventario de cámaras del local en el formato que consume el generador:
 * [{id, num, nombre, x_px, y_px}]. Las coordenadas son px del lienzo 2D.
 */
function plano3d_inventario_camaras(int $local_id): array
{
    $out = [];
    $rows = DB::select(
        "SELECT id, descripcion, x, y, colocada FROM camaras WHERE local_id = ? ORDER BY id ASC",
        [$local_id]
    );
    foreach ($rows as $c) {
        $nombre = trim((string)$c["descripcion"]);
        $out[] = [
            "id"     => (int)$c["id"],
            "num"    => plano3d_num_camara($nombre),
            "nombre" => $nombre,
            "x_px"   => (int)$c["x"],
            "y_px"   => (int)$c["y"],
            "colocada" => (int)($c["colocada"] ?? 0),
        ];
    }
    return $out;
}

/** Ruta absoluta del JSON de inventario de cámaras del generador. */
function plano3d_camaras_path(int $local_id): string
{
    return plano_dir() . "plano3d_" . (int)$local_id . ".camaras.json";
}

/* =========================================================================
 * Lanzador del trabajo en segundo plano
 * ========================================================================= */

/**
 * Lanza la generación de la maqueta 3D en segundo plano.
 * Devuelve ["ok" => bool, "pid" => int, "estado" => array, "error" => string].
 */
function plano3d_lanzar(int $local_id, string $texto, bool $sin_snapshots = false): array
{
    $local_id = (int)$local_id;
    $texto = trim($texto);
    if ($texto === "") {
        return ["ok" => false, "pid" => 0, "error" => "Escribe una descripción del plano antes de generar."];
    }
    if (!plano_url($local_id)) {
        return ["ok" => false, "pid" => 0, "error" => "El local no tiene plano ni croquis cargado."];
    }
    $st = plano3d_estado_leer($local_id);
    if ($st["estado"] === "generando" && (int)$st["pid"] > 0 && is_dir("/proc/" . (int)$st["pid"])) {
        return ["ok" => true, "pid" => (int)$st["pid"], "estado" => $st, "error" => ""];
    }

    plano3d_texto_guardar($local_id, $texto);

    // Inventario de cámaras (con su posición en el plano 2D).
    $cams = plano3d_inventario_camaras($local_id);
    $cam_path = plano3d_camaras_path($local_id);
    @file_put_contents($cam_path, json_encode($cams, JSON_UNESCAPED_UNICODE));

    // Snapshot fresco de cada cámara (asíncrono: dofoto.py deja el JPEG).
    if (!$sin_snapshots) {
        $hay_snap = function_exists("snapshot_refrescar");
        if (!$hay_snap) {
            $snap_lib = __DIR__ . "/snapshots.php";
            if (is_file($snap_lib)) {
                require_once $snap_lib;
                $hay_snap = function_exists("snapshot_refrescar");
            }
        }
        if ($hay_snap) {
            foreach (DB::select("SELECT id, url_conexion FROM camaras WHERE local_id = ?", [$local_id]) as $c) {
                snapshot_refrescar((int)$c["id"], (string)$c["url_conexion"]);
            }
        }
    }

    $dir = plano_dir();
    $plano_file = $dir . basename(plano_url($local_id));
    $out = plano3d_path($local_id);
    $log = $dir . "plano3d_" . $local_id . ".log";
    $script = rtrim(RUTA_PROYECTO, "/") . "/tools/plano3d/generar.py";
    $python = defined("RUTA_PYTHON") ? RUTA_PYTHON : "python3";
    $snap_dir = defined("RUTA_PROYECTO") ? rtrim(RUTA_PROYECTO, "/") . "/admin/fotos_camara" : "";

    // Estado inicial visible en el panel mientras arranca el proceso.
    plano3d_estado_escribir($local_id, [
        "estado" => "generando",
        "paso" => "inicio",
        "progreso" => 2,
        "mensaje" => "Arrancando el generador…",
        "pid" => 0,
        "inicio" => time(),
        "fin" => 0,
    ]);

    $cmd = escapeshellarg($python) . " " . escapeshellarg($script)
        . " --local " . $local_id
        . " --texto-file " . escapeshellarg(plano3d_texto_path($local_id))
        . " --plano-file " . escapeshellarg($plano_file)
        . " --camaras-json " . escapeshellarg($cam_path)
        . " --out " . escapeshellarg($out)
        . " --estado-file " . escapeshellarg(plano3d_estado_path($local_id));
    if ($snap_dir !== "" && is_dir($snap_dir)) {
        $cmd .= " --snapshots-dir " . escapeshellarg($snap_dir);
    }
    if ($sin_snapshots) {
        $cmd .= " --sin-snapshots";
    }
    // setsid + nohup: el proceso sobrevive al cierre de la petición web
    // (el pipeline puede tardar muchos minutos en un servidor cargado).
    $cmd = "setsid nohup " . $cmd . " >> " . escapeshellarg($log)
         . " 2>&1 < /dev/null & echo $!";

    $pid = (int)shell_exec($cmd);
    $st = plano3d_estado_leer($local_id);
    $st["pid"] = $pid;
    $st["estado"] = $pid > 0 ? "generando" : "error";
    if ($pid <= 0) {
        $st["mensaje"] = "No se pudo lanzar el proceso de generación.";
    }
    plano3d_estado_escribir($local_id, $st);

    return [
        "ok" => $pid > 0,
        "pid" => $pid,
        "estado" => $st,
        "error" => $pid > 0 ? "" : "No se pudo lanzar el proceso de generación.",
    ];
}

/* =========================================================================
 * Plantilla / ejemplo de maqueta
 * ========================================================================= */

/**
 * Esqueleto de maqueta vacía con el contorno de una planta cuadrada.
 * Se usa como punto de partida del editor manual.
 */
function plano3d_plantilla(int $local_id, float $ancho = 20.0, float $fondo = 14.0): array
{
    return [
        "version"     => plano3d_version(),
        "local_id"    => (int)$local_id,
        "nombre"      => "Local " . (int)$local_id,
        "unidades"    => "m",
        "escala_px_m" => 0.0125,
        "plano2d"     => [
            "archivo" => basename(plano_url($local_id)),
            "ancho"   => 0,
            "alto"    => 0,
        ],
        "fuente"      => ["tipo" => "plantilla", "texto" => "", "descripcion" => "", "modelo" => ""],
        "plantas"     => [[
            "id"     => 0,
            "nombre" => "Planta única",
            "cota"   => 0,
            "alto"   => 2.7,
            "contorno" => [[0, 0], [$ancho, 0], [$ancho, $fondo], [0, $fondo]],
            "salas"      => [],
            "muros"      => [],
            "puertas"    => [],
            "escaleras"  => [],
            "mobiliario" => [],
            "camaras"    => [],
        ]],
    ];
}
