<?php
declare(strict_types=1);

/*
 * snapshots_refresh.php — refresco secuencial de snapshots de cámaras.
 *
 * Pensado para un timer systemd (rf-snapshots.timer). Mantiene frescas las
 * miniaturas de Live y del trazador de líneas sin que dependan de que el
 * usuario abra la página. Se ejecuta en serie (una cámara cada vez) para no
 * saturar el NVR/cámaras con 10+ conexiones RTSP simultáneas, que era la causa
 * de que solo se cargaran 2-3 previews.
 *
 * - Salta las cámaras cuyo snapshot tiene menos de RF_SNAP_REFRESH_MAX_AGE s
 *   (def. 25).
 * - Lock global para no solapar ejecuciones.
 * - Timeout por cámara (def. 12 s) y log acotado en fotos_camara/dofoto.log.
 *
 * Uso: php tools/snapshots_refresh.php
 */

if (PHP_SAPI !== "cli") {
    exit(0);
}

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/snapshots.php";

if (!defined("RUTA_PYTHON")) {
    exit(0);
}

/* V4.3/T06 (D4): las miniaturas las genera el motor en directo; este
   refrescador es SOLO respaldo para cámaras cuya miniatura supere
   RF_SNAP_FALLBACK_AGE_S (default 300 s): motor parado o cámara sin fotogramas
   recientes. Antes de D4 se usaba RF_SNAP_REFRESH_MAX_AGE (90 s). */
$maxAge = (int)(getenv("RF_SNAP_FALLBACK_AGE_S") ?: 300);
if ($maxAge < 60) { $maxAge = 300; }
$timeout = (int)(getenv("RF_SNAP_REFRESH_TIMEOUT") ?: 12);
if ($timeout < 3) { $timeout = 12; }

snapshot_asegurar_dir();

$lockPath = snapshot_dir() . "/.refresh.lock";
$lock = @fopen($lockPath, "c");
if ($lock !== false && !flock($lock, LOCK_EX | LOCK_NB)) {
    /* Ya hay un ciclo en marcha: no solapar. */
    exit(0);
}

$cams = DB::select(
    "SELECT id, url_conexion FROM camaras
     WHERE sistema = 0 AND encendida = 1
     ORDER BY id ASC"
);

$intentadas = 0;
$ok = 0;
$log = snapshot_dir() . "/dofoto.log";

foreach ($cams as $c) {
    $id = (int)$c["id"];
    $url = (string)($c["url_conexion"] ?? "");
    if ($id <= 0 || $url === "") { continue; }

    $info = snapshot_info($id);
    if ($info["existe"] && $info["edad"] >= 0 && $info["edad"] < $maxAge) {
        continue;
    }

    $cmd = escapeshellarg(RUTA_PYTHON)
        . " " . escapeshellarg(rtrim(RUTA_PROYECTO, "/") . "/motor/dofoto.py")
        . " " . $id
        . " " . escapeshellarg($url)
        . " " . escapeshellarg(RUTA_PROYECTO)
        . " " . snapshot_ancho();

    $out = [];
    $code = 0;
    @exec("timeout " . $timeout . " " . $cmd . " 2>> " . escapeshellarg($log), $out, $code);
    $intentadas++;
    if ($code === 0) { $ok++; }
}

/* Evitar que el log crezca sin límite. */
if (is_file($log) && filesize($log) > 1048576) {
    @rename($log, $log . ".1");
}

if ($intentadas > 0) {
    echo "[snapshots] refrescadas " . $ok . "/" . $intentadas . "\n";
}

if ($lock !== false) {
    flock($lock, LOCK_UN);
    fclose($lock);
}
