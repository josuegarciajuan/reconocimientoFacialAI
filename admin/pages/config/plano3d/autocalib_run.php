<?php
declare(strict_types=1);

/*
 * admin/pages/config/plano3d/autocalib_run.php — ejecutor de la autoubicación.
 *
 * Se lanza desde el panel en segundo plano (`setsid nohup`), nunca desde la
 * web de forma síncrona (el ajuste tarda decenas de segundos por cámara en un
 * servidor cargado).
 *
 * Uso:  php autocalib_run.php <local_id> <id,id,id>
 *
 * - toma el lock `plano3d_<local>.autocalib.lock` (un trabajo por local);
 * - por cada cámara: captura, ajusta, guarda borrador y actualiza el estado;
 * - respeta la marca de cancelación del estado (`cancelar: true`);
 * - nunca aborta el local entero por una cámara que falle.
 */

if (PHP_SAPI !== "cli") {
    http_response_code(403);
    exit("Solo CLI\n");
}

require_once __DIR__ . "/../../../../config/rutas.php";
require_once __DIR__ . "/../../../../libs/db.php";
require_once __DIR__ . "/../../../../libs/plano3d.php";
require_once __DIR__ . "/../../../../libs/snapshots.php";
require_once __DIR__ . "/../../../../libs/lineas3d.php";
require_once __DIR__ . "/../../../../libs/lineas3d_geo.php";

$local = (int)($argv[1] ?? 0);
$lista = (string)($argv[2] ?? "");
$ids = array_values(array_filter(array_map("intval", explode(",", $lista))));
if ($local <= 0 || !$ids) {
    fwrite(STDERR, "uso: autocalib_run.php <local_id> <cam1,cam2,...>\n");
    exit(2);
}

// Lock exclusivo no bloqueante: si ya hay uno, no se pisa.
$lockPath = l3da_lock_path($local);
$lock = @fopen($lockPath, "c");
if (!$lock) {
    fwrite(STDERR, "no se pudo abrir el lock\n");
    exit(3);
}
if (!flock($lock, LOCK_EX | LOCK_NB)) {
    fwrite(STDERR, "ya hay un trabajo de autoubicación en marcha\n");
    exit(4);
}

$st = l3da_estado_leer($local);
$st["estado"] = "ejecutando";
$st["inicio"] = (int)($st["inicio"] ?: time());
$st["pid"] = getmypid();
if (!is_array($st["camaras"]) || !$st["camaras"]) {
    $st["camaras"] = array_map(static function ($id) {
        return ["id" => $id, "paso" => "en_cola", "mensaje" => "", "borrador_id" => 0];
    }, $ids);
}

$indice = [];
foreach ($st["camaras"] as $i => $c) {
    $indice[(int)$c["id"]] = $i;
}

function guardar_estado(int $local, array $st): void
{
    l3da_estado_escribir($local, $st);
}

$fallos = 0;
try {
    foreach ($ids as $cid) {
        // Cancelación cooperativa entre cámaras.
        $actual = l3da_estado_leer($local);
        if (!empty($actual["cancelar"])) {
            $st["estado"] = "cancelado";
            $st["mensaje"] = "Cancelado por el usuario.";
            $st["fin"] = time();
            break;
        }
        $i = $indice[$cid] ?? null;
        if ($i !== null) {
            $st["camaras"][$i]["paso"] = "capturando";
            $st["camaras"][$i]["mensaje"] = "";
        }
        $st["actual"] = $cid;
        $st["mensaje"] = "Analizando la cámara " . $cid . "…";
        guardar_estado($local, $st);

        $r = l3da_analizar($local, $cid);
        if ($i !== null) {
            $st["camaras"][$i]["paso"] = !empty($r["ok"]) ? "listo" : "error";
            $st["camaras"][$i]["mensaje"] = (string)($r["mensaje"] ?? "");
            $st["camaras"][$i]["borrador_id"] = (int)($r["borrador_id"] ?? 0);
            if (!empty($r["ok"])) {
                foreach (["residuo_px", "cobertura", "ambiguedad", "confianza",
                          "lente", "motivo", "desplazamiento_m"] as $k) {
                    if (isset($r[$k])) {
                        $st["camaras"][$i][$k] = $r[$k];
                    }
                }
                if (!empty($r["aplicado"])) {
                    $st["camaras"][$i]["aplicado"] = true;
                }
            } else {
                $fallos++;
            }
        }
        guardar_estado($local, $st);
    }
    if ($st["estado"] === "ejecutando") {
        $st["estado"] = $fallos === count($ids) ? "error" : "listo";
        $st["mensaje"] = $fallos > 0
            ? "Terminado con " . $fallos . " cámara(s) sin resultado."
            : "Terminado.";
        $st["fin"] = time();
    }
    $st["cancelar"] = false;
    guardar_estado($local, $st);
} catch (Throwable $e) {
    $st["estado"] = "error";
    $st["mensaje"] = "Error inesperado: " . $e->getMessage();
    $st["fin"] = time();
    guardar_estado($local, $st);
    fwrite(STDERR, $e->getMessage() . "\n");
} finally {
    flock($lock, LOCK_UN);
    fclose($lock);
}
exit(0);
