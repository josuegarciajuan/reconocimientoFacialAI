<?php
declare(strict_types=1);

/*
 * backfill_frames.php — recuperación histórica de frames completos.
 *
 * Para cada foto SIN `admin/fotos_originales/<id>.jpg`, intenta recuperar el
 * frame nativo desde las fuentes todavía presentes en disco:
 *
 *   1. motor/photo_evidence/<local>/<camara>/<correlation_id>.jpg
 *
 * Nunca sobrescribe un frame existente, valida que el origen sea JPEG no vacío y
 * publica con escritura temporal + rename atómico.
 *
 * Uso:
 *   php tools/backfill_frames.php [--dry-run] [--local=N] [--limit=N] [--report]
 *
 *   --dry-run  (por defecto la primera vez) no escribe nada, solo informa.
 *   --local=N  limita a un local.
 *   --limit=N  procesa como máximo N fotos.
 *   --apply    aplica de verdad (obligatorio para escribir).
 *   --report   solo imprime la cobertura (totales y faltantes).
 *
 * Es idempotente: se puede reanudar ejecutándolo otra vez.
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/photo_images.php";

$opts = ["apply" => false, "dry" => false, "local" => 0, "limit" => 0, "report" => false];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") { $opts["apply"] = true; }
    elseif ($arg === "--dry-run") { $opts["dry"] = true; }
    elseif ($arg === "--report") { $opts["report"] = true; }
    elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) { $opts["local"] = (int)$m[1]; }
    elseif (preg_match('/^--limit=(\d+)$/', $arg, $m)) { $opts["limit"] = (int)$m[1]; }
    elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/backfill_frames.php [--apply|--dry-run] [--local=N] [--limit=N] [--report]\n");
        exit(0);
    }
}

/** Valida que un fichero es un JPEG legible y no vacío. */
function bf_jpeg_valido(string $path): bool
{
    if (!is_file($path) || filesize($path) < 128) { return false; }
    $info = @getimagesize($path);
    return is_array($info) && ($info[2] ?? 0) === IMAGETYPE_JPEG;
}

$where = [];
$params = [];
if ($opts["local"] > 0) { $where[] = "c.local_id = ?"; $params[] = (string)$opts["local"]; }
$whereSql = $where ? ("WHERE " . implode(" AND ", $where)) : "";

$base = "FROM fotos f
         JOIN estancias e ON e.id = f.estancia_id
         JOIN camaras c ON c.id = e.camara_id";

$total = (int)(DB::selectOne("SELECT COUNT(*) n $base $whereSql", $params)["n"] ?? 0);

$rows = DB::select(
    "SELECT f.id, f.identificador_unico, e.camara_id, c.local_id
     $base $whereSql ORDER BY f.id ASC",
    $params
);

$existentes = 0;
$faltantes = [];
foreach ($rows as $r) {
    $fid = (int)$r["id"];
    if (foto_original_existe($fid)) { $existentes++; }
    else { $faltantes[] = $r; }
}

$pct = $total > 0 ? round(100 * $existentes / $total, 1) : 100.0;
fwrite(STDOUT, sprintf(
    "[frames] total=%d existentes=%d faltantes=%d cobertura=%.1f%%%s\n",
    $total, $existentes, count($faltantes), $pct,
    $opts["local"] > 0 ? (" local=" . $opts["local"]) : ""
));

if ($opts["report"]) {
    exit(0);
}

if (!$opts["apply"] && !$opts["dry"]) {
    fwrite(STDOUT, "[frames] modo simulación por defecto. Usa --apply para escribir.\n");
}

$limite = $opts["limit"] > 0 ? min($opts["limit"], count($faltantes)) : count($faltantes);

$recuperadas = 0;
$sin_fuente = 0;
$invalido = 0;
$omitidas = 0;

for ($i = 0; $i < $limite; $i++) {
    $r = $faltantes[$i];
    $fid = (int)$r["id"];
    $corr = (string)($r["identificador_unico"] ?? "");
    $cam = (string)$r["camara_id"];
    $local = (string)$r["local_id"];

    // Nunca sobrescribir.
    if (foto_original_existe($fid)) { $omitidas++; continue; }

    if ($corr === "") { $sin_fuente++; continue; }

    try {
        $origen = foto_original_staging_path($local, $cam, $corr);
    } catch (Throwable $e) {
        $invalido++; continue;
    }

    if (!is_file($origen)) {
        $sin_fuente++;
        continue;
    }
    if (!bf_jpeg_valido($origen)) {
        $invalido++;
        continue;
    }

    $destino = foto_original_path($fid);
    $dir = dirname($destino);
    if (!is_dir($dir) && !$opts["apply"]) {
        // en dry-run no creamos directorios
    }

    if (!$opts["apply"]) {
        fwrite(STDOUT, "[frames] (dry) foto {$fid}: {$origen} -> {$destino}\n");
        $recuperadas++;
        continue;
    }

    if (!is_dir($dir) && !@mkdir($dir, 0755, true) && !is_dir($dir)) {
        $invalido++;
        continue;
    }
    $tmp = $destino . ".backfill.tmp";
    if (@copy($origen, $tmp) && is_file($tmp) && filesize($tmp) > 0) {
        if (@rename($tmp, $destino)) {
            @chmod($destino, 0644);
            $recuperadas++;
        } else {
            @unlink($tmp);
            $invalido++;
        }
    } else {
        @unlink($tmp);
        $invalido++;
    }
}

fwrite(STDOUT, sprintf(
    "[frames] %s: recuperadas=%d sin_fuente=%d invalidas=%d ya_existian=%d\n",
    $opts["apply"] ? "aplicado" : "simulado",
    $recuperadas, $sin_fuente, $invalido, $omitidas
));
