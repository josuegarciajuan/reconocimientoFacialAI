<?php

declare(strict_types=1);

/*
 * libs/avistamientos.php — contrato del sidecar de avistamiento e ingesta (F4).
 *
 * El motor Python escribe, junto a cada JPEG publicado, un fichero
 * `<ruta_foto>.json` (sidecar) que describe el PASE completo. Este módulo:
 *   1. lee y sanea ese sidecar sin lanzar nunca (un sidecar corrupto no puede
 *      tumbar al clasificador);
 *   2. ingiere el avistamiento de forma IDEMPOTENTE por `clave`
 *      (generation + session_key): repetir la ingesta actualiza métricas, no
 *      duplica fotos ni historial;
 *   3. ofrece las operaciones de identidad sobre avistamientos
 *      (fusionar / separar / deshacer) con SQL siempre parametrizado.
 *
 * Principio de la spec 34: el avistamiento (pase) es la unidad que NUNCA se
 * pierde; la identidad es una asignación reversible encima. Nada de este
 * módulo borra personas: una fusión marca `personas.estado='fusionada'`.
 *
 * Requiere la migración `sql/2026-12-08-avistamientos.sql`.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/cruces_personas.php";
require_once __DIR__ . "/accesos.php";
require_once __DIR__ . "/rutas_sesiones.php";

/** Límites de longitud de las columnas que reciben strings del sidecar. */
const AVIST_MAX_CLAVE = 191;
const AVIST_MAX_EVENT = 191;
const AVIST_MAX_TRACK = 191;
const AVIST_MAX_CAMARA = 64;
const AVIST_MAX_POSE = 16;
const AVIST_MAX_METODO = 32;
const AVIST_MAX_PERSONA = 255;
const AVIST_MAX_EMBEDDING = 255;
const AVIST_MAX_FOTO = 255;

/** Estados válidos de un avistamiento (ENUM de la migración). */
const AVIST_ESTADOS = ["asignado", "tentativo", "sin_rostro"];

/**
 * V3/F8: estados de EVIDENCIA (independientes de los estados internos de
 * identificación y del ENUM legado `estado` de `avistamientos`).
 */
const AVIST_EVIDENCE_STATES = [
    "DETECTED",
    "CAPTURED_LOW_QUALITY",
    "CAPTURED_VALID",
    "PENDING_IMPROVEMENT",
    "PENDING_CONSENSUS",
    "CLASSIFIABLE",
    "IDENTIFIED",
    "UNIDENTIFIED",
    "REJECTED_NON_FACE",
];

/** Fuentes válidas de `asignaciones_historial` (ENUM de la migración). */
const AVIST_FUENTES = ["auto", "consolidacion", "qwen", "humano"];

/* ------------------------------------------------------------------------- */
/* Lectura y normalización del sidecar (funciones puras, testables sin BD)   */
/* ------------------------------------------------------------------------- */

/** Convierte un valor escalar en string recortado; cualquier otra cosa -> ''. */
function avist_str(mixed $valor, int $max): string
{
    if (is_string($valor) || is_int($valor) || is_float($valor)) {
        $texto = trim((string)$valor);
        return substr($texto, 0, $max);
    }
    return "";
}

/** Igual que avist_str pero devuelve null cuando no hay valor real. */
function avist_str_null(mixed $valor, int $max): ?string
{
    if ($valor === null) {
        return null;
    }
    $texto = avist_str($valor, $max);
    return $texto === "" ? null : $texto;
}

/** Número opcional: null si no es numérico y finito. */
function avist_float_null(mixed $valor): ?float
{
    if (!is_numeric($valor)) {
        return null;
    }
    $f = (float)$valor;
    return is_finite($f) ? $f : null;
}

/** Entero opcional (0 si no hay / no es numérico). */
function avist_int(mixed $valor): int
{
    if (!is_numeric($valor)) {
        return 0;
    }
    return max(0, (int)$valor);
}

/**
 * Caja normalizada [x1,y1,x2,y2] (0..1) a partir de un array del sidecar.
 * Devuelve null si no hay 4 números válidos con área positiva.
 */
function avist_bbox_norm(mixed $valor): ?array
{
    if (!is_array($valor) || count($valor) !== 4) {
        return null;
    }
    $out = [];
    foreach ($valor as $v) {
        if (!is_numeric($v)) {
            return null;
        }
        $out[] = (float)$v;
    }
    if (!($out[2] > $out[0] && $out[3] > $out[1])) {
        return null;
    }
    return $out;
}

/**
 * V3/F8: interpreta el estado de EVIDENCIA de un sidecar/registro, aceptando
 * los 9 estados nuevos o derivándolo de registros antiguos (sin campo nuevo).
 * Nunca lanza; un valor desconocido cae a la derivación legada.
 */
function avist_evidencia_estado(array $s): string
{
    $rawState = $s["evidence_state"] ?? ($s["estado_evidencia"] ?? null);
    if (is_string($rawState)) {
        $up = strtoupper(str_replace(["-", " "], "_", trim($rawState)));
        if (in_array($up, AVIST_EVIDENCE_STATES, true)) {
            return $up;
        }
    }
    $persona = avist_str_null($s["person"] ?? null, AVIST_MAX_PERSONA);
    $estado = avist_str($s["estado"] ?? "", 16);
    $reason = strtolower(avist_str($s["reason"] ?? "", AVIST_MAX_METODO));
    $verdict = strtolower(avist_str($s["verdict"] ?? "", AVIST_MAX_METODO));
    $side = avist_float_null($s["mejor_lado_px"] ?? null);

    if ($persona !== null || $estado === "asignado" || $estado === "tentativo"
        || in_array($verdict, ["match", "provisional", "reinforce", "late_new"], true)) {
        if ($persona !== null || in_array($verdict, ["match", "provisional", "reinforce", "late_new"], true)) {
            return "IDENTIFIED";
        }
    }
    $nonFace = ["low_det_score", "low_faceness", "sin_cara", "no_face",
                "non_face", "not_face", "false_positive", "falso_positivo"];
    if (in_array($reason, $nonFace, true) || $verdict === "rejected_non_face") {
        return "REJECTED_NON_FACE";
    }
    $blur = ["low_sharpness", "blurred_pending_improvement", "blur", "blurred",
             "low_blur", "desenfoque", "low_faceness_pending_improvement"];
    if (in_array($reason, $blur, true)) {
        return ($side !== null && $side > 0 && $side < 16)
            ? "CAPTURED_LOW_QUALITY" : "PENDING_IMPROVEMENT";
    }
    if ($reason === "small_face" || strpos($reason, "birth_") === 0) {
        if ($side !== null && $side < 16) {
            return "CAPTURED_LOW_QUALITY";
        }
        if ($side !== null && $side < 24) {
            return "PENDING_IMPROVEMENT";
        }
        if ($side !== null && $side < 40) {
            return "PENDING_CONSENSUS";
        }
        return "UNIDENTIFIED";
    }
    $pend = ["accumulating", "candidate_pending", "gray_pending", "profile_known",
             "profile_cascade", "pose_calib_low", "birth_pending", "small_face_existing",
             "reinforce_skipped"];
    if (in_array($reason, $pend, true) || strpos($reason, "accumulating:") === 0) {
        if ($side !== null && $side > 0 && $side < 24) {
            return "PENDING_IMPROVEMENT";
        }
        return "PENDING_CONSENSUS";
    }
    if (in_array($reason, ["no_evidence", "expired"], true)) {
        return "UNIDENTIFIED";
    }
    if ($estado === "sin_rostro") {
        return "UNIDENTIFIED";
    }
    return $persona !== null ? "IDENTIFIED" : "UNIDENTIFIED";
}

/**
 * Normaliza y sanea el array del sidecar.
 *
 * Devuelve null si no es utilizable (sin `clave` ni `generation`+`session_key`).
 * Reglas:
 *  - los strings se recortan al límite de su columna;
 *  - si falta `estado`, se deduce: con persona -> asignado, sin persona ->
 *    sin_rostro (nunca se inventa una persona);
 *  - `tentativa` y `second_person` se conservan para que la ingesta decida
 *    persona tentativa / posible_duplicado_de;
 *  - V3/F8: `evidence_state` (9 estados) se conserva o deriva de registros
 *    antiguos; es independiente del `estado` legado.
 */
function avist_normalizar_sidecar(array $raw): ?array
{
    $clave = avist_str($raw["clave"] ?? "", AVIST_MAX_CLAVE);
    $generation = avist_str($raw["generation"] ?? "", AVIST_MAX_CLAVE);
    $sessionKey = avist_str($raw["session_key"] ?? "", AVIST_MAX_CLAVE);
    if ($clave === "" && ($generation === "" || $sessionKey === "")) {
        return null;
    }

    $persona = avist_str_null($raw["person"] ?? null, AVIST_MAX_PERSONA);
    $estado = avist_str($raw["estado"] ?? "", 16);
    if (!in_array($estado, AVIST_ESTADOS, true)) {
        $estado = $persona === null ? "sin_rostro" : "asignado";
    }
    // Coherencia: `sin_rostro` no puede llevar persona, y una persona no puede
    // quedar marcada como pase sin rostro.
    if ($estado === "sin_rostro") {
        $persona = null;
    } elseif ($persona === null) {
        $estado = "sin_rostro";
    }

    $out = [
        "clave" => $clave,
        "generation" => $generation,
        "session_key" => $sessionKey,
        "track_key" => avist_str_null($raw["track_key"] ?? null, AVIST_MAX_TRACK),
        "event_id" => avist_str_null($raw["event_id"] ?? null, AVIST_MAX_EVENT),
        "local_id" => avist_int($raw["local_id"] ?? 1),
        "camera_id" => avist_str($raw["camera_id"] ?? "", AVIST_MAX_CAMARA),
        "ts_ini" => avist_float_null($raw["ts_ini"] ?? null),
        "ts_fin" => avist_float_null($raw["ts_fin"] ?? null),
        "n_frames" => avist_int($raw["n_frames"] ?? 0),
        "n_caras" => avist_int($raw["n_caras"] ?? 0),
        "mejor_lado_px" => avist_float_null($raw["mejor_lado_px"] ?? null),
        "mejor_nitidez" => avist_float_null($raw["mejor_nitidez"] ?? null),
        "mejor_faceness" => avist_float_null($raw["mejor_faceness"] ?? null),
        "pose_mejor" => avist_str_null($raw["pose_mejor"] ?? null, AVIST_MAX_POSE),
        "calidad" => avist_float_null($raw["calidad"] ?? null),
        "estado" => $estado,
        "person" => $persona,
        "verdict" => avist_str_null($raw["verdict"] ?? null, AVIST_MAX_METODO),
        "reason" => avist_str_null($raw["reason"] ?? null, AVIST_MAX_METODO),
        "score" => avist_float_null($raw["score"] ?? null),
        "second" => avist_float_null($raw["second"] ?? null),
        "second_person" => avist_str_null($raw["second_person"] ?? null, AVIST_MAX_PERSONA),
        "tentativa" => (bool)($raw["tentativa"] ?? false),
        "embedding_ref" => avist_str_null($raw["embedding_ref"] ?? null, AVIST_MAX_EMBEDDING),
        "foto_id" => avist_str_null($raw["foto_id"] ?? null, AVIST_MAX_FOTO),
        "ts" => avist_float_null($raw["ts"] ?? null),
        // Evidencia espacial para asociar el cruce al cuerpo correcto.
        "capture_ts" => avist_float_null($raw["capture_ts"] ?? null),
        "frame_idx" => isset($raw["frame_idx"]) && is_numeric($raw["frame_idx"])
            ? (int)$raw["frame_idx"] : null,
        "body_track_key" => avist_str_null($raw["body_track_key"] ?? null, AVIST_MAX_TRACK),
        "face_bbox" => avist_bbox_norm($raw["face_bbox"] ?? null),
        "body_bbox" => avist_bbox_norm($raw["body_bbox"] ?? null),
        // V3/F8: estado de evidencia y trazabilidad de conservación.
        "evidence_state" => null,
        "evidence_reason" => avist_str_null($raw["evidence_reason"] ?? null, AVIST_MAX_METODO),
        "evidence_role" => avist_str_null($raw["evidence_role"] ?? null, 16),
        "evidence_original_ref" => avist_str_null($raw["evidence_original_ref"] ?? null, AVIST_MAX_FOTO),
        "evidence_track_key" => avist_str_null($raw["evidence_track_key"] ?? null, AVIST_MAX_TRACK),
        "size_treatment" => avist_str_null($raw["size_treatment"] ?? null, 24),
    ];
    $out["evidence_state"] = avist_evidencia_estado(array_merge($raw, $out));
    return $out;
}

/**
 * Archiva `<ruta_foto>.json` cuando la ingesta ya lo ha persistido en
 * `avistamientos` (spec 41). Evita dejar huérfanos en `motor/caras/` sin
 * perder la trazabilidad: se guarda en `motor/avist_sidecar/<local>/`.
 *
 * Best-effort: cualquier fallo se ignora (nunca debe romper la ingesta).
 */
function avist_archivar_sidecar(string $ruta_foto, string $local_id, string $foto_id): void
{
    $origen = $ruta_foto . ".json";
    if (!is_file($origen) || $foto_id === "") {
        return;
    }
    $dir = rtrim(RUTA_PROYECTO, "/") . "/motor/avist_sidecar/" . preg_replace('/[^0-9A-Za-z_-]/', '', $local_id);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return;
    }
    @rename($origen, $dir . "/" . preg_replace('/[^0-9A-Za-z_-]/', '', $foto_id) . ".json");
}

/**
 * Lee `<ruta_foto>.json`. Devuelve null si no existe, no se puede leer o es
 * inválido. NUNCA lanza (ni siquiera con JSON corrupto o permisos raros).
 */
function avist_leer_sidecar(string $ruta_foto): ?array
{
    $ruta = $ruta_foto . ".json";
    if (!is_file($ruta)) {
        return null;
    }
    $raw = @file_get_contents($ruta);
    if ($raw === false || trim($raw) === "") {
        return null;
    }
    try {
        $datos = json_decode($raw, true, 64, JSON_THROW_ON_ERROR);
    } catch (Throwable $e) {
        return null;
    }
    if (!is_array($datos)) {
        return null;
    }
    return avist_normalizar_sidecar($datos);
}

/**
 * Clave de idempotencia: `clave` del sidecar o, si falta,
 * `generation:session_key`. Devuelve '' si no hay nada utilizable.
 */
function avist_clave(array $s): string
{
    $clave = avist_str($s["clave"] ?? "", AVIST_MAX_CLAVE);
    if ($clave !== "") {
        return $clave;
    }
    $generation = avist_str($s["generation"] ?? "", AVIST_MAX_CLAVE);
    $sessionKey = avist_str($s["session_key"] ?? "", AVIST_MAX_CLAVE);
    if ($generation !== "" && $sessionKey !== "") {
        return substr($generation . ":" . $sessionKey, 0, AVIST_MAX_CLAVE);
    }
    return $sessionKey;
}

/**
 * Plan puro de ingesta (sin BD): qué persona/estancia corresponde.
 * Se separa de `avist_ingestar` para poder probar el mapeo del contrato
 * (sin_rostro, tentativa, posible duplicado) sin MySQL.
 */
function avist_plan(array $s): array
{
    $persona = avist_str_null($s["person"] ?? null, AVIST_MAX_PERSONA);
    $sinRostro = $persona === null || (($s["estado"] ?? "") === "sin_rostro");
    $tentativa = (bool)($s["tentativa"] ?? false);
    $second = avist_str_null($s["second_person"] ?? null, AVIST_MAX_PERSONA);

    $estado = "asignado";
    if ($sinRostro) {
        $estado = "sin_rostro";
    } elseif ($tentativa || ($s["estado"] ?? "") === "tentativo") {
        $estado = "tentativo";
    }

    return [
        "sin_rostro" => $sinRostro,
        "crear_estancia" => !$sinRostro,
        "persona_cod" => $sinRostro ? null : $persona,
        "persona_estado" => $tentativa ? "tentativa" : "confirmada",
        "posible_duplicado_cod" => ($tentativa && $second !== null) ? $second : null,
        "estado_avistamiento" => $estado,
        // V3/F8: estado de evidencia independiente del estado legado.
        "evidence_state" => avist_evidencia_estado($s),
    ];
}

/**
 * Elige la foto portada de una estancia a partir de filas de `fotos`.
 * Criterio: mayor `original_sharpness`; a igualdad (o si no existe),
 * `quality_label` usable > limited > insufficient; y si no hay métricas, la
 * más reciente (created/id). Puro: no toca BD.
 *
 * @param array<int, array<string, mixed>> $fotos
 */
function avist_foto_clave_calidad(array $foto): array
{
    $ranking = ["usable" => 3, "limited" => 2, "insufficient" => 1];
    $sharp = avist_float_null($foto["original_sharpness"] ?? null);
    $label = avist_str($foto["quality_label"] ?? "", 16);
    return [
        $sharp !== null ? 1 : 0,
        $sharp ?? 0.0,
        $ranking[$label] ?? 0,
        (string)($foto["created"] ?? ""),
        (int)($foto["id"] ?? 0),
    ];
}

function avist_elegir_portada(array $fotos): ?int
{
    $mejor = null;
    $mejorClave = null;
    foreach ($fotos as $foto) {
        $id = (int)($foto["id"] ?? 0);
        if ($id <= 0) {
            continue;
        }
        $clave = avist_foto_clave_calidad($foto);
        if ($mejorClave === null || $clave > $mejorClave) {
            $mejorClave = $clave;
            $mejor = $id;
        }
    }
    return $mejor;
}

/** Ordena fotos de peor a mejor calidad (misma clave que la portada). */
function avist_fotos_de_peor_a_mejor(array $fotos): array
{
    usort($fotos, static function ($a, $b) {
        return avist_foto_clave_calidad($a) <=> avist_foto_clave_calidad($b);
    });
    return $fotos;
}

/**
 * Tope de fotos por estancia (2026-12-21, `CONFIG_MAX_FOTOS_ESTANCIA`).
 *
 * Una persona sentada todo el día en su puesto sumaba cientos de fotos de la
 * MISMA estancia. Al superar el tope se borran las peor valoradas de ESA
 * estancia (sharpness/quality_label, igual que la portada). Nunca se borra la
 * foto usada como avatar de una persona. `$max <= 0` desactiva el tope.
 * Devuelve cuántas fotos se borraron.
 */
function avist_cuota_fotos(int $estancia_id, ?int $max = null): int
{
    if ($estancia_id <= 0) {
        return 0;
    }
    if ($max === null) {
        $max = defined("CONFIG_MAX_FOTOS_ESTANCIA") ? (int)CONFIG_MAX_FOTOS_ESTANCIA : 0;
    }
    if ($max <= 0) {
        return 0;
    }
    $fotos = DB::select(
        "SELECT id, original_sharpness, quality_label, created FROM fotos WHERE estancia_id = ?",
        [$estancia_id]
    );
    $sobran = count($fotos) - $max;
    if ($sobran <= 0) {
        return 0;
    }
    $borradas = 0;
    foreach (avist_fotos_de_peor_a_mejor($fotos) as $foto) {
        if ($borradas >= $sobran) {
            break;
        }
        $id = (int)($foto["id"] ?? 0);
        if ($id <= 0) {
            continue;
        }
        // Nunca se borra la foto usada como avatar de una persona.
        $avatar = DB::selectOne("SELECT 1 FROM personas_avatar WHERE foto_id = ? LIMIT 1", [$id]);
        if ($avatar) {
            continue;
        }
        DB::execute("DELETE FROM fotos WHERE id = ?", [$id]);
        if (function_exists("ruta_foto_publicada")) {
            $ruta = ruta_foto_publicada($id);
            if (is_file($ruta)) {
                @unlink($ruta);
            }
        }
        if (function_exists("foto_original_path")) {
            $orig = foto_original_path($id);
            if (is_file($orig)) {
                @unlink($orig);
            }
            if (is_file($orig . ".json")) {
                @unlink($orig . ".json");
            }
        }
        $borradas++;
    }
    if ($borradas > 0) {
        avist_recalcular_portada($estancia_id);
    }
    return $borradas;
}

/* ------------------------------------------------------------------------- */
/* Helpers internos de BD                                                     */
/* ------------------------------------------------------------------------- */

/** Marca `es_portada=1` solo en la mejor foto de la estancia; 0 en el resto. */
function avist_recalcular_portada(int $estancia_id): void
{
    if ($estancia_id <= 0) {
        return;
    }
    $fotos = DB::select(
        "SELECT id, original_sharpness, quality_label, created FROM fotos WHERE estancia_id = ?",
        [$estancia_id]
    );
    $portada = avist_elegir_portada($fotos);
    if ($portada === null) {
        return;
    }
    DB::execute(
        "UPDATE fotos SET es_portada = IF(id = ?, 1, 0) WHERE estancia_id = ?",
        [$portada, $estancia_id]
    );
}

/** id de persona por cod_interno, o null. */
function avist_persona_por_codigo(?string $cod): ?int
{
    if ($cod === null || $cod === "") {
        return null;
    }
    $fila = DB::selectOne("SELECT id FROM personas WHERE cod_interno = ? LIMIT 1", [$cod]);
    return $fila ? (int)$fila["id"] : null;
}

/** Fuente de historial válida (ENUM), 'auto' por defecto. */
function avist_fuente(string $fuente): string
{
    return in_array($fuente, AVIST_FUENTES, true) ? $fuente : "auto";
}

/** Epoch (segundos, admite float) -> DATETIME(3) o null. */
function avist_dt(?float $epoch): ?string
{
    if ($epoch === null || !is_finite($epoch) || $epoch <= 0) {
        return null;
    }
    $segundos = (int)floor($epoch);
    $ms = (int)round(($epoch - $segundos) * 1000);
    if ($ms >= 1000) {
        $segundos++;
        $ms -= 1000;
    }
    return date("Y-m-d H:i:s", $segundos) . sprintf(".%03d", $ms);
}

/** DATETIME(3) de "ahora". */
function avist_ahora(): string
{
    $micro = microtime(true);
    return avist_dt($micro) ?? date("Y-m-d H:i:s");
}

/** Identificador de correlación derivado del nombre del fichero (legacy). */
function avist_identificador_de_nombre(string $nombre): string
{
    $kk = explode("_", $nombre);
    return substr(str_replace(".jpg", "", (string)$kk[count($kk) - 1]), 0, 255);
}

/** Crea una persona nueva con estado tentativa/confirmada. */
function avist_persona_crear(string $local_id, string $cod, array $plan): int
{
    $duplicado = null;
    if ($plan["posible_duplicado_cod"] !== null) {
        $duplicado = avist_persona_por_codigo((string)$plan["posible_duplicado_cod"]);
    }
    $confirmadaEn = $plan["persona_estado"] === "confirmada" ? avist_ahora() : null;
    return DB::insert(
        "INSERT INTO personas (local_id, cod_interno, nombre, estado, posible_duplicado_de, confirmada_en)
         VALUES (?, ?, '', ?, ?, ?)",
        [$local_id, $cod, $plan["persona_estado"], $duplicado, $confirmadaEn]
    );
}

/**
 * Reutiliza la estancia abierta (persona + cámara + ventana de
 * CONFIG_UMBRAL_ESTANCIA) como el clasificador clásico, o crea una nueva.
 * Guarda siempre el avistamiento que la originó.
 */
function avist_estancia_para(
    int $persona_id,
    string $camara_id,
    string $fecha_ini,
    string $fecha_fin,
    int $avistamiento_id,
    string $local_id
): int {
    $fecha_ultima = date(
        "Y-m-d H:i:s",
        strtotime("-" . (int)CONFIG_UMBRAL_ESTANCIA . " second", strtotime($fecha_ini))
    );
    // 2026-12-21: solape con la ventana [fecha_ini - umbral, fecha_fin + umbral]
    // en vez de exigir `fecha_fin <= fecha_ini` (ver clasificadorV2.php).
    $fecha_tope = date(
        "Y-m-d H:i:s",
        strtotime("+" . (int)CONFIG_UMBRAL_ESTANCIA . " second", strtotime($fecha_fin))
    );
    $est = DB::selectOne(
        "SELECT id FROM estancias
         WHERE persona_id = ? AND camara_id = ?
           AND fecha_ini <= ? AND fecha_fin >= ?
         ORDER BY fecha_fin DESC, id DESC LIMIT 1",
        [$persona_id, $camara_id, $fecha_tope, $fecha_ultima]
    );
    if ($est) {
        DB::execute(
            "UPDATE estancias
             SET fecha_ini = LEAST(fecha_ini, ?),
                 fecha_fin = GREATEST(fecha_fin, ?),
                 avistamiento_id = COALESCE(avistamiento_id, ?)
             WHERE id = ?",
            [$fecha_ini, $fecha_fin, $avistamiento_id, $est["id"]]
        );
        rutas_marcar_recalculo((int)$local_id, $persona_id, null, "estancia_ampliada");
        return (int)$est["id"];
    }
    $estancia_id = DB::insert(
        "INSERT INTO estancias (persona_id, camara_id, fecha_ini, fecha_fin, avistamiento_id)
         VALUES (?, ?, ?, ?, ?)",
        [$persona_id, $camara_id, $fecha_ini, $fecha_fin, $avistamiento_id]
    );
    if ($camara_id !== "0") {
        accesos_hook_estancia_nueva($camara_id, $local_id);
    }
    rutas_marcar_recalculo((int)$local_id, $persona_id, null, "estancia_nueva");
    return $estancia_id;
}

/**
 * Inserta o actualiza el avistamiento por `clave`. Devuelve
 * [id, persona_antes|nul]. La actualización usa GREATEST/MAX para no perder las
 * mejores métricas de refuerzos posteriores.
 *
 * @return array{0:int,1:?int}
 */
function avist_upsert(
    array $s,
    string $clave,
    string $local_id,
    string $camara_id,
    ?int $persona_id,
    ?int $segunda_persona_id,
    string $estado,
    string $fecha_ini,
    string $fecha_fin
): array {
    $existente = DB::selectOne(
        "SELECT id, persona_id FROM avistamientos WHERE clave = ? LIMIT 1",
        [$clave]
    );
    $metodo = avist_str_null($s["verdict"] ?? null, AVIST_MAX_METODO)
        ?? avist_str_null($s["reason"] ?? null, AVIST_MAX_METODO);
    if ($metodo === null && $estado === "tentativo") {
        $metodo = "tentative";
    }
    $decidido = $persona_id !== null ? avist_ahora() : null;

    if ($existente) {
        $id = (int)$existente["id"];
        $antes = $existente["persona_id"] !== null ? (int)$existente["persona_id"] : null;
        DB::execute(
            "UPDATE avistamientos SET
                event_id = COALESCE(event_id, ?),
                track_key = COALESCE(track_key, ?),
                ts_ini = CASE WHEN ts_ini IS NULL OR ts_ini > ? THEN ? ELSE ts_ini END,
                ts_fin = CASE WHEN ts_fin IS NULL OR ts_fin < ? THEN ? ELSE ts_fin END,
                n_frames = GREATEST(n_frames, ?),
                n_caras = GREATEST(n_caras, ?),
                mejor_lado_px = GREATEST(COALESCE(mejor_lado_px, 0), COALESCE(?, 0)),
                mejor_nitidez = GREATEST(COALESCE(mejor_nitidez, 0), COALESCE(?, 0)),
                mejor_faceness = GREATEST(COALESCE(mejor_faceness, 0), COALESCE(?, 0)),
                pose_mejor = COALESCE(pose_mejor, ?),
                calidad = GREATEST(COALESCE(calidad, 0), COALESCE(?, 0)),
                estado = CASE WHEN persona_id IS NULL AND ? IS NOT NULL THEN ? ELSE estado END,
                persona_id = COALESCE(persona_id, ?),
                confianza = GREATEST(COALESCE(confianza, 0), COALESCE(?, 0)),
                metodo = COALESCE(metodo, ?),
                segunda_persona_id = COALESCE(segunda_persona_id, ?),
                segundo_score = GREATEST(COALESCE(segundo_score, 0), COALESCE(?, 0)),
                embedding_ref = COALESCE(embedding_ref, ?)
             WHERE id = ?",
            [
                $s["event_id"] ?? null,
                $s["track_key"] ?? null,
                $fecha_ini, $fecha_ini,
                $fecha_fin, $fecha_fin,
                (int)($s["n_frames"] ?? 0),
                (int)($s["n_caras"] ?? 0),
                $s["mejor_lado_px"] ?? null,
                $s["mejor_nitidez"] ?? null,
                $s["mejor_faceness"] ?? null,
                $s["pose_mejor"] ?? null,
                $s["calidad"] ?? null,
                $persona_id, $estado,
                $persona_id,
                $s["score"] ?? null,
                $metodo,
                $segunda_persona_id,
                $s["second"] ?? null,
                $s["embedding_ref"] ?? null,
                $id,
            ]
        );
        return [$id, $antes];
    }

    $id = DB::insert(
        "INSERT INTO avistamientos
            (local_id, camara_id, clave, event_id, track_key, ts_ini, ts_fin,
             n_frames, n_caras, mejor_lado_px, mejor_nitidez, mejor_faceness,
             pose_mejor, calidad, estado, persona_id, confianza, metodo,
             segunda_persona_id, segundo_score, embedding_ref, decidido_en)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            $local_id, $camara_id, $clave, $s["event_id"] ?? null, $s["track_key"] ?? null,
            $fecha_ini, $fecha_fin,
            (int)($s["n_frames"] ?? 0), (int)($s["n_caras"] ?? 0),
            $s["mejor_lado_px"] ?? null, $s["mejor_nitidez"] ?? null,
            $s["mejor_faceness"] ?? null, $s["pose_mejor"] ?? null,
            $s["calidad"] ?? null, $estado, $persona_id, $s["score"] ?? null,
            $metodo, $segunda_persona_id, $s["second"] ?? null,
            $s["embedding_ref"] ?? null, $decidido,
        ]
    );
    return [$id, null];
}

/* ------------------------------------------------------------------------- */
/* Ingesta                                                                   */
/* ------------------------------------------------------------------------- */

/**
 * Ingesta idempotente del sidecar.
 *
 * Devuelve `avistamientos.id` o null si el sidecar no es utilizable.
 * - Idempotente por `clave`: un refuerzo actualiza métricas y no duplica filas.
 * - `sin_rostro` -> avistamiento sin persona; la foto va con `estancia_id=0`.
 * - Persona inexistente -> se crea (tentativa/confirmada y posible duplicado).
 * - La publicación del JPEG y la ingesta de `original_*`/audit son del llamador;
 *   aquí solo se inserta la fila de `fotos` y se recalcula la portada.
 *
 * `$foto_id` (salida) recibe el id de la fila `fotos` para que el llamador
 * publique el fichero con el nombre correcto.
 */
function avist_ingestar(
    array $s,
    string $ruta_foto,
    string $local_id,
    string $camara_id,
    ?int &$foto_id = null
): ?int {
    $foto_id = null;
    $s = avist_normalizar_sidecar($s);
    if ($s === null) {
        return null;
    }
    $clave = avist_clave($s);
    if ($clave === "") {
        return null;
    }
    $plan = avist_plan($s);
    $camara = avist_str($camara_id !== "" ? $camara_id : (string)($s["camera_id"] ?? ""), AVIST_MAX_CAMARA);
    if ($camara === "") {
        return null;
    }
    $local = avist_str($local_id !== "" ? $local_id : (string)($s["local_id"] ?? "1"), 255);

    $inicio = avist_dt($s["ts_ini"] ?? null) ?? avist_dt($s["ts_fin"] ?? null) ?? avist_ahora();
    $fin = avist_dt($s["ts_fin"] ?? null) ?? $inicio;

    $propiaTx = !DB::inTransaction();
    if ($propiaTx) {
        DB::beginTransaction();
    }
    try {
        $persona_id = null;
        if (!$plan["sin_rostro"]) {
            $persona_id = avist_persona_por_codigo($plan["persona_cod"]);
            if ($persona_id === null) {
                $persona_id = avist_persona_crear($local, (string)$plan["persona_cod"], $plan);
            }
        }
        $segunda_id = $s["second_person"] !== null
            ? avist_persona_por_codigo((string)$s["second_person"])
            : null;

        [$avist_id, $persona_antes] = avist_upsert(
            $s, $clave, $local, $camara, $persona_id, $segunda_id,
            $plan["estado_avistamiento"], $inicio, $fin
        );

        $estancia_id = 0;
        if ($persona_id !== null && $plan["crear_estancia"]) {
            $estancia_id = avist_estancia_para(
                $persona_id, $camara, $inicio, $fin, $avist_id, $local
            );
        }

        // Historial SOLO al fijar por primera vez la persona (no en refuerzos).
        if ($persona_id !== null && $persona_antes === null) {
            DB::insert(
                "INSERT INTO asignaciones_historial
                    (avistamiento_id, persona_antes, persona_despues, fuente, score, detalle)
                 VALUES (?, ?, ?, 'auto', ?, ?)",
                [$avist_id, null, $persona_id, $s["score"] ?? null, json_encode(["op" => "auto"])]
            );
        }

        $nombre = basename($ruta_foto);
        $identificador = avist_str($s["foto_id"] ?? "", 255);
        if ($identificador === "") {
            $identificador = avist_identificador_de_nombre($nombre);
        }
        // Instante real de captura del sidecar (la ficha ordena por captured_at).
        $captured_at = avist_dt($s["capture_ts"] ?? null)
            ?? avist_dt($s["ts"] ?? null)
            ?? $inicio;
        $foto = DB::selectOne(
            "SELECT id FROM fotos
             WHERE avistamiento_id = ?
               AND (nombre_real_antesconversion = ? OR identificador_unico = ?)
             ORDER BY id ASC LIMIT 1",
            [$avist_id, $nombre, $identificador]
        );
        if ($foto) {
            $foto_id = (int)$foto["id"];
            DB::execute(
                "UPDATE fotos SET captured_at = COALESCE(captured_at, ?) WHERE id = ?",
                [$captured_at, $foto_id]
            );
        } else {
            $foto_id = DB::insert(
                "INSERT INTO fotos (estancia_id, avistamiento_id, nombre_real_antesconversion, identificador_unico, captured_at)
                 VALUES (?, ?, ?, ?, ?)",
                [$estancia_id, $avist_id, $nombre, $identificador, $captured_at]
            );
        }
        if ($estancia_id > 0) {
            avist_recalcular_portada($estancia_id);
            // 2026-12-21: tope de fotos por estancia (conserva las mejores).
            avist_cuota_fotos($estancia_id);
        }

        // Evidencia espacial del pase (para asociar cruces al cuerpo correcto).
        // Best-effort: si la migración aún no está aplicada, la ingesta sigue.
        try {
            cruces_guardar_observacion($avist_id, $camara, $s);
        } catch (Throwable $e) {
            // sin observación espacial: el cruce quedará sin identificar
        }

        if ($propiaTx) {
            DB::commit();
        }

        // Reconciliación puntual: esta observación puede resolver cruces
        // recientes pendientes de la misma cámara. Nunca rompe la ingesta.
        $epoch = null;
        if (isset($s["capture_ts"]) && is_numeric($s["capture_ts"])) {
            $epoch = (float)$s["capture_ts"];
        } elseif (isset($s["ts"]) && is_numeric($s["ts"])) {
            $epoch = (float)$s["ts"];
        }
        if ($epoch !== null) {
            try {
                cruces_reconciliar_cercanos((int)$local, $camara, $epoch);
            } catch (Throwable $e) {
                // la reconciliación periódica (vinculador) lo reintentará
            }
        }
        return $avist_id;
    } catch (Throwable $e) {
        if ($propiaTx && DB::inTransaction()) {
            DB::rollBack();
        }
        throw $e;
    }
}

/* ------------------------------------------------------------------------- */
/* Operaciones de identidad (fusionar / separar / deshacer / estado)         */
/* ------------------------------------------------------------------------- */

/** Estado actual de una persona ('tentativa'|'confirmada'|'fusionada') o null. */
function avist_persona_estado(int $persona_id): ?string
{
    if ($persona_id <= 0) {
        return null;
    }
    $fila = DB::selectOne("SELECT estado FROM personas WHERE id = ? LIMIT 1", [$persona_id]);
    return $fila ? (string)$fila["estado"] : null;
}

/**
 * Fusiona `$src` en `$dst` sin borrar nada:
 *  - mueve avistamientos y estancias (y sus fotos, colgadas de la estancia);
 *  - escribe historial por avistamiento;
 *  - marca `src.estado='fusionada'` y `src.fusionada_en=dst`;
 *  - traslada las restricciones de identidad de `src` a `dst`.
 */
function avist_fusionar(int $src, int $dst, string $fuente, ?float $score): bool
{
    if ($src <= 0 || $dst <= 0 || $src === $dst) {
        return false;
    }
    $fuente = avist_fuente($fuente);
    $propiaTx = !DB::inTransaction();
    try {
        if ($propiaTx) {
            DB::beginTransaction();
        }
        $origen = DB::selectOne("SELECT id, estado FROM personas WHERE id = ?", [$src]);
        $destino = DB::selectOne("SELECT id FROM personas WHERE id = ?", [$dst]);
        if (!$origen || !$destino || (string)$origen["estado"] === "fusionada") {
            if ($propiaTx) {
                DB::rollBack();
            }
            return false;
        }

        $avistamientos = DB::select("SELECT id FROM avistamientos WHERE persona_id = ?", [$src]);
        $ids = array_map(static fn(array $r): int => (int)$r["id"], $avistamientos);

        // Un avistamiento tentativo bajo la persona absorbida pasa a asignado
        // (la identidad ya está decidida); misma semántica que identity_db.py.
        DB::execute(
            "UPDATE avistamientos
             SET persona_id = ?,
                 estado = CASE WHEN estado = 'tentativo' THEN 'asignado' ELSE estado END
             WHERE persona_id = ?",
            [$dst, $src]
        );
        DB::execute("UPDATE estancias SET persona_id = ? WHERE persona_id = ?", [$dst, $src]);
        // Índice de rutas: la persona origen pierde estancias y el destino las gana.
        rutas_marcar_recalculo_persona($src, null, "fusion_origen");
        rutas_marcar_recalculo_persona($dst, null, "fusion_destino");
        DB::execute(
            "UPDATE IGNORE restricciones_identidad SET a_id = ? WHERE a_tipo = 'persona' AND a_id = ?",
            [$dst, $src]
        );
        DB::execute(
            "UPDATE IGNORE restricciones_identidad SET b_id = ? WHERE b_tipo = 'persona' AND b_id = ?",
            [$dst, $src]
        );
        // Un veto de la persona consigo misma no tiene sentido (lo crea la
        // propia fusión al converger ambos extremos en `dst`).
        DB::execute(
            "DELETE FROM restricciones_identidad
             WHERE a_tipo = 'persona' AND b_tipo = 'persona' AND a_id = b_id"
        );
        DB::execute(
            "UPDATE personas SET estado = 'fusionada', fusionada_en = ? WHERE id = ?",
            [$dst, $src]
        );
        // El destino hereda lo que quedara tentativo si la fusión la decide la
        // consolidación (misma semántica que identity_db.py).
        if ($fuente === "consolidacion") {
            DB::execute(
                "UPDATE personas SET estado = 'confirmada', confirmada_en = ?
                 WHERE id = ? AND estado = 'tentativa'",
                [avist_ahora(), $dst]
            );
        }

        foreach ($ids as $avist_id) {
            DB::insert(
                "INSERT INTO asignaciones_historial
                    (avistamiento_id, persona_antes, persona_despues, fuente, score, detalle)
                 VALUES (?, ?, ?, ?, ?, ?)",
                [$avist_id, $src, $dst, $fuente, $score,
                 json_encode(["op" => "fusionar", "src" => $src, "dst" => $dst])]
            );
        }
        if ($ids === []) {
            // Persona sin avistamientos (legacy): deja igualmente el rastro.
            DB::insert(
                "INSERT INTO asignaciones_historial
                    (avistamiento_id, persona_antes, persona_despues, fuente, score, detalle)
                 VALUES (NULL, ?, ?, ?, ?, ?)",
                [$src, $dst, $fuente, $score,
                 json_encode(["op" => "fusionar", "src" => $src, "dst" => $dst])]
            );
        }

        if ($propiaTx) {
            DB::commit();
        }
        return true;
    } catch (Throwable $e) {
        if ($propiaTx && DB::inTransaction()) {
            DB::rollBack();
        }
        error_log("[avistamientos] fusionar {$src}->{$dst} falló: " . $e->getMessage());
        return false;
    }
}

/**
 * Separa los avistamientos indicados de `$persona` en una persona nueva
 * (`confirmada`), con historial y restricción `nunca_unir` dura entre ambas.
 * Devuelve el id de la persona nueva o null.
 */
function avist_separar(int $persona, array $avistamiento_ids, string $fuente): ?int
{
    $ids = array_values(array_filter(
        array_unique(array_map("intval", $avistamiento_ids)),
        static fn(int $v): bool => $v > 0
    ));
    if ($persona <= 0 || $ids === []) {
        return null;
    }
    $fuente = avist_fuente($fuente);
    $propiaTx = !DB::inTransaction();
    try {
        if ($propiaTx) {
            DB::beginTransaction();
        }
        $origen = DB::selectOne(
            "SELECT id, local_id FROM personas WHERE id = ? AND estado <> 'fusionada'",
            [$persona]
        );
        if (!$origen) {
            if ($propiaTx) {
                DB::rollBack();
            }
            return null;
        }

        $cod = "sep-" . $persona . "-" . bin2hex(random_bytes(6));
        $nueva = DB::insert(
            "INSERT INTO personas (local_id, cod_interno, nombre, estado, confirmada_en)
             VALUES (?, ?, '', 'confirmada', ?)",
            [(string)$origen["local_id"], $cod, avist_ahora()]
        );

        $ph = implode(",", array_fill(0, count($ids), "?"));
        DB::execute(
            "UPDATE avistamientos
             SET persona_id = ?, estado = 'asignado'
             WHERE persona_id = ? AND id IN ({$ph})",
            array_merge([$nueva, $persona], $ids)
        );
        DB::execute(
            "UPDATE estancias SET persona_id = ?
             WHERE persona_id = ? AND avistamiento_id IN ({$ph})",
            array_merge([$nueva, $persona], $ids)
        );
        rutas_marcar_recalculo_persona($persona, null, "separar_origen");
        rutas_marcar_recalculo_persona($nueva, null, "separar_destino");

        foreach ($ids as $avist_id) {
            DB::insert(
                "INSERT INTO asignaciones_historial
                    (avistamiento_id, persona_antes, persona_despues, fuente, score, detalle)
                 VALUES (?, ?, ?, ?, NULL, ?)",
                [$avist_id, $persona, $nueva, $fuente,
                 json_encode(["op" => "separar", "persona" => $persona, "nueva" => $nueva])]
            );
        }

        // Par ordenado (lo, hi) para que el UNIQUE de restricciones no admita
        // el mismo veto con el orden invertido (misma semántica que Python).
        $lo = min($persona, $nueva);
        $hi = max($persona, $nueva);
        DB::execute(
            "INSERT IGNORE INTO restricciones_identidad
                (local_id, tipo, a_tipo, a_id, b_tipo, b_id, origen, fuerza)
             VALUES (?, 'nunca_unir', 'persona', ?, 'persona', ?, 'humano', 'dura')",
            [(int)$origen["local_id"], $lo, $hi]
        );

        if ($propiaTx) {
            DB::commit();
        }
        return $nueva;
    } catch (Throwable $e) {
        if ($propiaTx && DB::inTransaction()) {
            DB::rollBack();
        }
        error_log("[avistamientos] separar persona {$persona} falló: " . $e->getMessage());
        return null;
    }
}

/**
 * Aplica el inverso de un registro de `asignaciones_historial`.
 *  - `fusionar` (o `fusion`): devuelve el avistamiento (y su estancia) a
 *    `persona_antes` y desmarca la persona origen como fusionada.
 *  - `separar`: devuelve el avistamiento a `persona_antes` y elimina la
 *    restricción nunca_unir creada por la separación.
 *  - resto: limpia/restaura la asignación del avistamiento.
 */
function avist_deshacer(int $historial_id): bool
{
    if ($historial_id <= 0) {
        return false;
    }
    $propiaTx = !DB::inTransaction();
    try {
        if ($propiaTx) {
            DB::beginTransaction();
        }
        $h = DB::selectOne("SELECT * FROM asignaciones_historial WHERE id = ?", [$historial_id]);
        if (!$h) {
            if ($propiaTx) {
                DB::rollBack();
            }
            return false;
        }
        $avist_id = $h["avistamiento_id"] !== null ? (int)$h["avistamiento_id"] : null;
        $antes = $h["persona_antes"] !== null ? (int)$h["persona_antes"] : null;
        $despues = $h["persona_despues"] !== null ? (int)$h["persona_despues"] : null;
        $detalle = json_decode((string)($h["detalle"] ?? ""), true);
        $op = is_array($detalle) ? (string)($detalle["op"] ?? "") : "";

        if ($avist_id !== null) {
            DB::execute("UPDATE avistamientos SET persona_id = ? WHERE id = ?", [$antes, $avist_id]);
            if ($antes !== null) {
                DB::execute(
                    "UPDATE estancias SET persona_id = ?
                     WHERE avistamiento_id = ? AND persona_id = ?",
                    [$antes, $avist_id, $despues]
                );
            }
        } elseif ($antes !== null && $despues !== null) {
            // Fusión sin avistamientos (legacy): devuelve las estancias.
            DB::execute("UPDATE estancias SET persona_id = ? WHERE persona_id = ?", [$antes, $despues]);
        }
        // Índice de rutas: ambas personas pueden ver cambiar sus estancias.
        if ($avist_id !== null || ($antes !== null && $despues !== null)) {
            rutas_marcar_recalculo_persona($antes, null, "deshacer");
            rutas_marcar_recalculo_persona($despues, null, "deshacer");
        }

        if (in_array($op, ["fusion", "fusionar"], true) && $antes !== null) {
            DB::execute(
                "UPDATE personas SET estado = 'confirmada', fusionada_en = NULL
                 WHERE id = ? AND estado = 'fusionada'",
                [$antes]
            );
        }
        if ($op === "separar" && $antes !== null && $despues !== null) {
            $lo = min($antes, $despues);
            $hi = max($antes, $despues);
            DB::execute(
                "DELETE FROM restricciones_identidad
                 WHERE tipo = 'nunca_unir' AND a_tipo = 'persona' AND a_id = ?
                   AND b_tipo = 'persona' AND b_id = ?",
                [$lo, $hi]
            );
        }

        // Deja rastro del propio "deshacer" (y que un segundo deshacer rehaga).
        if ($avist_id !== null) {
            DB::insert(
                "INSERT INTO asignaciones_historial
                    (avistamiento_id, persona_antes, persona_despues, fuente, score, detalle)
                 VALUES (?, ?, ?, ?, NULL, ?)",
                [$avist_id, $despues, $antes, avist_fuente((string)($h["fuente"] ?? "auto")),
                 json_encode(["op" => "deshacer", "historial" => $historial_id])]
            );
        }

        if ($propiaTx) {
            DB::commit();
        }
        return true;
    } catch (Throwable $e) {
        if ($propiaTx && DB::inTransaction()) {
            DB::rollBack();
        }
        error_log("[avistamientos] deshacer historial {$historial_id} falló: " . $e->getMessage());
        return false;
    }
}

/**
 * Motivo legible de una presencia sin identificar (spec 50).
 *
 * El detalle fino vive en `motor/avist_sidecar/<local>/<avist_id>.json`
 * (`reason`); en `avistamientos.metodo` solo se guarda el veredicto
 * (`discard`/`defer`). Se lee el sidecar de forma best-effort y se traduce el
 * motivo a una frase corta para el panel.
 */
function avist_motivo_legible(int $local_id, int $avist_id, string $metodo = ""): string
{
    $reason = "";
    if ($avist_id > 0) {
        $ruta = rtrim(RUTA_PROYECTO, "/") . "/motor/avist_sidecar/" . (int)$local_id . "/" . $avist_id . ".json";
        if (is_file($ruta)) {
            $raw = @file_get_contents($ruta);
            $data = is_string($raw) ? json_decode($raw, true) : null;
            if (is_array($data)) {
                $reason = trim((string)($data["reason"] ?? ""));
            }
        }
    }
    if ($reason === "") {
        $reason = trim($metodo);
    }
    $base = preg_replace('/:\d+$/', '', $reason);
    $mapa = [
        "sin_cara" => "No se detectó rostro",
        "small_face" => "Rostro demasiado pequeño",
        "low_sharpness" => "Imagen borrosa",
        "low_det_score" => "Detección poco fiable",
        "low_faceness" => "Rostro poco visible o de espaldas",
        "candidate_pending" => "Sin confirmación suficiente",
        "accumulating" => "Pocas capturas del pase",
        "small_face_existing" => "Rostro pequeño ya visto",
        "profile_cascade" => "Rostro de perfil",
        "profile_known" => "Rostro de perfil conocido",
        "gray_pending" => "En revisión",
        "no_evidence" => "Sin evidencia suficiente",
        "expired" => "Pase sin confirmar",
        "birth_pending" => "Nacimiento pendiente",
        "birth_contradiccion_cara_buena" => "Datos contradictorios",
        "reinforce_skipped" => "Repetición sin mejora",
        "discard" => "Descartado por calidad",
        "defer" => "Sin confirmar",
    ];
    if (isset($mapa[$base])) {
        return $mapa[$base];
    }
    return $reason !== "" ? str_replace("_", " ", $base) : "Sin identificar";
}

/**
 * Origen legible de la captura de un avistamiento (spec 50): `hq` = recorte
 * del stream principal, `rescue` = recuperada por superresolución + doble
 * embedding, vacío = substream normal. "" si no hay sidecar o no hay origen.
 */
function avist_origen_legible(int $local_id, int $avist_id): string
{
    if ($avist_id <= 0) {
        return "";
    }
    $ruta = rtrim(RUTA_PROYECTO, "/") . "/motor/avist_sidecar/" . (int)$local_id . "/" . $avist_id . ".json";
    if (!is_file($ruta)) {
        return "";
    }
    $raw = @file_get_contents($ruta);
    $data = is_string($raw) ? json_decode($raw, true) : null;
    if (!is_array($data)) {
        return "";
    }
    $src = strtolower(trim((string)($data["source"] ?? "")));
    if ($src === "hq") {
        return "Captura HQ";
    }
    if ($src === "rescue") {
        return "Recuperada por SR";
    }
    return "";
}

/**
 * Persona sugerida por apariencia (torso) para una presencia sin identificar
 * (spec 50, Fase 5). Devuelve "" si no hay pista. Solo informativa.
 */
function avist_apariencia_legible(int $local_id, int $avist_id): string
{
    if ($avist_id <= 0) {
        return "";
    }
    $ruta = rtrim(RUTA_PROYECTO, "/") . "/motor/avist_sidecar/" . (int)$local_id . "/" . $avist_id . ".json";
    if (!is_file($ruta)) {
        return "";
    }
    $raw = @file_get_contents($ruta);
    $data = is_string($raw) ? json_decode($raw, true) : null;
    if (!is_array($data)) {
        return "";
    }
    $cod = trim((string)($data["apariencia_persona"] ?? ""));
    return $cod !== "" ? ("Tal vez " . $cod . " (por apariencia)") : "";
}
