<?php

declare(strict_types=1);

/*
 * avist_reevaluar_asignar.php — aplica la re-evaluación periódica de presencias
 * `sin_rostro` con cara (motor/audit/reevaluar_sin_rostro.py).
 *
 * Entrada: JSONL con una propuesta por línea:
 *   {"clave": "<clave del avistamiento>", "foto_id": <id de fotos>,
 *    "persona_cod": "<cod_interno>", "score": 0.61}
 *
 * Por cada propuesta reutiliza `avist_ingestar()` (el mismo camino que la
 * ingesta del stream): idempotente por `clave`, fija `persona_id`/`estado`,
 * crea o amplía la estancia, deja historial y no borra nada. Además enlaza la
 * foto (que nació con `estancia_id=0`) a la estancia y actualiza el sidecar
 * archivado para no volver a re-evaluarla.
 *
 * Por defecto es dry-run (valida sin escribir): hay que pasar `--apply`.
 *
 * Uso:
 *   php tools/avist_reevaluar_asignar.php --local=1 --input=file.jsonl [--apply]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/avistamientos.php";

$opts = ["local" => 0, "input" => "", "apply" => false];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") {
        $opts["apply"] = true;
    } elseif ($arg === "--dry-run") {
        $opts["apply"] = false;
    } elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) {
        $opts["local"] = (int)$m[1];
    } elseif (preg_match('/^--input=(.+)$/', $arg, $m)) {
        $opts["input"] = trim($m[1]);
    } elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/avist_reevaluar_asignar.php --local=N --input=file.jsonl [--apply]\n");
        exit(0);
    } else {
        fwrite(STDERR, "Argumento desconocido: $arg\n");
        exit(2);
    }
}
if ($opts["local"] <= 0 || $opts["input"] === "" || !is_file($opts["input"])) {
    fwrite(STDERR, "Falta --local o --input (archivo inexistente)\n");
    exit(2);
}
$local = (string)$opts["local"];
$apply = (bool)$opts["apply"];

function reeval_emit(array $fila): void
{
    echo json_encode($fila, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES) . "\n";
}

$lineas = file($opts["input"], FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) ?: [];
foreach ($lineas as $ln) {
    $clave = "";
    try {
        $p = json_decode($ln, true);
        if (!is_array($p)) {
            throw new RuntimeException("linea_no_json");
        }
        $clave = trim((string)($p["clave"] ?? ""));
        $fotoId = (int)($p["foto_id"] ?? 0);
        $cod = trim((string)($p["persona_cod"] ?? ""));
        $score = (float)($p["score"] ?? 0.0);
        if ($clave === "" || $fotoId <= 0 || $cod === "") {
            throw new RuntimeException("propuesta_incompleta");
        }
        $sidePath = RUTA_PROYECTO . "motor/avist_sidecar/" . $local . "/"
                  . $fotoId . ".json";
        $raw = @file_get_contents($sidePath);
        if ($raw === false) {
            throw new RuntimeException("sidecar_ausente");
        }
        $side = json_decode($raw, true);
        if (!is_array($side)) {
            throw new RuntimeException("sidecar_ilegible");
        }
        if ((string)($side["clave"] ?? "") !== $clave) {
            throw new RuntimeException("clave_no_coincide");
        }
        if ((string)($side["estado"] ?? "") !== "sin_rostro") {
            reeval_emit(["ok" => false, "motivo" => "ya_resuelto", "clave" => $clave]);
            continue;
        }
        // El sidecar archivado puede ser un retrato viejo: manda la BD.
        $filaA = DB::selectOne(
            "SELECT estado FROM avistamientos WHERE clave = ? LIMIT 1", [$clave]);
        if ($filaA && (string)$filaA["estado"] !== "sin_rostro") {
            reeval_emit(["ok" => false, "motivo" => "ya_resuelto", "clave" => $clave]);
            continue;
        }
        $pid = avist_persona_por_codigo($cod);
        if ($pid === null) {
            throw new RuntimeException("persona_inexistente");
        }
        $filaP = DB::selectOne("SELECT estado FROM personas WHERE id = ?", [$pid]);
        if (!$filaP || (string)$filaP["estado"] === "fusionada") {
            throw new RuntimeException("persona_fusionada");
        }
        if (!$apply) {
            reeval_emit(["ok" => true, "clave" => $clave, "dry_run" => true]);
            continue;
        }
        // Re-ingesta de la MISMA clave con la persona resuelta: idempotente.
        $side["person"] = $cod;
        $side["estado"] = "asignado";
        $side["tentativa"] = false;
        $side["score"] = $score;
        if (array_key_exists("evidence_state", $side)) {
            $side["evidence_state"] = "IDENTIFIED";
            $side["evidence_reason"] = "reevaluacion";
        }
        $cam = (string)($side["camera_id"] ?? "");
        $avist = avist_ingestar($side, "repro_" . $fotoId . ".jpg", $local, $cam);
        if ($avist === null) {
            throw new RuntimeException("no_ingestado");
        }
        $est = DB::selectOne(
            "SELECT id FROM estancias WHERE avistamiento_id = ? ORDER BY id DESC LIMIT 1",
            [$avist]
        );
        if ($est) {
            $eid = (int)$est["id"];
            DB::execute(
                "UPDATE fotos SET estancia_id = ? WHERE avistamiento_id = ? AND (estancia_id = 0 OR estancia_id IS NULL)",
                [$eid, $avist]
            );
            avist_recalcular_portada($eid);
            avist_cuota_fotos($eid);
        }
        // Sidecar archivado -> ya resuelto: no volver a re-evaluarlo.
        $tmp = $sidePath . ".tmp";
        if (@file_put_contents($tmp, json_encode($side, JSON_UNESCAPED_UNICODE)) !== false) {
            @rename($tmp, $sidePath);
        }
        reeval_emit(["ok" => true, "clave" => $clave, "avistamiento" => (int)$avist,
                     "estancia" => $est ? (int)$est["id"] : 0,
                     "persona" => $cod]);
    } catch (Throwable $e) {
        reeval_emit(["ok" => false, "clave" => $clave,
                     "motivo" => substr($e->getMessage(), 0, 200)]);
    }
}
exit(0);
