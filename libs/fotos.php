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
require_once __DIR__ . "/fechas.php";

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
 * URL de la foto EXISTENTE más reciente de una persona (ver
 * `foto_persona_reciente_id`). "" si no hay ninguna.
 */
function foto_persona_reciente_url(int $persona_id, array $filtros = []): string
{
    $id = foto_persona_reciente_id($persona_id, $filtros);
    return $id > 0 ? "./caras_procesadas/" . $id . ".jpg" : "";
}

/**
 * id de la foto EXISTENTE más reciente de una persona, o 0.
 *
 * Ordena por el instante REAL de captura —`COALESCE(captured_at, estancia.fecha_ini)`
 * con desempate por id—, el mismo criterio que la galería de la ficha.
 *
 * `$filtros` (todos opcionales) acota qué fotos cuentan:
 *   - `local_id`  int  cámaras del local de la sesión
 *   - `camara_id` int  una sola cámara (0/ausente = todas)
 *   - `desde` / `hasta` "Y-m-d H:i:s" sobre el instante de captura
 *
 * Si con filtros no hay ninguna foto y `$respaldo` es true, se devuelve la más
 * reciente SIN cámara ni fechas, pero siempre acotada al mismo local (para no
 * enseñar en una fila la foto de otro local).
 */
function foto_persona_reciente_id(int $persona_id, array $filtros = [], bool $respaldo = true): int
{
    if ($persona_id <= 0) {
        return 0;
    }
    $id = foto_persona_reciente_id_filtrada($persona_id, $filtros);
    if ($id === 0 && $respaldo && $filtros) {
        $respaldo_filtros = [];
        if ((int)($filtros["local_id"] ?? 0) > 0) {
            $respaldo_filtros["local_id"] = (int)$filtros["local_id"];
        }
        $id = foto_persona_reciente_id_filtrada($persona_id, $respaldo_filtros);
    }
    return $id;
}

/**
 * Condición SQL (y sus parámetros) de las fotos candidatas de una persona:
 * persona, local, cámara y rango de captura. Función pura (sin BD) para poder
 * probarla; la usan `foto_persona_reciente_id_filtrada` y los tests.
 *
 * @return array{0: string, 1: array<int, int|string>}
 */
function foto_persona_reciente_where(int $persona_id, array $filtros): array
{
    $where = ["e.persona_id = ?"];
    $params = [$persona_id];
    if ((int)($filtros["local_id"] ?? 0) > 0) {
        $where[] = "c.local_id = ?";
        $params[] = (int)$filtros["local_id"];
    }
    if ((int)($filtros["camara_id"] ?? 0) > 0) {
        $where[] = "e.camara_id = ?";
        $params[] = (int)$filtros["camara_id"];
    }
    if ((string)($filtros["desde"] ?? "") !== "") {
        $where[] = "COALESCE(f.captured_at, e.fecha_ini) >= ?";
        $params[] = (string)$filtros["desde"];
    }
    if ((string)($filtros["hasta"] ?? "") !== "") {
        $where[] = "COALESCE(f.captured_at, e.fecha_ini) <= ?";
        $params[] = (string)$filtros["hasta"];
    }
    return [implode(" AND ", $where), $params];
}

/** Una pasada de `foto_persona_reciente_id` sin respaldo. */
function foto_persona_reciente_id_filtrada(int $persona_id, array $filtros): int
{
    [$where, $params] = foto_persona_reciente_where($persona_id, $filtros);
    $rows = DB::select(
        "SELECT f.id FROM fotos f
         JOIN estancias e ON e.id = f.estancia_id
         JOIN camaras c ON c.id = e.camara_id
         WHERE " . $where . "
         ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC",
        $params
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
 * Filtros de foto equivalentes a los del listado de visitantes (parámetros
 * `camara`, `desde` y `hasta` del datepicker).
 *
 * - Sin las claves `desde`/`hasta` (p. ej. desde la ficha, que no tiene esos
 *   campos) no hay límite de fechas: la más reciente de cualquier día.
 * - Clave presente pero vacía = el día de hoy completo, igual que el listado.
 */
function fotos_filtros_visitante(array $src, int $local_id): array
{
    $cam = trim((string)($src["camara"] ?? ""));
    $filtros = [
        "local_id"  => $local_id,
        "camara_id" => ($cam !== "" && $cam !== "-") ? (int)$cam : 0,
        "desde"     => null,
        "hasta"     => null,
    ];
    if (array_key_exists("desde", $src) || array_key_exists("hasta", $src)) {
        $d = trim((string)($src["desde"] ?? ""));
        $h = trim((string)($src["hasta"] ?? ""));
        // Los límites pueden llegar como fecha ya resuelta ("Y-m-d H:i:s", la
        // que el listado aplicó de verdad) o como texto del datepicker.
        $absoluta = static fn(string $v): bool => preg_match('/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/', $v) === 1;
        if ($absoluta($d) || $absoluta($h)) {
            $filtros["desde"] = $absoluta($d) ? $d : rango_a_sql($d, date("Y-m-d 00:00:00"));
            $filtros["hasta"] = $absoluta($h) ? $h : rango_a_sql($h, date("Y-m-d 23:59:59"));
        } else {
            [$desde, $hasta] = rango_fechas_a_sql($d, $h, date("Y-m-d 00:00:00"), date("Y-m-d 23:59:59"));
            $filtros["desde"] = $desde;
            $filtros["hasta"] = $hasta;
        }
    }
    return $filtros;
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
