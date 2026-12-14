<?php
declare(strict_types=1);

/*
 * backfill_fotos_captured_at.php — rellena/corrige `fotos.captured_at`.
 *
 * Contexto: la migración `sql/2026-12-14-fotos-captured-at.sql` añade
 * `fotos.captured_at` (instante real de captura, distinto de `created`).
 * Este CLI completa el histórico, sin inventar fechas, con esta prioridad:
 *
 *   1. nombre del fichero (`fotos.nombre_real_antesconversion`), con el mismo
 *      formato que interpreta `clasificadorV2.php::extrae_datos()`: es el
 *      instante exacto del frame, aunque varias fotos compartan pase;
 *   2. si el nombre no tiene fecha válida, se respeta `captured_at` existente;
 *   3. `avistamientos.ts_ini` (inicio del pase) si sigue NULL;
 *   4. `estancias.fecha_ini` como último respaldo.
 *
 * Garantías:
 *   - idempotente y convergente: solo escribe si el valor cambia;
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

$stats = ["nombre" => 0, "avistamiento" => 0, "estancia" => 0, "ya_ok" => 0, "sin_fecha" => 0];
$ultimo_id = 0;
$total = 0;

while (true) {
    $rows = DB::select(
        "SELECT f.id, f.nombre_real_antesconversion, f.captured_at, e.fecha_ini, a.ts_ini
         FROM fotos f
         LEFT JOIN estancias e ON e.id = f.estancia_id
         LEFT JOIN avistamientos a ON a.id = f.avistamiento_id
         WHERE f.id > ?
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

        $actual = ($r["captured_at"] ?? null) !== null ? (string)$r["captured_at"] : null;
        $parsed = foto_captured_at_desde_nombre((string)($r["nombre_real_antesconversion"] ?? ""));

        $captured = null;
        $fuente = "";
        if ($parsed !== null) {
            $captured = $parsed;
            $fuente = "nombre";
        } elseif ($actual !== null && $actual !== "") {
            $stats["ya_ok"]++;
            continue;
        } elseif (($r["ts_ini"] ?? null) !== null && (string)$r["ts_ini"] !== "") {
            $captured = (string)$r["ts_ini"];
            $fuente = "avistamiento";
        } elseif (($r["fecha_ini"] ?? null) !== null && (string)$r["fecha_ini"] !== "") {
            $captured = (string)$r["fecha_ini"];
            $fuente = "estancia";
        }

        if ($captured === null) {
            $stats["sin_fecha"]++;
            continue;
        }

        // Compara solo hasta segundos: el nombre no lleva fracción y la columna sí.
        if ($actual !== null && substr($actual, 0, 19) === substr($captured, 0, 19)) {
            $stats["ya_ok"]++;
            continue;
        }

        $stats[$fuente]++;
        if ($aplicar) {
            DB::execute("UPDATE fotos SET captured_at = ? WHERE id = ?", [$captured, $id]);
        }
    }
    fwrite(STDOUT, "lote hasta id {$ultimo_id} (procesadas {$total})\n");
    if ($limit > 0 && $total >= $limit) {
        break;
    }
}

fwrite(STDOUT, sprintf(
    "%s: fotos revisadas=%d · actualizadas(nombre=%d, avistamiento=%d, estancia=%d) · ya_ok=%d · sin_fecha=%d\n",
    $aplicar ? "APLICADO" : "DRY-RUN (usa --apply para escribir)",
    $total,
    $stats["nombre"],
    $stats["avistamiento"],
    $stats["estancia"],
    $stats["ya_ok"],
    $stats["sin_fecha"]
));
