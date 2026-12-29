<?php

/*
 * libs/trayectos.php — Trayectos sobre la maqueta 3D (metros) + migración 2D.
 *
 * Une el grafo de senderos (libs/plano_estado.php, en px del lienzo 2D) con la
 * maqueta 3D (metros). Expone:
 *   - conversión de nodos y senderos a metros (afinidad croquis->mundo),
 *   - un grafo métrico reutilizable por el mismo Dijkstra del 2D,
 *   - migración con vista previa / aplicar / borrar (no destructiva: borrar
 *     solo limpia las columnas métricas, no elimina el sendero 2D original).
 *
 * Funciones puras y acceso a datos PDO (DB). Ver tests/trayectos_*.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/plano3d.php";
require_once __DIR__ . "/plano_estado.php";
require_once __DIR__ . "/senderos_rutas.php";
require_once __DIR__ . "/trayectos_geo.php";

/** Clave canónica de un nodo-cámara. */
function trayectos_key_camara(int $cam_id): string
{
    return "camara:" . (int)$cam_id;
}

/** Clave canónica de un nodo-línea. */
function trayectos_key_linea(int $lp_id): string
{
    return "linea_plano:" . (int)$lp_id;
}

/** Carga la maqueta del local (o null si no existe / no es válida). */
function trayectos_maqueta(int $local_id): ?array
{
    return plano3d_cargar($local_id);
}

/** plano2d normalizado de la maqueta (ancho/alto del croquis real). */
function trayectos_plano2d(array $maqueta): array
{
    $p2 = $maqueta["plano2d"] ?? [];
    return ["ancho" => (float)($p2["ancho"] ?? 0), "alto" => (float)($p2["alto"] ?? 0)];
}

/** Pares de ajuste (plano_px ↔ mundo) a partir de las cámaras de la maqueta. */
function trayectos_pares_afinidad(array $maqueta): array
{
    $pairs = [];
    foreach (($maqueta["plantas"] ?? []) as $pl) {
        foreach (($pl["camaras"] ?? []) as $c) {
            $px = $c["plano_px"] ?? null;
            if (is_array($px) && count($px) >= 2) {
                $pairs[] = [
                    "px"    => [(float)$px[0], (float)$px[1]],
                    "world" => [(float)$c["x"], (float)$c["z"]],
                ];
            }
        }
    }
    return $pairs;
}

/**
 * Afinidad croquis->mundo del local, o null si no hay maqueta/con pares.
 * @return array|null {a,b,c,d,e,f}
 */
function trayectos_afinidad_local(int $local_id): ?array
{
    $maqueta = trayectos_maqueta($local_id);
    if (!$maqueta) {
        return null;
    }
    $pairs = trayectos_pares_afinidad($maqueta);
    if (!$pairs) {
        return null;
    }
    return trayectos_afinidad_fit($pairs);
}

/**
 * Cámaras de la maqueta indexadas por id de BD (posición real, en metros).
 * La cota es la de su planta (el suelo de esa planta).
 *
 * @return array<int,array{x:float,z:float,planta_id:?int,cota:float,nombre:string}>
 */
function trayectos_camaras_maqueta(array $maqueta): array
{
    $out = [];
    foreach (($maqueta["plantas"] ?? []) as $pl) {
        if (!is_array($pl)) {
            continue;
        }
        $cota = (float)($pl["cota"] ?? 0.0);
        $pid = isset($pl["id"]) ? (int)$pl["id"] : null;
        foreach (($pl["camaras"] ?? []) as $c) {
            if (!is_array($c)) {
                continue;
            }
            $id = (int)($c["id"] ?? 0);
            if ($id <= 0 || !isset($c["x"], $c["z"]) || !is_numeric($c["x"]) || !is_numeric($c["z"])) {
                continue;
            }
            $out[$id] = [
                "x" => (float)$c["x"],
                "z" => (float)$c["z"],
                "planta_id" => $pid,
                "cota" => $cota,
                "nombre" => (string)($c["nombre"] ?? ""),
            ];
        }
    }
    return $out;
}

/**
 * Afinidad que lleva el marco «mundo» del grafo de trayectos (lienzo 2D de la
 * BD -> mundo por afinidad) al marco real de la maqueta, usando las cámaras
 * presentes en ambos. Es la corrección que alinea senderos y nodos con las
 * posiciones de las cámaras dibujadas en la maqueta.
 *
 * Devuelve null si hay menos de 3 pares válidos (no se puede ajustar de forma
 * fiable una afinidad) o si sale degenerada.
 *
 * @param array $camarasDb [camId => ['x'=>float,'y'=>float]] lienzo 2D
 * @return array|null {a,b,c,d,e,f} del marco viejo (mundo) al de la maqueta
 */
function trayectos_correccion_por_camaras(array $maqueta, array $af, array $plano2d, array $camarasDb): ?array
{
    $camMaq = trayectos_camaras_maqueta($maqueta);
    $pairs = [];
    foreach ($camarasDb as $id => $c) {
        $id = (int)$id;
        if (!isset($camMaq[$id]) || !is_array($c)) {
            continue;
        }
        $px = (float)($c["x"] ?? 0);
        $py = (float)($c["y"] ?? 0);
        if ($px == 0.0 && $py == 0.0) {
            continue; // cámara sin colocar en el lienzo 2D
        }
        [$wx, $wz] = trayectos_canvas_a_mundo($af, $plano2d, $px, $py);
        $pairs[] = [
            "px" => [$wx, $wz],
            "world" => [$camMaq[$id]["x"], $camMaq[$id]["z"]],
        ];
    }
    if (count($pairs) < 3) {
        return null;
    }
    $corr = trayectos_afinidad_fit($pairs);
    $det = ($corr["a"] ?? 0.0) * ($corr["e"] ?? 0.0) - ($corr["b"] ?? 0.0) * ($corr["d"] ?? 0.0);
    if (!is_finite($det) || abs($det) < 1e-9) {
        return null;
    }
    return $corr;
}

/**
 * Planta de la maqueta que contiene el punto (o la más cercana).
 * @return array|null fila de planta (con id, cota, contorno)
 */
function trayectos_planta_de(array $maqueta, float $x, float $z): ?array
{
    $mejor = null;
    $mejorD = INF;
    foreach (($maqueta["plantas"] ?? []) as $pl) {
        $cont = $pl["contorno"] ?? [];
        if (count($cont) < 3) {
            continue;
        }
        if (trayectos_punto_en_poligono($x, $z, $cont)) {
            // Preferir la planta más baja que contenga el punto (suelo).
            if ($mejor === null || (float)$pl["cota"] < (float)$mejor["cota"]) {
                $mejor = $pl;
            }
        }
        $d = trayectos_distancia_poligono($x, $z, $cont);
        if ($d < $mejorD) {
            $mejorD = $d;
        }
    }
    return $mejor;
}

/**
 * Nodos del grafo en metros: clave => {tipo, ref_id, x, z, planta_id, cota, nombre}.
 * Parte de nodos_del_local() (px lienzo) y convierte con la afinidad.
 */
function trayectos_nodos_metros(int $local_id, ?array $maqueta = null, ?array $af = null): array
{
    $maqueta = $maqueta ?? trayectos_maqueta($local_id);
    if (!$maqueta) {
        return [];
    }
    $af = $af ?? trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $plano2d = trayectos_plano2d($maqueta);

    $out = [];
    foreach (nodos_del_local($local_id) as $n) {
        [$mx, $mz] = trayectos_canvas_a_mundo($af, $plano2d, (float)$n["x"], (float)$n["y"]);
        $pl = trayectos_planta_de($maqueta, $mx, $mz);
        $key = $n["tipo"] === "camara"
            ? trayectos_key_camara((int)$n["ref_id"])
            : trayectos_key_linea((int)$n["ref_id"]);
        $out[$key] = [
            "tipo"      => (string)$n["tipo"],
            "ref_id"    => (int)$n["ref_id"],
            "x"         => round($mx, 3),
            "z"         => round($mz, 3),
            "planta_id" => $pl ? (int)$pl["id"] : null,
            "cota"      => $pl ? (float)$pl["cota"] : 0.0,
            "nombre"    => (string)($n["nombre"] ?? ""),
        ];
    }
    return $out;
}

/**
 * Convierte la lista de puntos de un sendero (px lienzo) a metros.
 * @return array [{x,z,planta_id,cota}, ...]
 */
function trayectos_puntos_metros(array $maqueta, array $af, array $puntos_px): array
{
    $plano2d = trayectos_plano2d($maqueta);
    $out = [];
    foreach ($puntos_px as $p) {
        [$mx, $mz] = trayectos_canvas_a_mundo($af, $plano2d, (float)$p[0], (float)$p[1]);
        $pl = trayectos_planta_de($maqueta, $mx, $mz);
        $out[] = [
            "x"         => round($mx, 3),
            "z"         => round($mz, 3),
            "planta_id" => $pl ? (int)$pl["id"] : null,
            "cota"      => $pl ? (float)$pl["cota"] : 0.0,
        ];
    }
    return $out;
}

/**
 * Grafo de senderos en METROS. Misma forma que senderos_grafo() pero con
 * x/z en metros y metadatos de planta/cota; el Dijkstra existente
 * (camino_entre_nodos) funciona sin cambios porque opera sobre x/y.
 */
function trayectos_grafo_metros(int $local_id, ?array $maqueta = null, ?array $af = null): array
{
    $maqueta = $maqueta ?? trayectos_maqueta($local_id);
    if (!$maqueta) {
        return ["nodos" => [], "ady" => []];
    }
    $af = $af ?? trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $nodosM = trayectos_nodos_metros($local_id, $maqueta, $af);

    $grafo = ["nodos" => [], "ady" => []];
    foreach ($nodosM as $k => $n) {
        // Claves x/y para reutilizar camino_entre_nodos/sendero_*.
        $n["y"] = $n["z"];
        $grafo["nodos"][$k] = $n;
        $grafo["ady"][$k] = [];
    }

    foreach (senderos_del_local($local_id) as $s) {
        $ka = $s["origen_tipo"] === "camara"
            ? trayectos_key_camara((int)$s["origen_id"])
            : trayectos_key_linea((int)$s["origen_id"]);
        $kb = $s["destino_tipo"] === "camara"
            ? trayectos_key_camara((int)$s["destino_id"])
            : trayectos_key_linea((int)$s["destino_id"]);
        if (!isset($grafo["ady"][$ka]) || !isset($grafo["ady"][$kb])) {
            continue;
        }
        $puntos = trayectos_puntos_metros($maqueta, $af, $s["puntos"] ?? []);
        $puntosXY = array_map(static fn($p) => [$p["x"], $p["z"]], $puntos);
        $senderoM = $s;
        $senderoM["puntos"] = $puntosXY;
        $senderoM["_puntos_meta"] = $puntos;
        $senderoM["_cotaA"] = $grafo["nodos"][$ka]["cota"];
        $senderoM["_cotaB"] = $grafo["nodos"][$kb]["cota"];
        $grafo["ady"][$ka][] = ["nodo" => $kb, "sendero" => $senderoM];
        $grafo["ady"][$kb][] = ["nodo" => $ka, "sendero" => $senderoM];
    }
    return $grafo;
}

/**
 * Puntos intermedios (metros) del camino entre dos nodos, con cota/planta.
 * @return array [{x,z,cota,planta_id}, ...]; [] si no hay camino.
 */
function trayectos_tramo_metros(array $grafo, string $keyA, string $keyB): array
{
    if (!isset($grafo["ady"][$keyA]) || !isset($grafo["ady"][$keyB])) {
        return [];
    }
    if ($keyA === $keyB) {
        return [];
    }
    $senderos = camino_entre_nodos($grafo, $keyA, $keyB);
    if ($senderos === null || $senderos === []) {
        return [];
    }
    $out = [];
    $prev = null;
    foreach ($senderos as $s) {
        $cA = (float)($s["_cotaA"] ?? 0.0);
        $cB = (float)($s["_cotaB"] ?? 0.0);
        $meta = $s["_puntos_meta"] ?? [];
        $n = count($meta);
        foreach ($meta as $idx => $p) {
            $frac = $n > 0 ? ($idx + 1) / ($n + 1) : 0.5;
            $punto = [
                "x" => $p["x"], "z" => $p["z"],
                "cota" => round($cA + ($cB - $cA) * $frac, 3),
                "planta_id" => $p["planta_id"],
            ];
            if ($prev === null || $prev["x"] !== $punto["x"] || $prev["z"] !== $punto["z"]) {
                $out[] = $punto;
                $prev = $punto;
            }
        }
    }
    return $out;
}

/* =========================================================================
 * Migración 2D -> metros (con vista previa y borrado no destructivo)
 * ========================================================================= */

/**
 * Calcula (sin escribir) cómo quedaría la migración.
 * @return array {ok, lote, total, migrables, avisos: [...], senderos: [...]}
 */
function trayectos_migrar_preview(int $local_id): array
{
    $maqueta = trayectos_maqueta($local_id);
    if (!$maqueta) {
        return ["ok" => false, "error" => "El local no tiene maqueta 3D válida.", "total" => 0,
                "migrables" => 0, "avisos" => [], "senderos" => []];
    }
    $af = trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $senderos = senderos_del_local($local_id);
    $avisos = [];
    $detalle = [];
    $migrables = 0;

    foreach ($senderos as $s) {
        $puntos = trayectos_puntos_metros($maqueta, $af, $s["puntos"] ?? []);
        $fuera = 0;
        foreach ($puntos as $p) {
            if ($p["planta_id"] === null) {
                $fuera++;
            }
        }
        $xy = array_map(static fn($p) => [$p["x"], $p["z"]], $puntos);
        $long = trayectos_longitud($xy);
        if ($fuera > 0) {
            $avisos[] = "Sendero #" . $s["id"] . ": " . $fuera . " punto(s) fuera del contorno de cualquier planta.";
        }
        if ($long > 200) {
            $avisos[] = "Sendero #" . $s["id"] . ": longitud " . round($long, 1) . " m (sospechosa).";
        }
        if ($fuera === 0) {
            $migrables++;
        }
        $detalle[] = [
            "id" => (int)$s["id"], "nombre" => (string)($s["nombre"] ?? ""),
            "longitud_m" => round($long, 3), "puntos" => $puntos, "fuera" => $fuera,
        ];
    }

    return [
        "ok" => true,
        "lote" => "mig-" . date("YmdHis"),
        "total" => count($senderos),
        "migrables" => $migrables,
        "avisos" => $avisos,
        "senderos" => $detalle,
    ];
}

/**
 * Aplica la migración: escribe x_m/z_m/planta_id en senderos_puntos y marca el
 * sendero como migrado_2d. No toca las columnas en píxeles.
 * @return array {ok, lote, senderos, puntos, error?}
 */
function trayectos_migrar_aplicar(int $local_id, ?string $lote = null): array
{
    $maqueta = trayectos_maqueta($local_id);
    if (!$maqueta) {
        return ["ok" => false, "error" => "El local no tiene maqueta 3D válida."];
    }
    $af = trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $lote = $lote ?: ("mig-" . date("YmdHis"));
    $senderos = senderos_del_local($local_id);

    $n_send = 0;
    $n_puntos = 0;
    DB::beginTransaction();
    try {
        foreach ($senderos as $s) {
            $puntos = trayectos_puntos_metros($maqueta, $af, $s["puntos"] ?? []);
            $xy = array_map(static fn($p) => [$p["x"], $p["z"]], $puntos);
            $long = round(trayectos_longitud($xy), 3);
            $plantaIni = $puntos[0]["planta_id"] ?? null;
            $plantaFin = $puntos[count($puntos) - 1]["planta_id"] ?? null;
            DB::execute(
                "UPDATE senderos SET origen = 'migrado_2d', lote_migracion = ?, longitud_m = ?, planta_ini = ?, planta_fin = ? WHERE id = ?",
                [$lote, $long, $plantaIni, $plantaFin, (int)$s["id"]]
            );
            // senderos_puntos: los puntos se guardan en orden; se actualizan por su orden.
            $rows = DB::select(
                "SELECT id FROM senderos_puntos WHERE sendero_id = ? ORDER BY orden ASC, id ASC",
                [(int)$s["id"]]
            );
            foreach ($rows as $idx => $row) {
                $p = $puntos[$idx] ?? null;
                if (!$p) {
                    continue;
                }
                DB::execute(
                    "UPDATE senderos_puntos SET x_m = ?, z_m = ?, planta_id = ? WHERE id = ?",
                    [$p["x"], $p["z"], $p["planta_id"], (int)$row["id"]]
                );
                $n_puntos++;
            }
            $n_send++;
        }
        DB::commit();
    } catch (Throwable $e) {
        DB::rollBack();
        return ["ok" => false, "error" => "Fallo al migrar: " . $e->getMessage()];
    }
    return ["ok" => true, "lote" => $lote, "senderos" => $n_send, "puntos" => $n_puntos];
}

/**
 * Deshace la migración: limpia las columnas métricas de los senderos migrados
 * (o solo del lote indicado). NUNCA borra el sendero ni sus puntos en píxeles.
 * @return array {ok, senderos, puntos}
 */
function trayectos_migrar_borrar(int $local_id, ?string $lote = null): array
{
    $where = "origen = 'migrado_2d'";
    $params = [];
    if ($lote !== null && $lote !== "") {
        $where .= " AND lote_migracion = ?";
        $params[] = $lote;
    }
    $senderos = DB::select("SELECT id FROM senderos WHERE local_id = ? AND " . $where, array_merge([$local_id], $params));
    if (!$senderos) {
        return ["ok" => true, "senderos" => 0, "puntos" => 0];
    }
    $ids = array_map(static fn($r) => (int)$r["id"], $senderos);
    $in = implode(",", array_fill(0, count($ids), "?"));
    $n_puntos = 0;
    DB::beginTransaction();
    try {
        $n_puntos = DB::execute(
            "UPDATE senderos_puntos SET x_m = NULL, z_m = NULL, planta_id = NULL WHERE sendero_id IN ($in)",
            $ids
        );
        DB::execute(
            "UPDATE senderos SET origen = 'manual', lote_migracion = NULL, longitud_m = NULL, planta_ini = NULL, planta_fin = NULL WHERE id IN ($in)",
            $ids
        );
        DB::commit();
    } catch (Throwable $e) {
        DB::rollBack();
        return ["ok" => false, "error" => "Fallo al borrar la migración: " . $e->getMessage()];
    }
    return ["ok" => true, "senderos" => count($ids), "puntos" => $n_puntos];
}
