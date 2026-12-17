<?php
/*
 * plano3d/trayectos_ajax.php — Trayectos sobre la maqueta 3D (metros).
 *
 * Acciones (siempre acotadas al local_id de la sesión):
 *   - listar            : nodos + senderos en px y en metros (para el visor 3D).
 *   - migrar_preview    : simula la migración 2D->metros (no escribe).
 *   - migrar_aplicar    : aplica la migración (POST).
 *   - migrar_borrar     : deshace la migración (POST, lote opcional).
 *   - guardar           : crea/edita un sendero con puntos en METROS (POST).
 *   - borrar            : elimina un sendero (POST {id}).
 *   - invertir          : invierte origen/destino de un sendero (POST {id}).
 *   - renombrar         : cambia el nombre de un sendero (POST {id, nombre}).
 *   - cobertura         : pares de nodos sin camino (avisos de cobertura).
 *
 * Las escrituras mantienen sincronizadas ambas representaciones: x_m/z_m
 * (metros, maqueta) y x/y (píxeles, lienzo 2D), de modo que los editores 2D y
 * 3D ven siempre lo mismo.
 */

require_once __DIR__ . "/../../../../config/rutas.php";
require_once __DIR__ . "/../../../../libs/db.php";
require_once __DIR__ . "/../../../../libs/trayectos.php";
require_once __DIR__ . "/../../../../libs/senderos_rutas.php";
require_once __DIR__ . "/../../../../libs/plano3d.php";

@session_start();
header("Content-Type: application/json; charset=utf-8");
$local_id = (int)($_SESSION["local_id"] ?? 0);

function tj_out(array $data): void
{
    echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

function tj_body(): array
{
    $b = json_decode((string)file_get_contents("php://input"), true);
    return is_array($b) ? $b : [];
}

function tj_key(string $tipo, int $ref): string
{
    return $tipo === "camara" ? trayectos_key_camara($ref) : trayectos_key_linea($ref);
}

/** Detecta un nombre de cámara/línea para mostrar. */
function tj_nombre_nodo(string $tipo, int $ref): string
{
    if ($tipo === "camara") {
        $r = DB::selectOne("SELECT descripcion FROM camaras WHERE id = ?", [$ref]);
        return $r ? (string)$r["descripcion"] : ("Cámara " . $ref);
    }
    $r = DB::selectOne("SELECT nombre FROM lineas_plano WHERE id = ?", [$ref]);
    return $r ? (string)$r["nombre"] : ("Línea " . $ref);
}

if ($local_id <= 0) {
    tj_out(["ok" => false, "error" => "Sesión sin local."]);
}

$accion = (string)($_GET["a"] ?? "");
$maqueta = trayectos_maqueta($local_id);
$af = $maqueta ? trayectos_afinidad_fit(trayectos_pares_afinidad($maqueta)) : null;
$plano2d = $maqueta ? trayectos_plano2d($maqueta) : ["ancho" => 0, "alto" => 0];

switch ($accion) {
    case "listar": {
        $nodos = $maqueta ? trayectos_nodos_metros($local_id, $maqueta, $af) : [];
        $nodosOut = [];
        foreach ($nodos as $key => $n) {
            $n["key"] = $key;
            $n["nombre"] = $n["nombre"] !== "" ? $n["nombre"] : tj_nombre_nodo($n["tipo"], $n["ref_id"]);
            $nodosOut[] = $n;
        }
        $senderosOut = [];
        if ($maqueta) {
            foreach (senderos_del_local($local_id) as $s) {
                $rows = DB::select(
                    "SELECT x, y, x_m, z_m, planta_id, orden FROM senderos_puntos WHERE sendero_id = ? ORDER BY orden ASC, id ASC",
                    [(int)$s["id"]]
                );
                $puntosPx = [];
                $puntosM = [];
                $i = 0;
                foreach ($rows as $r) {
                    $puntosPx[] = [(int)$r["x"], (int)$r["y"]];
                    if ($r["x_m"] !== null && $r["z_m"] !== null) {
                        $puntosM[] = ["x" => (float)$r["x_m"], "z" => (float)$r["z_m"], "planta_id" => $r["planta_id"] !== null ? (int)$r["planta_id"] : null];
                    } else {
                        [$mx, $mz] = trayectos_canvas_a_mundo($af, $plano2d, (float)$r["x"], (float)$r["y"]);
                        $pl = trayectos_planta_de($maqueta, $mx, $mz);
                        $puntosM[] = ["x" => round($mx, 3), "z" => round($mz, 3), "planta_id" => $pl ? (int)$pl["id"] : null];
                    }
                    $i++;
                }
                $ka = tj_key($s["origen_tipo"], (int)$s["origen_id"]);
                $kb = tj_key($s["destino_tipo"], (int)$s["destino_id"]);
                $senderosOut[] = [
                    "id" => (int)$s["id"],
                    "origen_tipo" => $s["origen_tipo"], "origen_id" => (int)$s["origen_id"],
                    "destino_tipo" => $s["destino_tipo"], "destino_id" => (int)$s["destino_id"],
                    "estilo" => $s["estilo"], "nombre" => (string)($s["nombre"] ?? ""),
                    "nodo_a" => $ka, "nodo_b" => $kb,
                    "puntos_px" => $puntosPx, "puntos_m" => $puntosM,
                ];
            }
        }
        tj_out([
            "ok" => true,
            "tiene_maqueta" => (bool)$maqueta,
            "nodos" => $nodosOut,
            "senderos" => $senderosOut,
        ]);
    }

    case "migrar_preview":
        tj_out(trayectos_migrar_preview($local_id));

    case "migrar_aplicar": {
        if (!$maqueta) {
            tj_out(["ok" => false, "error" => "No hay maqueta 3D."]);
        }
        $b = tj_body();
        tj_out(trayectos_migrar_aplicar($local_id, $b["lote"] ?? null));
    }

    case "migrar_borrar": {
        $b = tj_body();
        tj_out(trayectos_migrar_borrar($local_id, $b["lote"] ?? null));
    }

    case "guardar": {
        if (!$maqueta) {
            tj_out(["ok" => false, "error" => "No hay maqueta 3D para situar los trayectos."]);
        }
        $b = tj_body();
        $ot = (string)($b["origen_tipo"] ?? "");
        $dt = (string)($b["destino_tipo"] ?? "");
        if (!in_array($ot, ["camara", "linea_plano"], true) || !in_array($dt, ["camara", "linea_plano"], true)) {
            tj_out(["ok" => false, "error" => "Nodos de origen/destino inválidos."]);
        }
        $oi = (int)($b["origen_id"] ?? 0);
        $di = (int)($b["destino_id"] ?? 0);
        if ($oi <= 0 || $di <= 0) {
            tj_out(["ok" => false, "error" => "Nodos sin id."]);
        }
        $estilo = in_array(($b["estilo"] ?? ""), ["recto", "ortogonal", "curvo"], true) ? $b["estilo"] : "recto";
        $nombre = mb_substr((string)($b["nombre"] ?? ""), 0, 255);
        $puntos = is_array($b["puntos"] ?? null) ? $b["puntos"] : [];
        // Puntos en metros -> px del lienzo 2D (sincronía).
        $puntosPx = [];
        foreach ($puntos as $p) {
            $mx = (float)($p["x"] ?? NAN);
            $mz = (float)($p["z"] ?? NAN);
            if (!is_finite($mx) || !is_finite($mz)) {
                continue;
            }
            $px = trayectos_mundo_a_canvas($af, $plano2d, $mx, $mz);
            if ($px === null) {
                continue;
            }
            $puntosPx[] = [(int)round($px[0]), (int)round($px[1]), $mx, $mz, isset($p["planta_id"]) ? (int)$p["planta_id"] : null];
        }
        $id = (int)($b["id"] ?? 0);
        DB::beginTransaction();
        try {
            if ($id > 0) {
                $existe = DB::selectOne("SELECT id FROM senderos WHERE id = ? AND local_id = ?", [$id, $local_id]);
                if (!$existe) {
                    DB::rollBack();
                    tj_out(["ok" => false, "error" => "Sendero no encontrado."]);
                }
                DB::execute(
                    "UPDATE senderos SET origen_tipo=?, origen_id=?, destino_tipo=?, destino_id=?, estilo=?, nombre=?, origen='manual_3d' WHERE id=?",
                    [$ot, $oi, $dt, $di, $estilo, $nombre, $id]
                );
                DB::execute("DELETE FROM senderos_puntos WHERE sendero_id = ?", [$id]);
            } else {
                $id = DB::insert(
                    "INSERT INTO senderos (local_id, origen_tipo, origen_id, destino_tipo, destino_id, estilo, nombre, origen) VALUES (?,?,?,?,?,?,?,'manual_3d')",
                    [$local_id, $ot, $oi, $dt, $di, $estilo, $nombre]
                );
            }
            foreach ($puntosPx as $ord => [$px, $py, $mx, $mz, $pl]) {
                DB::execute(
                    "INSERT INTO senderos_puntos (sendero_id, x, y, x_m, z_m, planta_id, orden) VALUES (?,?,?,?,?,?,?)",
                    [$id, $px, $py, $mx, $mz, $pl, $ord]
                );
            }
            // Longitud en metros.
            $pts = array_map(static fn($p) => [$p[2], $p[3]], $puntosPx);
            DB::execute("UPDATE senderos SET longitud_m = ? WHERE id = ?", [round(trayectos_longitud($pts), 3), $id]);
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            tj_out(["ok" => false, "error" => "Fallo al guardar: " . $e->getMessage()]);
        }
        tj_out(["ok" => true, "id" => $id]);
    }

    case "borrar": {
        $b = tj_body();
        $id = (int)($b["id"] ?? 0);
        $existe = DB::selectOne("SELECT id FROM senderos WHERE id = ? AND local_id = ?", [$id, $local_id]);
        if (!$existe) {
            tj_out(["ok" => false, "error" => "Sendero no encontrado."]);
        }
        DB::beginTransaction();
        try {
            DB::execute("DELETE FROM senderos_puntos WHERE sendero_id = ?", [$id]);
            DB::execute("DELETE FROM senderos WHERE id = ?", [$id]);
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            tj_out(["ok" => false, "error" => "Fallo al borrar: " . $e->getMessage()]);
        }
        tj_out(["ok" => true]);
    }

    case "invertir": {
        $b = tj_body();
        $id = (int)($b["id"] ?? 0);
        DB::execute(
            "UPDATE senderos SET origen_tipo=destino_tipo, origen_id=destino_id, destino_tipo=origen_tipo, destino_id=origen_id WHERE id = ? AND local_id = ?",
            [$id, $local_id]
        );
        tj_out(["ok" => true]);
    }

    case "renombrar": {
        $b = tj_body();
        $id = (int)($b["id"] ?? 0);
        $nombre = mb_substr((string)($b["nombre"] ?? ""), 0, 255);
        DB::execute("UPDATE senderos SET nombre = ? WHERE id = ? AND local_id = ?", [$nombre, $id, $local_id]);
        tj_out(["ok" => true]);
    }

    case "cobertura": {
        if (!$maqueta) {
            tj_out(["ok" => true, "sin_camino" => [], "aislados" => []]);
        }
        $grafo = trayectos_grafo_metros($local_id, $maqueta, $af);
        $nodos = trayectos_nodos_metros($local_id, $maqueta, $af);
        $cams = array_keys(array_filter($nodos, static fn($n) => $n["tipo"] === "camara"));
        $sin = [];
        for ($i = 0; $i < count($cams); $i++) {
            for ($j = $i + 1; $j < count($cams); $j++) {
                $r = camino_entre_nodos($grafo, $cams[$i], $cams[$j]);
                if ($r === null) {
                    $sin[] = [$cams[$i], $cams[$j]];
                }
            }
        }
        $aislados = [];
        foreach ($nodos as $k => $n) {
            if (empty($grafo["ady"][$k])) {
                $aislados[] = $k;
            }
        }
        tj_out(["ok" => true, "sin_camino" => $sin, "aislados" => $aislados]);
    }

    default:
        tj_out(["ok" => false, "error" => "Acción desconocida: " . $accion]);
}
