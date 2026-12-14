<?php
declare(strict_types=1);

/*
 * backfill_fotos_captured_at.php — rellena `fotos.captured_at` histórico.
 *
 * Contexto: la migración `sql/2026-12-14-fotos-captured-at.sql` añade
 * `fotos.captured_at` (instante real de captura, distinto de `created`) y
 * rellena solo las fotos con avistamiento (sidecar F4 -> `avistamientos.ts_ini`).
 * Este CLI completa el resto, sin inventar fechas, en este orden:
 *
 *   1. nombre del fichero (`fotos.nombre_real_antesconversion`), con el mismo
 *      formato que interpreta `clasificadorV2.php::extrae_datos()`;
 *   2. `avistamientos.ts_ini` si quedara algún hueco;
 *   3. `estancias.fecha_ini` como último respaldo (la estancia es la ventana
 *      de presencia donde el clasificador detectó la cara).
 *
 * Garantías:
 *   - idempotente: solo toca filas con `captured_at IS NULL`;
 *   - `--dry-run` por defecto; escribir requiere `--apply`;
 *   - por lotes (`--batch=N`) y con `--limit=N` opcional.
 *
 * Uso:
 *   php tools/backfill_fotos_captured_at.php [--dry-run] [--apply]
 *        [--batch=N] [--limit=N]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/fotos.php";

$opts = ["apply" => false, "batch" => 500, "limit" => 0];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") { $opts["apply"] = true; }
    elseif ($arg === "--dry-run") { /* modo por defecto */ }
    elseif (preg_match('/^--batch=(\d+)$/', $arg, $m)) { $opts["batch"] = max(1, (int)$m[1]); }
    elseif (preg_match('/^--limit=(\d+)$/', $arg, $m)) { $opts["limit"] = (int)$m[1]; }
    elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/backfill_fotos_captured_at.php [--dry-run] [--apply] [--batch=N] [--limit=N]\n");
        exit(0);
    }
}

$aplicar = (bool)$opts["apply"];
$batch = (int)$opts["batch"];
$limit = (int)$opts["limit"];

$stats = ["nombre" => 0, "avistamiento" => 0, "estancia" => 0, "sin_fecha" => 0];
$ultimo_id = 0;
$total = 0;

while (true) {
    $rows = DB::select(
        "SELECT f.id, f.nombre_real_antesconversion, e.fecha_ini, a.ts_ini
         FROM fotos f
         LEFT JOIN estancias e ON e.id = f.estancia_id
         LEFT JOIN avistamientos a ON a.id = f.avistamiento_id
         WHERE f.captured_at IS NULL AND f.id > ?
         ORDER BY f.id ASC
         LIMIT " . $batch,
        [$ultimo_id]
    );
    if (!$rows) {
        break;
    }
    foreach ($rows as $r) {
        $id = (int)$r["id"];
        $ultimo_id = $id;
        $total++;

        $captured = foto_captured_at_desde_nombre((string)($r["nombre_real_antesconversion"] ?? ""));
        $fuente = "nombre";
        if ($captured === null && ($r["ts_ini"] ?? null) !== null && (string)$r["ts_ini"] !== "") {
            $captured = (string)$r["ts_ini"];
            $fuente = "avistamiento";
        }
        if ($captured === null && ($r["fecha_ini"] ?? null) !== null && (string)$r["fecha_ini"] !== "") {
            $captured = (string)$r["fecha_ini"];
            $fuente = "estancia";
        }
        if ($captured === null) {
            $stats["sin_fecha"]++;
            continue;
        }
        $stats[$fuente]++;
        if ($aplicar) {
            DB::execute(
                "UPDATE fotos SET captured_at = ? WHERE id = ? AND captured_at IS NULL",
                [$captured, $id]
            );
        }
    }
    fwrite(STDOUT, "lote hasta id {$ultimo_id} (procesadas {$total})\n");
    if ($limit > 0 && $total >= $limit) {
        break;
    }
}

fwrite(STDOUT, sprintf(
    "%s: fotos revisadas=%d · nombre=%d · avistamiento=%d · estancia=%d · sin_fecha=%d\n",
    $aplicar ? "APLICADO" : "DRY-RUN (usa --apply para escribir)",
    $total,
    $stats["nombre"],
    $stats["avistamiento"],
    $stats["estancia"],
    $stats["sin_fecha"]
));
