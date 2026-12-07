<?php

/*
 * snapshots.php — fuente única para los snapshots de cámara del panel.
 *
 * Un "snapshot" es la última imagen JPEG ligera que dofoto.py deja en
 * admin/fotos_camara/<id>.jpg. Lo usan tanto Live (rejilla + modal) como el
 * trazador de líneas de Configuración. Antes cada pantalla construía su propia
 * ruta y el trazador buscaba `.png` (formato ya no generado), por lo que las
 * miniaturas y el lienzo quedaban vacíos.
 *
 * Contrato:
 *   snapshot_info($id)  -> ["existe","mtime","edad","url","abs"]
 *   snapshot_refrescar($id, $url_conexion) -> lanza dofoto.py si procede
 *   snapshot_ancho()    -> ancho JPEG de la rejilla
 */

if (!defined("RUTA_PROYECTO")) {
    require_once __DIR__ . "/../config/rutas.php";
}

/** Ancho JPEG por defecto de los snapshots de la rejilla. */
function snapshot_ancho(): int
{
    $ancho = (int)(getenv("RF_SNAP_WIDTH") ?: 640);
    return $ancho >= 160 ? $ancho : 640;
}

/** Directorio absoluto de snapshots. */
function snapshot_dir(): string
{
    return rtrim(RUTA_PROYECTO, "/") . "/admin/fotos_camara";
}

/**
 * Asegura que existe el directorio de snapshots y es escribible.
 * El proceso web (www-data) puede no poder crear subdirectorios bajo admin/
 * (root:root 755); el deploy crea este directorio con permisos correctos.
 * Devuelve true si se puede escribir en él.
 */
function snapshot_asegurar_dir(): bool
{
    $dir = snapshot_dir();
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
        @chmod($dir, 0775);
    }
    if (!is_dir($dir)) {
        return false;
    }
    if (!is_writable($dir)) {
        @chmod($dir, 0777);
    }
    return is_writable($dir);
}

/** Ruta absoluta del snapshot de una cámara. */
function snapshot_abs(int $camara_id): string
{
    return snapshot_dir() . "/" . $camara_id . ".jpg";
}

/** URL relativa (desde admin/) del snapshot. */
function snapshot_rel(int $camara_id): string
{
    return "fotos_camara/" . $camara_id . ".jpg";
}

/**
 * Estado de un snapshot.
 * @return array{existe:bool,mtime:int,edad:int,url:string,abs:string}
 */
function snapshot_info(int $camara_id): array
{
    $abs = snapshot_abs($camara_id);
    $existe = is_file($abs);
    $mtime = $existe ? (int)filemtime($abs) : 0;
    return [
        "existe" => $existe,
        "mtime"  => $mtime,
        "edad"   => $existe ? max(0, time() - $mtime) : -1,
        "url"    => snapshot_rel($camara_id),
        "abs"    => $abs,
    ];
}

/**
 * Lanza dofoto.py en segundo plano si el snapshot falta o es más antiguo que
 * $max_edad segundos. Máximo un refresco por cámara cada $max_edad s y `flock -n`
 * por cámara para no duplicar procesos sobre el mismo RTSP.
 *
 * No lanza excepciones: un fallo de ejecución no debe tumbar la vista.
 */
function snapshot_refrescar(int $camara_id, string $url_conexion, int $max_edad = 120): void
{
    if ($camara_id <= 0 || $url_conexion === "") {
        return;
    }
    if (!snapshot_asegurar_dir()) {
        error_log("[snapshots] directorio no escribible: " . snapshot_dir());
        return;
    }
    $abs = snapshot_abs($camara_id);
    if (is_file($abs) && (time() - filemtime($abs)) < $max_edad) {
        return;
    }
    if (!defined("RUTA_PYTHON")) {
        return;
    }
    $lock = snapshot_dir() . "/" . $camara_id . ".lock";
    $cmd = escapeshellarg(RUTA_PYTHON)
        . " " . escapeshellarg(rtrim(RUTA_PROYECTO, "/") . "/motor/dofoto.py")
        . " " . $camara_id
        . " " . escapeshellarg($url_conexion)
        . " " . escapeshellarg(RUTA_PROYECTO)
        . " " . snapshot_ancho();
    /* Los fallos de dofoto no deben quedar invisibles: se anexan a un log
       pequeño en el propio directorio (escribible). */
    $log = snapshot_dir() . "/dofoto.log";
    @exec("flock -n " . escapeshellarg($lock) . " " . $cmd . " >> " . escapeshellarg($log) . " 2>&1 &");
}
