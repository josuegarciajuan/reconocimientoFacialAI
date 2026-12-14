<?php

/*
 * libs/fotos.php — Rutas y existencia de las fotos del panel.
 *
 * Las fotos viven en `admin/caras_procesadas/<foto_id>.jpg` (datos runtime,
 * gitignored). Pueden faltar aunque exista la fila en `fotos` (p. ej. una
 * publicación fallida de una versión antigua del clasificador). Estas funciones
 * son la fuente única de verdad para no pintar <img> rotas en el panel.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/photo_images.php";

/**
 * Instante real de captura (`Y-m-d H:i:s`) deducido del nombre del fichero.
 *
 * Mismo formato que interpreta `clasificadorV2.php::extrae_datos()`:
 * `<cam>_<Y-m-d>_<H:M:S>_<segundos>_...jpg` (en pares unidos por `----` se
 * toma el primero). Devuelve null si el nombre no trae una fecha válida.
 */
function foto_captured_at_desde_nombre(string $nombre): ?string
{
    $base = basename($nombre);
    $base = str_replace([".jpg", ".avi"], "", $base);
    if (strpos($base, "----") !== false) {
        $partes = explode("----", $base);
        $base = ($partes[0] ?? "") !== "" ? $partes[0] : (string)($partes[1] ?? "");
    }
    $aux = explode("_", $base);
    if (count($aux) < 4) {
        return null;
    }
    $fecha = trim((string)$aux[1]);
    $hora = trim((string)explode(".", (string)$aux[2])[0]);
    $segs = trim((string)explode(".", (string)$aux[3])[0]);
    if ($fecha === "" || $hora === "" || !is_numeric($segs)) {
        return null;
    }
    $ts = strtotime($fecha . " " . $hora);
    if ($ts === false) {
        return null;
    }
    return date("Y-m-d H:i:s", $ts + (int)$segs);
}

/** Ruta absoluta del fichero de una foto publicada. */
function foto_path(int $foto_id): string
{
    return rtrim(RUTA_PROYECTO, "/") . "/admin/caras_procesadas/" . $foto_id . ".jpg";
}

/** ¿Existe el fichero de la foto en disco? */
function foto_existe(int $foto_id): bool
{
    return $foto_id > 0 && is_file(foto_path($foto_id));
}

/** URL relativa lista para <img> ("" si el fichero no existe). */
function foto_url(int $foto_id): string
{
    return foto_existe($foto_id) ? "./caras_procesadas/" . (int)$foto_id . ".jpg" : "";
}

/**
 * URL de la primera foto EXISTENTE de una persona.
 * Con $nueva=true devuelve la última existente (más reciente).
 */
function foto_persona_url(int $persona_id, bool $nueva = false): string
{
    if ($persona_id <= 0) {
        return "";
    }
    $id = foto_persona_primera_id($persona_id, $nueva);
    return $id > 0 ? "./caras_procesadas/" . $id . ".jpg" : "";
}

/** id de la primera (o última) foto EXISTENTE de una persona, o 0. */
function foto_persona_primera_id(int $persona_id, bool $nueva = false): int
{
    if ($persona_id <= 0) {
        return 0;
    }
    $orden = $nueva ? "DESC" : "ASC";
    $rows = DB::select(
        "SELECT f.id FROM fotos f JOIN estancias e ON e.id = f.estancia_id
         WHERE e.persona_id = ? ORDER BY f.id " . $orden,
        [$persona_id]
    );
    foreach ($rows as $r) {
        $id = (int)$r["id"];
        if (foto_existe($id)) {
            return $id;
        }
    }
    return 0;
}

/**
 * URL de la primera foto EXISTENTE de una estancia.
 * Con $nueva=true devuelve la última existente (más reciente).
 */
function foto_estancia_url(int $estancia_id, bool $nueva = false): string
{
    $id = foto_estancia_primera_id($estancia_id, $nueva);
    return $id > 0 ? "./caras_procesadas/" . $id . ".jpg" : "";
}

/** id de la primera (o última) foto EXISTENTE de una estancia, o 0. */
function foto_estancia_primera_id(int $estancia_id, bool $nueva = false): int
{
    if ($estancia_id <= 0) {
        return 0;
    }
    $orden = $nueva ? "DESC" : "ASC";
    $rows = DB::select("SELECT id FROM fotos WHERE estancia_id = ? ORDER BY id " . $orden, [$estancia_id]);
    foreach ($rows as $r) {
        $id = (int)$r["id"];
        if (foto_existe($id)) {
            return $id;
        }
    }
    return 0;
}
