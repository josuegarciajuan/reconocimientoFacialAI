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
        // Mismo nodo (p. ej. las dos marcas inicio/fin de una estancia): no es
        // un tramo sin trazar, el monigote simplemente permanece parado.
        $mismoNodo = $ev["key"] && $sig["key"] && $ev["key"] === $sig["key"];
        if ($ev["key"] && $sig["key"]
            && isset($grafo["ady"][$ev["key"]]) && isset($grafo["ady"][$sig["key"]])
            && $ev["key"] !== $sig["key"]) {
            $segmento = trayectos_tramo_metros($grafo, $ev["key"], $sig["key"]);
        }
        if (!$segmento && !$mismoNodo) {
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

/**
 * Ruta 3D a partir de los eventos de una SESIÓN DE ACTIVIDAD (evidencias ya
 * normalizadas por libs/rutas_sesiones.php), sin depender de la ruta 2D.
 *
 *   - Cada estancia emite DOS marcas temporales (inicio y fin en la cámara) para
 *     que el reproductor mantenga al monigote parado durante la parada.
 *   - Cada cruce emite UNA marca instantánea (nodo de su línea en el plano).
 *   - Los cruces anidados dentro de una estancia y los marcadores de cruce sin
 *     nodo en el grafo se omiten (no crean movimiento).
 *   - El camino se densifica igual que rutas3d_construir() (rutas3d_densificar).
 *
 * @param array $eventos lista normalizada: ['tipo'=>'estancia'|'cruce','id'=>int,
 *   't_ini'=>int|string,'t_fin'=>int|string|null,'camara_id'=>int,'linea_id'=>?int]
 * @return array{unidades:string,eventos:array,camino:array,sin_trazar:int}|null
 *         null si el local no tiene maqueta 3D válida.
 */
function rutas3d_desde_eventos(int $local_id, array $eventos, ?array $maqueta = null): ?array
{
    $maqueta = $maqueta ?? trayectos_maqueta($local_id);
    if (!$maqueta) {
        return null;
    }
    $af = trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta));
    $plano2d = trayectos_plano2d($maqueta);
    $nodosM = trayectos_nodos_metros($local_id, $maqueta, $af);
    $grafo = trayectos_grafo_metros($local_id, $maqueta, $af);

    $tiempo = static function ($valor): ?int {
        if ($valor === null || $valor === "") {
            return null;
        }
        if (is_int($valor) || is_float($valor)) {
            return (int)$valor > 0 ? (int)$valor : null;
        }
        $v = trim((string)$valor);
        if ($v === "" || str_starts_with($v, "0000-00-00")) {
            return null;
        }
        if (is_numeric($v)) {
            return (int)$v > 0 ? (int)$v : null;
        }
        $ts = strtotime($v);
        return $ts !== false && $ts > 0 ? $ts : null;
    };

    $camCache = [];
    $camara = static function (int $camId) use (&$camCache): ?array {
        if (!array_key_exists($camId, $camCache)) {
            $camCache[$camId] = DB::selectOne(
                "SELECT id, x, y, descripcion FROM camaras WHERE id = ?",
                [$camId]
            );
        }
        return $camCache[$camId];
    };
    $lpCache = [];
    $lpDeLinea = static function (int $lineaId) use (&$lpCache): ?int {
        if (!array_key_exists($lineaId, $lpCache)) {
            $lp = DB::selectOne(
                "SELECT id FROM lineas_plano WHERE linea_id = ? AND eliminada = 0 ORDER BY id ASC LIMIT 1",
                [$lineaId]
            );
            $lpCache[$lineaId] = $lp ? (int)$lp["id"] : null;
        }
        return $lpCache[$lineaId];
    };

    // Posición de la cámara: nodo representante si existe; si no, proyección
    // del lienzo 2D sobre la maqueta (mismo fallback que rutas3d_construir()).
    $posEstancia = static function (int $camId) use ($camara, $nodosM, $af, $plano2d, $maqueta): array {
        $rep = nodo_representante_camara($camId);
        $key = null;
        if ($rep) {
            $key = $rep["tipo"] === "camara"
                ? trayectos_key_camara((int)$rep["ref_id"])
                : trayectos_key_linea((int)$rep["ref_id"]);
        }
        $cam = $camara($camId);
        $desc = function_exists("camara_label")
            ? camara_label((string)($cam["descripcion"] ?? ""), $camId)
            : (string)($cam["descripcion"] ?? "");
        if ($key && isset($nodosM[$key])) {
            $p = $nodosM[$key];
            return [
                "key" => $key, "x" => $p["x"], "z" => $p["z"],
                "planta_id" => $p["planta_id"], "cota" => $p["cota"], "desc" => $desc,
            ];
        }
        $mx = 0.0;
        $mz = 0.0;
        if ($cam) {
            [$mx, $mz] = trayectos_canvas_a_mundo($af, $plano2d, (float)$cam["x"], (float)$cam["y"]);
        }
        $pl = trayectos_planta_de($maqueta, $mx, $mz);
        return [
            "key" => $key,
            "x" => round($mx, 3), "z" => round($mz, 3),
            "planta_id" => $pl ? (int)$pl["id"] : null,
            "cota" => $pl ? (float)$pl["cota"] : 0.0,
            "desc" => $desc,
        ];
    };

    $out = [];
    foreach ($eventos as $ev) {
        if (!is_array($ev)) {
            continue;
        }
        $tipo = (string)($ev["tipo"] ?? "");
        $camId = (int)($ev["camara_id"] ?? 0);
        if ($camId <= 0) {
            continue;
        }
        $tIni = $tiempo($ev["t_ini"] ?? ($ev["t"] ?? null));
        if ($tIni === null) {
            continue;
        }
        $evId = (int)($ev["id"] ?? 0);
        if ($tipo === "estancia") {
            $tFin = $tiempo($ev["t_fin"] ?? null) ?? $tIni;
            if ($tFin < $tIni) {
                $tFin = $tIni;
            }
            $pos = $posEstancia($camId);
            $base = [
                "tipo" => "estancia",
                "key" => $pos["key"],
                "camara_id" => $camId,
                "linea_id" => null,
                "x" => $pos["x"], "z" => $pos["z"],
                "planta_id" => $pos["planta_id"], "cota" => $pos["cota"],
                "desc" => $pos["desc"],
                "video_id" => (int)($ev["video_id"] ?? 0),
                "evidencia_id" => $evId,
            ];
            $out[] = ["t" => $tIni] + $base + ["marca" => "inicio"];
            if ($tFin > $tIni) {
                $out[] = ["t" => $tFin] + $base + ["marca" => "fin"];
            }
        } elseif ($tipo === "cruce") {
            $lineaId = isset($ev["linea_id"]) && $ev["linea_id"] !== null ? (int)$ev["linea_id"] : 0;
            if ($lineaId <= 0) {
                continue;
            }
            $lpId = $lpDeLinea($lineaId);
            $key = $lpId ? trayectos_key_linea($lpId) : null;
            if (!$key || !isset($nodosM[$key])) {
                continue;
            }
            $p = $nodosM[$key];
            $out[] = [
                "t" => $tIni,
                "tipo" => "cruce",
                "key" => $key,
                "camara_id" => $camId,
                "linea_id" => $lineaId,
                "x" => $p["x"], "z" => $p["z"],
                "planta_id" => $p["planta_id"], "cota" => $p["cota"],
                "desc" => "Cruce de línea",
                "video_id" => 0,
                "evidencia_id" => $evId,
                "marca" => "instante",
            ];
        }
    }

    // Orden cronológico estable (estancia antes que cruce en empate).
    usort($out, static function (array $a, array $b): int {
        $c = $a["t"] <=> $b["t"];
        if ($c !== 0) {
            return $c;
        }
        $ta = ($a["tipo"] ?? "") === "cruce" ? 1 : 0;
        $tb = ($b["tipo"] ?? "") === "cruce" ? 1 : 0;
        if ($ta !== $tb) {
            return $ta <=> $tb;
        }
        return (int)($a["evidencia_id"] ?? 0) <=> (int)($b["evidencia_id"] ?? 0);
    });

    $denso = rutas3d_densificar($out, $grafo);
    return [
        "unidades" => "m",
        "eventos" => $out,
        "camino" => $denso["camino"],
        "sin_trazar" => $denso["sin_trazar"],
    ];
}

