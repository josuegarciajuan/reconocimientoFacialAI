<?php
declare(strict_types=1);

/*
 * backfill_frames.php — recuperación histórica de frames completos.
 *
 * Para cada foto SIN `admin/fotos_originales/<id>.jpg`, intenta recuperar el
 * frame nativo de estas fuentes, EN ESTE ORDEN, sin inventar evidencia:
 *
 *   1. Evidencia pendiente: motor/photo_evidence/<local>/<cam>/<corr>.jpg
 *   2. Frame compañero:     motor/caras/sinclasificar/<local>/<cam>_frame/<base>.jpg
 *      (base = stem del crop sin el índice de cara final `_<n>`).
 *   3. Vídeo vinculado a la estancia (estancias.video_id), extrayendo el
 *      fotograma en el offset que indica el nombre del crop (`<base>_<segs>`).
 *   4. Vídeo de la misma cámara cuyo intervalo contiene la estancia, SOLO si
 *      hay un único candidato (si hay varios, se considera ambiguo y se omite).
 *
 * Regla temporal (documentada): el offset de extracción es el sufijo
 * `<segs>` del identificador del crop; si no está disponible, se usa
 * `estancia.fecha_ini - video.fecha_ini`. Solo se acepta un vídeo cuya
 * coincidencia con el crop/estancia sea inequívoca.
 *
 * Garantías:
 *   - nunca sobrescribe un frame existente;
 *   - valida que el origen sea un JPEG legible y no vacío;
 *   - escritura temporal + rename atómico;
 *   - comprueba espacio libre mínimo antes de aplicar;
 *   - `--dry-run` es el modo por defecto (no escribe nada sin `--apply`);
 *   - idempotente y reanudable;
 *   - resumen por fuente y por motivo del remanente.
 *
 * Uso:
 *   php tools/backfill_frames.php [--report] [--dry-run] [--apply]
 *        [--local=N] [--limit=N] [--foto-desde=N] [--foto-hasta=N]
 *        [--min-free-mb=N] [--log=archivo]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/photo_images.php";

$opts = [
    "apply" => false, "dry" => false, "report" => false,
    "local" => 0, "limit" => 0, "foto_desde" => 0, "foto_hasta" => 0,
    "min_free_mb" => 50, "log" => "",
];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") { $opts["apply"] = true; }
    elseif ($arg === "--dry-run") { $opts["dry"] = true; }
    elseif ($arg === "--report") { $opts["report"] = true; }
    elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) { $opts["local"] = (int)$m[1]; }
    elseif (preg_match('/^--limit=(\d+)$/', $arg, $m)) { $opts["limit"] = (int)$m[1]; }
    elseif (preg_match('/^--foto-desde=(\d+)$/', $arg, $m)) { $opts["foto_desde"] = (int)$m[1]; }
    elseif (preg_match('/^--foto-hasta=(\d+)$/', $arg, $m)) { $opts["foto_hasta"] = (int)$m[1]; }
    elseif (preg_match('/^--min-free-mb=(\d+)$/', $arg, $m)) { $opts["min_free_mb"] = (int)$m[1]; }
    elseif (preg_match('/^--log=(.+)$/', $arg, $m)) { $opts["log"] = $m[1]; }
    elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/backfill_frames.php [--report] [--dry-run] [--apply] [--local=N] [--limit=N] [--foto-desde=N] [--foto-hasta=N] [--min-free-mb=N] [--log=archivo]\n");
        exit(0);
    }
}

function bf_log(string $msg, string $fichero): void
{
    fwrite(STDOUT, $msg . "\n");
    if ($fichero !== "") { @file_put_contents($fichero, $msg . "\n", FILE_APPEND); }
}

/** Valida que un fichero es un JPEG legible y no vacío. */
function bf_jpeg_valido(string $path): bool
{
    if (!is_file($path) || filesize($path) < 128) { return false; }
    $info = @getimagesize($path);
    return is_array($info) && ($info[2] ?? 0) === IMAGETYPE_JPEG;
}

/** `<base>_<idx>` -> `<base>`: quita el índice de cara final si es numérico. */
function bf_frame_stem(string $stem): string
{
    $pos = strrpos($stem, "_");
    if ($pos === false) { return $stem; }
    $sufijo = substr($stem, $pos + 1);
    return ($sufijo !== "" && ctype_digit($sufijo)) ? substr($stem, 0, $pos) : $stem;
}

/** Offset en segundos codificado al final del stem del crop, o null. */
function bf_segs_de_stem(string $stem): ?float
{
    if (preg_match('/_(\d+(?:\.\d+)?)$/', $stem, $m)) {
        return (float)$m[1];
    }
    return null;
}

function bf_frame_dir(string $local, string $cam): string
{
    return rtrim(RUTA_PROYECTO, "/") . "/motor/caras/sinclasificar/" . $local . "/" . $cam . "_frame";
}

function bf_free_mb(string $path): float
{
    $dir = is_dir($path) ? $path : dirname($path);
    $free = @disk_free_space($dir);
    return $free === false ? -1.0 : $free / 1048576.0;
}

$where = [];
$params = [];
if ($opts["local"] > 0) { $where[] = "c.local_id = ?"; $params[] = (string)$opts["local"]; }
if ($opts["foto_desde"] > 0) { $where[] = "f.id >= ?"; $params[] = (string)$opts["foto_desde"]; }
if ($opts["foto_hasta"] > 0) { $where[] = "f.id <= ?"; $params[] = (string)$opts["foto_hasta"]; }
$whereSql = $where ? ("WHERE " . implode(" AND ", $where)) : "";

$base = "FROM fotos f
         JOIN estancias e ON e.id = f.estancia_id
         JOIN camaras c ON c.id = e.camara_id";

$total = (int)(DB::selectOne("SELECT COUNT(*) n $base $whereSql", $params)["n"] ?? 0);

$rows = DB::select(
    "SELECT f.id, f.identificador_unico, e.camara_id, c.local_id,
            e.id estancia_id, e.video_id, e.fecha_ini, e.fecha_fin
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
bf_log(sprintf(
    "[frames] total=%d existentes=%d faltantes=%d cobertura=%.1f%%%s",
    $total, $existentes, count($faltantes), $pct,
    $opts["local"] > 0 ? (" local=" . $opts["local"]) : ""
), $opts["log"]);

if ($opts["report"]) {
    exit(0);
}

if (!$opts["apply"] && !$opts["dry"]) {
    bf_log("[frames] modo simulación por defecto. Usa --apply para escribir.", $opts["log"]);
}

$ffmpeg = getenv("FFMPEG") ?: "ffmpeg";
$ffmpeg_disponible = trim((string)@shell_exec("command -v " . escapeshellarg($ffmpeg) . " 2>/dev/null")) !== "";

$limite = $opts["limit"] > 0 ? min($opts["limit"], count($faltantes)) : count($faltantes);
$dest_dir = dirname(foto_original_path(1));

$recuperadas = 0;
$por_fuente = ["evidence" => 0, "frame" => 0, "video_estancia" => 0, "video_intervalo" => 0];
$motivos = [];

/** Resuelve una fuente inequívoca para una fila. Devuelve [ruta|null, fuente, motivo]. */
function bf_resolver_fuente(array $r, string $ffmpeg, bool $ffmpeg_disponible): array
{
    $fid = (int)$r["id"];
    $corr = (string)($r["identificador_unico"] ?? "");
    $cam = (string)$r["camara_id"];
    $local = (string)$r["local_id"];
    $stem = $corr !== "" ? bf_frame_stem($corr) : "";

    // 1) Evidencia pendiente.
    if ($corr !== "") {
        try {
            $p = foto_original_staging_path($local, $cam, $corr);
            if (is_file($p) && bf_jpeg_valido($p)) { return [$p, "evidence", ""]; }
        } catch (Throwable $e) { /* componente inválido: seguir */ }
    }

    // 2) Frame compañero del crop.
    if ($stem !== "") {
        $p = rtrim(bf_frame_dir($local, $cam), "/") . "/" . $stem . ".jpg";
        if (is_file($p) && bf_jpeg_valido($p)) { return [$p, "frame", ""]; }
    }

    // 3) Vídeo vinculado a la estancia.
    $video = null;
    if ((int)($r["video_id"] ?? 0) > 0) {
        $video = DB::selectOne(
            "SELECT id, nombre, ruta, fecha_ini FROM videos WHERE id = ? AND camara_id = ? AND local_id = ?",
            [(int)$r["video_id"], (int)$cam, (int)$local]
        );
    }
    $fuenteVideo = "video_estancia";

    // 4) Vídeo de la misma cámara que contiene la estancia (único candidato).
    if (!$video && !empty($r["fecha_ini"])) {
        $cands = DB::select(
            "SELECT id, nombre, ruta, fecha_ini FROM videos
             WHERE local_id = ? AND camara_id = ?
               AND fecha_ini <= ? AND COALESCE(fecha_fin, fecha_ini) >= ?
             ORDER BY id ASC",
            [(int)$local, (int)$cam, (string)$r["fecha_fin"], (string)$r["fecha_ini"]]
        );
        if (count($cands) === 1) { $video = $cands[0]; $fuenteVideo = "video_intervalo"; }
        elseif (count($cands) > 1) { return [null, "", "ambiguo_video"]; }
    }

    if (!$video) { return [null, "", "sin_fuente"]; }
    if (!$ffmpeg_disponible) { return [null, "", "ffmpeg_no_disponible"]; }

    $ruta = (string)($video["ruta"] ?? "");
    if ($ruta === "") { return [null, "", "video_sin_ruta"]; }
    $video_abs = (str_starts_with($ruta, "/")) ? $ruta : rtrim(RUTA_PROYECTO, "/") . "/" . ltrim($ruta, "/");
    if (!is_file($video_abs)) { return [null, "", "video_no_existe"]; }

    // Offset temporal documentado: segs del stem del crop; si no, estancia - vídeo.
    $segs = $stem !== "" ? bf_segs_de_stem($stem) : null;
    if ($segs === null && !empty($r["fecha_ini"]) && !empty($video["fecha_ini"])) {
        $segs = (float)strtotime((string)$r["fecha_ini"]) - (float)strtotime((string)$video["fecha_ini"]);
    }
    if ($segs === null || $segs < 0) { return [null, "", "sin_offset_temporal"]; }

    $tmp = tempnam(sys_get_temp_dir(), "bfframe_");
    if ($tmp === false) { return [null, "", "sin_temp"]; }
    $tmpJpg = $tmp . ".jpg";
    @unlink($tmp);
    $cmd = escapeshellarg($ffmpeg)
        . " -hide_banner -loglevel error -ss " . escapeshellarg(sprintf("%.3f", $segs))
        . " -i " . escapeshellarg($video_abs)
        . " -frames:v 1 -q:v 2 -y " . escapeshellarg($tmpJpg) . " 2>/dev/null";
    @exec($cmd, $out, $code);
    if ($code !== 0 || !is_file($tmpJpg) || !bf_jpeg_valido($tmpJpg)) {
        @unlink($tmpJpg);
        return [null, "", "extraccion_fallida"];
    }
    return [$tmpJpg, $fuenteVideo, ""];
}

for ($i = 0; $i < $limite; $i++) {
    $r = $faltantes[$i];
    $fid = (int)$r["id"];

    if (foto_original_existe($fid)) { continue; }

    if ($opts["apply"]) {
        $free = bf_free_mb($dest_dir);
        if ($free >= 0 && $free < (float)$opts["min_free_mb"]) {
            bf_log("[frames] abortado: espacio libre insuficiente ({$free} MB < {$opts["min_free_mb"]} MB).", $opts["log"]);
            break;
        }
    }

    [$origen, $fuente, $motivo] = bf_resolver_fuente($r, $ffmpeg, $ffmpeg_disponible);

    if ($origen === null) {
        $motivos[$motivo] = ($motivos[$motivo] ?? 0) + 1;
        continue;
    }

    $destino = foto_original_path($fid);
    if (!$opts["apply"]) {
        bf_log("[frames] (dry) foto {$fid}: {$fuente} {$origen} -> {$destino}", $opts["log"]);
        $recuperadas++;
        $por_fuente[$fuente] = ($por_fuente[$fuente] ?? 0) + 1;
        if (str_starts_with($origen, sys_get_temp_dir())) { @unlink($origen); }
        continue;
    }

    $dir = dirname($destino);
    if (!is_dir($dir) && !@mkdir($dir, 0755, true) && !is_dir($dir)) {
        $motivos["sin_destino"] = ($motivos["sin_destino"] ?? 0) + 1;
        if (str_starts_with($origen, sys_get_temp_dir())) { @unlink($origen); }
        continue;
    }

    $tmp = $destino . ".backfill.tmp";
    if (@copy($origen, $tmp) && is_file($tmp) && filesize($tmp) > 0 && @rename($tmp, $destino)) {
        @chmod($destino, 0644);
        $recuperadas++;
        $por_fuente[$fuente] = ($por_fuente[$fuente] ?? 0) + 1;
        bf_log("[frames] foto {$fid}: recuperada desde {$fuente}", $opts["log"]);
    } else {
        @unlink($tmp);
        $motivos["fallo_escritura"] = ($motivos["fallo_escritura"] ?? 0) + 1;
    }
    if (str_starts_with($origen, sys_get_temp_dir())) { @unlink($origen); }
}

$resumen = sprintf(
    "[frames] %s: recuperadas=%d (evidence=%d frame=%d video_estancia=%d video_intervalo=%d)",
    $opts["apply"] ? "aplicado" : "simulado",
    $recuperadas,
    $por_fuente["evidence"], $por_fuente["frame"],
    $por_fuente["video_estancia"], $por_fuente["video_intervalo"]
);
bf_log($resumen, $opts["log"]);
if ($motivos) {
    ksort($motivos);
    $partes = [];
    foreach ($motivos as $k => $v) { $partes[] = "{$k}={$v}"; }
    bf_log("[frames] omitidas por motivo: " . implode(" ", $partes), $opts["log"]);
}
