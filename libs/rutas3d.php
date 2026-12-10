<?php

/*
 * libs/rutas3d.php — Ruta de una persona en la maqueta 3D (metros).
 *
 * Complementa libs/rutas.php (la cadena de estancias, en px del lienzo 2D) SIN
 * sustituirla: parte de la ruta 2D ya calculada y le adjunta un campo `ruta3d`
 * con los eventos en orden cronológico (estancias + cruces de línea, estos
 * últimos como REFINAMIENTO) y una polilínea densa con tiempos, lista para el
 * reproductor 3D.
 *
 * Reglas:
 *   - La base son las estancias (cámaras), en orden de fecha_ini.
 *   - Los cruces de línea se intercalan por capture_ts como eventos extra,
 *     salvo que caigan dentro de una estancia de su misma cámara (se fusionan).
 *   - Solo se aceptan cruces con asociación fiable (identificado_auto/manual).
 *   - Entre dos eventos se sigue el grafo de trayectos en metros; si no hay
 *     camino se traza una recta marcada como `sin_trazar`.
 *
 * Funciones con acceso a datos (DB) + lógica pura reutilizable.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/rutas.php";
require_once __DIR__ . "/trayectos.php";
require_once __DIR__ . "/senderos_rutas.php";

/** Estructura vacía de ruta3d. */
function rutas3d_vacia(): array
{
    return ["unidades" => "m", "eventos" => [], "camino" => [], "sin_trazar" => 0];
}

/**
 * Añade el campo `ruta3d` a una ruta 2D (obtener_ruta). No modifica los campos
 * existentes; si no hay maqueta, deja ruta3d = null.
 */
function rutas3d_adjuntar(int $local_id, ?array $ruta): ?array
{
    if (!$ruta) {
        return $ruta;
    }
    $ruta["ruta3d"] = rutas3d_construir($local_id, $ruta);
    return $ruta;
}

/** Construye la ruta3d a partir de la ruta 2D. @return array|null */
function rutas3d_construir(int $local_id, array $ruta): ?array
{
    $maqueta = trayectos_maqueta($local_id);
    if (!$maqueta) {
        return null;
    }
    $af = trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $plano2d = trayectos_plano2d($maqueta);
    $nodosM = trayectos_nodos_metros($local_id, $maqueta, $af);
    $grafo = trayectos_grafo_metros($local_id, $maqueta, $af);

    $persona_id = (int)$ruta["persona_id"];
    $pts2d = $ruta["puntos"] ?? [];
    if (!$pts2d) {
        return rutas3d_vacia();
    }
    $t0 = (int)$pts2d[0]["t"];
    $tN = (int)$pts2d[count($pts2d) - 1]["t"];

    // --- Eventos base: estancias (una por cámara del recorrido 2D) ---
    $eventos = [];
    foreach ($pts2d as $p) {
        $cam = (int)$p["camara_id"];
        $rep = nodo_representante_camara($cam);
        $key = null;
        if ($rep) {
            $key = $rep["tipo"] === "camara"
                ? trayectos_key_camara((int)$rep["ref_id"])
                : trayectos_key_linea((int)$rep["ref_id"]);
        }
        $pos = ($key && isset($nodosM[$key]))
            ? $nodosM[$key]
            : (function () use ($af, $plano2d, $maqueta, $p) {
                [$mx, $mz] = trayectos_canvas_a_mundo($af, $plano2d, (float)$p["x"], (float)$p["y"]);
                $pl = trayectos_planta_de($maqueta, $mx, $mz);
                return [
                    "x" => round($mx, 3), "z" => round($mz, 3),
                    "planta_id" => $pl ? (int)$pl["id"] : null,
                    "cota" => $pl ? (float)$pl["cota"] : 0.0,
                ];
            })();
        $eventos[] = [
            "t" => (int)$p["t"],
            "tipo" => "estancia",
            "key" => $key,
            "camara_id" => $cam,
            "linea_id" => null,
            "x" => $pos["x"], "z" => $pos["z"],
            "planta_id" => $pos["planta_id"], "cota" => $pos["cota"],
            "desc" => (string)($p["desc"] ?? ""),
            "video_id" => (int)($p["video_id"] ?? 0),
        ];
    }

    // --- Cruces de línea fiables (complemento) ---
    $cruces = DB::select(
        "SELECT cl.linea_id, cl.capture_ts, lp.id AS lp_id, lp.camara_id
         FROM cruces_lineas cl
         JOIN lineas_plano lp ON lp.linea_id = cl.linea_id AND lp.eliminada = 0
         WHERE cl.persona_id = ?
           AND cl.capture_ts >= ? AND cl.capture_ts <= ?
           AND cl.estado_asociacion IN ('identificado_auto','identificado_manual')
         ORDER BY cl.capture_ts ASC",
        [$persona_id, date("Y-m-d H:i:s", $t0), date("Y-m-d H:i:s", $tN)]
    );
    foreach ($cruces as $cr) {
        $t = (int)strtotime((string)$cr["capture_ts"]);
        if ($t <= 0) {
            continue;
        }
        // ¿Cae dentro de una estancia de la misma cámara? -> se fusiona.
        $fusiona = false;
        foreach ($eventos as $ev) {
            if ($ev["tipo"] === "estancia" && (int)$ev["camara_id"] === (int)$cr["camara_id"]
                && abs($ev["t"] - $t) <= 30) {
                $fusiona = true;
                break;
            }
        }
        if ($fusiona) {
            continue;
        }
        $key = trayectos_key_linea((int)$cr["lp_id"]);
        if (!isset($nodosM[$key])) {
            continue;
        }
        $pos = $nodosM[$key];
        $eventos[] = [
            "t" => $t,
            "tipo" => "cruce",
            "key" => $key,
            "camara_id" => (int)$cr["camara_id"],
            "linea_id" => (int)$cr["linea_id"],
            "x" => $pos["x"], "z" => $pos["z"],
            "planta_id" => $pos["planta_id"], "cota" => $pos["cota"],
            "desc" => "Cruce de línea",
            "video_id" => 0,
        ];
    }

    // Orden cronológico estricto (estable).
    usort($eventos, static function ($a, $b) {
        return $a["t"] <=> $b["t"];
    });

    $denso = rutas3d_densificar($eventos, $grafo);
    return [
        "unidades" => "m",
        "eventos" => $eventos,
        "camino" => $denso["camino"],
        "sin_trazar" => $denso["sin_trazar"],
    ];
}

/**
 * Densifica una lista de eventos (con key de nodo y posición x/z/cota) en una
 * polilínea con tiempos por distancia acumulada, siguiendo el grafo métrico.
 * Función pura: no toca BD (el grafo ya viene resuelto). Testeable.
 * @return array {camino:[{x,z,cota,planta_id,t}], sin_trazar:int}
 */
function rutas3d_densificar(array $eventos, array $grafo): array
{
    $camino = [];
    $sinTrazar = 0;
    $addPunto = static function (array &$c, float $x, float $z, float $cota, int $planta, int $t): void {
        $last = $c ? $c[count($c) - 1] : null;
        if ($last && $last["x"] === $x && $last["z"] === $z && $last["t"] === $t) {
            return;
        }
        $c[] = ["x" => $x, "z" => $z, "cota" => $cota, "planta_id" => $planta, "t" => $t];
    };
    $n = count($eventos);
    for ($i = 0; $i < $n; $i++) {
        $ev = $eventos[$i];
        $addPunto($camino, (float)$ev["x"], (float)$ev["z"], (float)$ev["cota"], (int)($ev["planta_id"] ?? 0), (int)$ev["t"]);
        if ($i >= $n - 1) {
            continue;
        }
        $sig = $eventos[$i + 1];
        $tA = (int)$ev["t"];
        $tB = (int)$sig["t"];
        if ($tB < $tA) {
            $tB = $tA;
        }
        $segmento = [];
        if ($ev["key"] && $sig["key"]
            && isset($grafo["ady"][$ev["key"]]) && isset($grafo["ady"][$sig["key"]])
            && $ev["key"] !== $sig["key"]) {
            $segmento = trayectos_tramo_metros($grafo, $ev["key"], $sig["key"]);
        }
        if (!$segmento) {
            $sinTrazar++;
            $segmento = [];
        }
        $poly = [[(float)$ev["x"], (float)$ev["z"], (float)$ev["cota"], (int)($ev["planta_id"] ?? 0)]];
        foreach ($segmento as $sp) {
            $poly[] = [(float)$sp["x"], (float)$sp["z"], (float)$sp["cota"], (int)($sp["planta_id"] ?? 0)];
        }
        $poly[] = [(float)$sig["x"], (float)$sig["z"], (float)$sig["cota"], (int)($sig["planta_id"] ?? 0)];
        $dists = [0.0];
        for ($k = 1; $k < count($poly); $k++) {
            $dists[] = $dists[$k - 1] + hypot($poly[$k][0] - $poly[$k - 1][0], $poly[$k][1] - $poly[$k - 1][1]);
        }
        $total = $dists[count($dists) - 1];
        for ($k = 1; $k < count($poly) - 1; $k++) {
            $frac = $total > 0 ? $dists[$k] / $total : 1.0;
            $t = (int)round($tA + ($tB - $tA) * $frac);
            $addPunto($camino, $poly[$k][0], $poly[$k][1], $poly[$k][2], $poly[$k][3], $t);
        }
        $addPunto($camino, (float)$sig["x"], (float)$sig["z"], (float)$sig["cota"], (int)($sig["planta_id"] ?? 0), $tB);
    }
    return ["camino" => $camino, "sin_trazar" => $sinTrazar];
}

