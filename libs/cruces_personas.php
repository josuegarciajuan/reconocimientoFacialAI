<?php

declare(strict_types=1);

/*
 * libs/cruces_personas.php — asociación de cruces de línea con personas.
 *
 * Relación principal:  cruce -> avistamiento (pase) -> persona actual.
 *
 * Principio: CERO atribuciones falsas. Solo se asocia una persona con evidencia
 * inequívoca. Si hay duda, el cruce queda "no identificado" o "ambiguo".
 *
 * Niveles de evidencia:
 *   A) misma pista corporal (body_track_key) + cámara + ventana corta + un solo
 *      avistamiento (o varios con la misma persona) -> confianza alta.
 *   B) coincidencia espacio-temporal: la cara del avistamiento cae dentro de la
 *      caja corporal que cruzó, en una ventana muy corta, con candidato único.
 *
 * NUNCA se usa la mera proximidad temporal (el método histórico de 30 s).
 *
 * Las decisiones MANUALES (`asociacion_bloqueada = 1`) no se sobrescriben.
 *
 * Requiere la migración `sql/2026-12-09-cruces-personas.sql`.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/accesos.php";
require_once __DIR__ . "/cruces_continuo.php";
require_once __DIR__ . "/rutas_sesiones.php";

const CRUCE_ESTADOS_MANUALES = ["identificado_manual", "no_identificado_manual"];

/** Configuración efectiva (constantes del panel con valores por defecto). */
function cruces_cfg(): array
{
    $get = static function (string $nombre, $defecto) {
        return defined($nombre) ? constant($nombre) : $defecto;
    };
    return [
        "enabled" => (int)$get("CONFIG_CRUCE_IDENTIDAD_ENABLED", 1) === 1,
        "track_window_s" => (float)$get("CONFIG_CRUCE_IDENTIDAD_TRACK_WINDOW_S", 15.0),
        "spatial_window_s" => (float)$get("CONFIG_CRUCE_IDENTIDAD_SPATIAL_WINDOW_S", 1.5),
        "body_margin" => (float)$get("CONFIG_CRUCE_IDENTIDAD_BODY_MARGIN", 0.10),
        "min_confidence" => (float)$get("CONFIG_CRUCE_IDENTIDAD_MIN_CONFIDENCE", 0.80),
        "reconcile_days" => (int)$get("CONFIG_CRUCE_IDENTIDAD_RECONCILE_DAYS", 30),
        "continuo_s" => (int)$get("CONFIG_CRUCE_CONTINUO_S", 120),
        "max_fotos" => (int)$get("CONFIG_CRUCE_MAX_FOTOS", 1),
        "continuo_backup_dir" => (string)$get("CONFIG_CRUCE_CONTINUO_BACKUP_DIR", "/root/onx-backups/cruces-continuos"),
    ];
}

/** Epoch (float) de un cruce: usa capture_ts si existe, si no `fecha`. */
function cruces_epoch_cruce(array $row): ?float
{
    foreach (["capture_ts", "fecha"] as $campo) {
        $valor = trim((string)($row[$campo] ?? ""));
        if ($valor === "" || str_starts_with($valor, "0000-00-00")) {
            continue;
        }
        $ts = strtotime($valor);
        if ($ts !== false) {
            return (float)$ts;
        }
    }
    return null;
}

/** DATETIME(3) de un epoch. */
function cruces_dt(?float $epoch): ?string
{
    if ($epoch === null || !is_finite($epoch) || $epoch <= 0) {
        return null;
    }
    $seg = (int)floor($epoch);
    $ms = (int)round(($epoch - $seg) * 1000);
    if ($ms >= 1000) {
        $seg++;
        $ms -= 1000;
    }
    return date("Y-m-d H:i:s", $seg) . sprintf(".%03d", $ms);
}

/** ¿La caja (x1,y1,x2,y2) normalizada es válida? */
function cruces_caja_valida(?float $x1, ?float $y1, ?float $x2, ?float $y2): bool
{
    if ($x1 === null || $y1 === null || $x2 === null || $y2 === null) {
        return false;
    }
    return $x2 > $x1 && $y2 > $y1;
}

/** ¿El centro (cx,cy) cae dentro de la caja con margen (fracción del lado)? */
function cruces_centro_en_caja(
    float $cx,
    float $cy,
    float $x1,
    float $y1,
    float $x2,
    float $y2,
    float $margen
): bool {
    $mx = ($x2 - $x1) * max(0.0, $margen);
    $my = ($y2 - $y1) * max(0.0, $margen);
    return $cx >= ($x1 - $mx) && $cx <= ($x2 + $mx)
        && $cy >= ($y1 - $my) && $cy <= ($y2 + $my);
}

/** Caja corporal del cruce como array o null si no es válida. */
function cruces_caja_corporal(array $row): ?array
{
    $x1 = isset($row["body_x1_norm"]) && is_numeric($row["body_x1_norm"]) ? (float)$row["body_x1_norm"] : null;
    $y1 = isset($row["body_y1_norm"]) && is_numeric($row["body_y1_norm"]) ? (float)$row["body_y1_norm"] : null;
    $x2 = isset($row["body_x2_norm"]) && is_numeric($row["body_x2_norm"]) ? (float)$row["body_x2_norm"] : null;
    $y2 = isset($row["body_y2_norm"]) && is_numeric($row["body_y2_norm"]) ? (float)$row["body_y2_norm"] : null;
    if (!cruces_caja_valida($x1, $y1, $x2, $y2)) {
        return null;
    }
    return ["x1" => $x1, "y1" => $y1, "x2" => $x2, "y2" => $y2];
}

/* ------------------------------------------------------------------------- */
/* Persona efectiva (para queries del panel)                                 */
/* ------------------------------------------------------------------------- */

/**
 * Expresión SQL de la persona efectiva de un cruce dado un alias de
 * cruces_lineas (`cl`) y otro de avistamientos (`av`, LEFT JOIN).
 * - Asociación manual bloqueada: manda `cl.persona_id`.
 * - Resto: `av.persona_id` (identidad actual del pase) y, si no hay, la caché.
 */
function cruces_persona_efectiva_sql(string $cl = "cl", string $av = "av"): string
{
    return "CASE WHEN {$cl}.asociacion_bloqueada = 1 "
        . "THEN {$cl}.persona_id "
        . "ELSE COALESCE({$av}.persona_id, {$cl}.persona_id) END";
}

/* ------------------------------------------------------------------------- */
/* Historial                                                                 */
/* ------------------------------------------------------------------------- */

function cruces_historial(
    int $cruce_id,
    ?int $avist_antes,
    ?int $avist_despues,
    ?int $persona_antes,
    ?int $persona_despues,
    ?string $estado_antes,
    ?string $estado_despues,
    string $origen,
    ?string $actor,
    ?string $motivo
): void {
    // Toda decisión cambia (potencialmente) la persona del cruce: los fichajes
    // del local en modo líneas deben regenerarse (conciliador.php).
    if ($persona_antes !== $persona_despues) {
        accesos_marcar_recalculo_cruce($cruce_id);
    }
    DB::insert(
        "INSERT INTO cruce_asignaciones_historial
            (cruce_id, avistamiento_antes, avistamiento_despues, persona_antes,
             persona_despues, estado_antes, estado_despues, origen, actor, motivo)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [$cruce_id, $avist_antes, $avist_despues, $persona_antes, $persona_despues,
         $estado_antes, $estado_despues, $origen, $actor, $motivo]
    );
}

/* ------------------------------------------------------------------------- */
/* Aplicación de decisiones                                                  */
/* ------------------------------------------------------------------------- */

/**
 * Fija la asociación automática de un cruce a un avistamiento.
 * `persona_id` es la caché de la persona actual del avistamiento (puede ser
 * null si el pase aún no tiene identidad; el cruce se mostrará como no
 * identificado hasta que la tenga y la reconciliación la arrastre).
 */
function cruces_aplicar_auto(
    array $cruce,
    int $avistamiento_id,
    ?int $persona_id,
    string $metodo,
    float $confianza,
    string $motivo,
    string $origen = "auto"
): void {
    $cruce_id = (int)$cruce["id"];
    $estado_antes = (string)($cruce["estado_asociacion"] ?? "pendiente");
    $avist_antes = isset($cruce["avistamiento_id"]) && $cruce["avistamiento_id"] !== null
        ? (int)$cruce["avistamiento_id"] : null;
    $persona_antes = isset($cruce["persona_id"]) && $cruce["persona_id"] !== null
        ? (int)$cruce["persona_id"] : null;
    if ($avist_antes === $avistamiento_id
        && $persona_antes === $persona_id
        && $estado_antes === "identificado_auto") {
        // Sin cambios reales: solo refresca caché si hiciera falta.
        return;
    }
    DB::execute(
        "UPDATE cruces_lineas
            SET avistamiento_id = ?, persona_id = ?, estado_asociacion = 'identificado_auto',
                metodo_asociacion = ?, confianza_asociacion = ?, motivo_asociacion = ?,
                asociado_en = ?
          WHERE id = ? AND asociacion_bloqueada = 0",
        [$avistamiento_id, $persona_id, $metodo, $confianza, $motivo,
         cruces_dt(microtime(true)), $cruce_id]
    );
    cruces_historial(
        $cruce_id, $avist_antes, $avistamiento_id, $persona_antes, $persona_id,
        $estado_antes, "identificado_auto", $origen, null, $motivo
    );
    // Índice de rutas: el cruce pasa a ser (o cambia de) evidencia fiable.
    rutas_marcar_recalculo_cruce($cruce_id, $persona_antes, $persona_id, "cruce_auto", $avist_antes);
    // Cruce continuo: si esta persona ya cruzó esta línea hace poco, este cruce
    // es continuación de aquella presencia (sin foto propia). Nunca debe tumbar
    // la reconciliación ni la ingesta.
    if ($persona_id !== null) {
        try {
            cruces_continuo_aplicar($cruce_id);
        } catch (Throwable $e) {
            error_log("cruces_continuo_aplicar($cruce_id): " . $e->getMessage());
        }
    }
}

/** Marca un cruce como no identificado (o ambiguo), limpiando la caché. */
function cruces_marcar_sin_identidad(array $cruce, string $estado, string $motivo): void
{
    $cruce_id = (int)$cruce["id"];
    $estado_antes = (string)($cruce["estado_asociacion"] ?? "pendiente");
    $persona_antes = isset($cruce["persona_id"]) && $cruce["persona_id"] !== null
        ? (int)$cruce["persona_id"] : null;
    if ($estado_antes === $estado
        && $persona_antes === null
        && (string)($cruce["motivo_asociacion"] ?? "") === $motivo) {
        return;
    }
    DB::execute(
        "UPDATE cruces_lineas
            SET avistamiento_id = NULL, persona_id = NULL, estado_asociacion = ?,
                metodo_asociacion = NULL, confianza_asociacion = NULL,
                motivo_asociacion = ?, asociado_en = ?
          WHERE id = ? AND asociacion_bloqueada = 0",
        [$estado, $motivo, cruces_dt(microtime(true)), $cruce_id]
    );
    cruces_historial(
        $cruce_id, isset($cruce["avistamiento_id"]) ? (int)$cruce["avistamiento_id"] : null,
        null, $persona_antes, null, $estado_antes, $estado, "reconciliacion", null, $motivo
    );
    // Índice de rutas: el cruce deja de ser evidencia fiable para su persona.
    rutas_marcar_recalculo_cruce(
        $cruce_id, $persona_antes, null, "cruce_sin_identidad",
        isset($cruce["avistamiento_id"]) ? (int)$cruce["avistamiento_id"] : null
    );
}

/* ------------------------------------------------------------------------- */
/* Reconciliación                                                            */
/* ------------------------------------------------------------------------- */

/**
 * Intenta asociar un cruce. Devuelve un resumen:
 * ['cambio'=>bool,'estado'=>string,'avistamiento_id'=>?int,'persona_id'=>?int,'motivo'=>string]
 */
function cruces_reconciliar_cruce(int $cruce_id, ?array $cfg = null): array
{
    $cfg = $cfg ?? cruces_cfg();
    $sin = ["cambio" => false, "estado" => "", "avistamiento_id" => null,
            "persona_id" => null, "motivo" => ""];
    if (!$cfg["enabled"]) {
        return $sin + ["motivo" => "desactivado"];
    }
    $row = DB::selectOne(
        "SELECT cl.*, l.camara_id AS camara_id
           FROM cruces_lineas cl
           LEFT JOIN lineas l ON l.id = cl.linea_id
          WHERE cl.id = ?",
        [$cruce_id]
    );
    if (!$row) {
        return $sin + ["motivo" => "cruce inexistente"];
    }
    return cruces_reconciliar_fila($row, $cfg);
}

/** Reconciliación sobre una fila ya cargada (con `camara_id`). */
function cruces_reconciliar_fila(array $row, ?array $cfg = null): array
{
    $cfg = $cfg ?? cruces_cfg();
    $cruce_id = (int)$row["id"];
    $estado_antes = (string)($row["estado_asociacion"] ?? "pendiente");
    $base = ["cambio" => false, "estado" => $estado_antes,
             "avistamiento_id" => isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null,
             "persona_id" => isset($row["persona_id"]) ? (int)$row["persona_id"] : null,
             "motivo" => ""];

    if (!$cfg["enabled"]) {
        return $base + ["motivo" => "desactivado"];
    }
    if ((int)($row["asociacion_bloqueada"] ?? 0) === 1) {
        return $base + ["motivo" => "bloqueada (manual)"];
    }
    if (in_array($estado_antes, CRUCE_ESTADOS_MANUALES, true)) {
        return $base + ["motivo" => "estado manual"];
    }

    $cam = trim((string)($row["camara_id"] ?? ""));
    $ts = cruces_epoch_cruce($row);
    if ($cam === "" || $ts === null) {
        cruces_marcar_sin_identidad($row, "no_identificado", "Sin cámara o fecha del cruce");
        return ["cambio" => true, "estado" => "no_identificado",
                "avistamiento_id" => null, "persona_id" => null,
                "motivo" => "Sin cámara o fecha del cruce"];
    }

    // ---- Nivel A: misma pista corporal ----------------------------------
    $track = trim((string)($row["body_track_key"] ?? ""));
    if ($track !== "") {
        $desde = cruces_dt($ts - (float)$cfg["track_window_s"]);
        $hasta = cruces_dt($ts + (float)$cfg["track_window_s"]);
        $obs = DB::select(
            "SELECT o.avistamiento_id, o.capture_ts,
                    a.persona_id AS av_persona
               FROM avistamiento_observaciones o
               LEFT JOIN avistamientos a ON a.id = o.avistamiento_id
              WHERE o.camara_id = ? AND o.body_track_key = ?
                AND o.capture_ts BETWEEN ? AND ?",
            [$cam, $track, $desde, $hasta]
        );
        $res = cruces_decidir_por_observaciones($row, $obs, $ts, "body_track", 1.0,
            "Misma pista corporal", "reconciliacion");
        if ($res !== null) {
            return $res;
        }
        // La pista existe pero no hay observaciones: se prueba el nivel B.
    }

    // ---- Nivel B: espacio-temporal --------------------------------------
    $caja = cruces_caja_corporal($row);
    if ($caja !== null) {
        $desde = cruces_dt($ts - (float)$cfg["spatial_window_s"]);
        $hasta = cruces_dt($ts + (float)$cfg["spatial_window_s"]);
        $obs = DB::select(
            "SELECT o.avistamiento_id, o.capture_ts,
                    o.face_x1_norm, o.face_y1_norm, o.face_x2_norm, o.face_y2_norm,
                    a.persona_id AS av_persona
               FROM avistamiento_observaciones o
               LEFT JOIN avistamientos a ON a.id = o.avistamiento_id
              WHERE o.camara_id = ?
                AND o.capture_ts BETWEEN ? AND ?
                AND o.face_x1_norm IS NOT NULL",
            [$cam, $desde, $hasta]
        );
        $validas = [];
        foreach ($obs as $o) {
            $fx1 = (float)$o["face_x1_norm"];
            $fy1 = (float)$o["face_y1_norm"];
            $fx2 = (float)$o["face_x2_norm"];
            $fy2 = (float)$o["face_y2_norm"];
            if (!cruces_caja_valida($fx1, $fy1, $fx2, $fy2)) {
                continue;
            }
            $cx = ($fx1 + $fx2) / 2.0;
            $cy = ($fy1 + $fy2) / 2.0;
            if (cruces_centro_en_caja($cx, $cy, $caja["x1"], $caja["y1"],
                                      $caja["x2"], $caja["y2"], (float)$cfg["body_margin"])) {
                $validas[] = $o;
            }
        }
        $res = cruces_decidir_por_observaciones($row, $validas, $ts, "espacio_temporal", 0.80,
            "Único candidato espacial", "reconciliacion");
        if ($res !== null) {
            return $res;
        }
    }

    // ---- Sin evidencia suficiente ---------------------------------------
    if ($estado_antes !== "no_identificado") {
        cruces_marcar_sin_identidad($row, "no_identificado", "Sin evidencia suficiente");
        return ["cambio" => true, "estado" => "no_identificado",
                "avistamiento_id" => null, "persona_id" => null,
                "motivo" => "Sin evidencia suficiente"];
    }
    return $base + ["motivo" => "Sin evidencia suficiente"];
}

/**
 * Decide a partir de un conjunto de observaciones candidatas.
 * Devuelve null si no hay evidencia suficiente (para seguir probando otro nivel)
 * o el resultado aplicado.
 */
function cruces_decidir_por_observaciones(
    array $row,
    array $obs,
    float $ts,
    string $metodo,
    float $confianza,
    string $motivo,
    string $origen
): ?array {
    if (!$obs) {
        return null;
    }
    // Agrupa por avistamiento y reúne las personas implicadas.
    $porAvist = [];
    $personas = [];
    foreach ($obs as $o) {
        $av = (int)($o["avistamiento_id"] ?? 0);
        if ($av <= 0) {
            continue;
        }
        if (!isset($porAvist[$av])) {
            $porAvist[$av] = [];
        }
        $porAvist[$av][] = $o;
        $p = isset($o["av_persona"]) && $o["av_persona"] !== null ? (int)$o["av_persona"] : null;
        if ($p !== null) {
            $personas[$p] = true;
        }
    }
    if (!$porAvist) {
        return null;
    }
    if (count($personas) > 1) {
        if (count($porAvist) === 1) {
            // Un solo avistamiento con varias personas no debería ocurrir, pero
            // si ocurre no se inventa una decisión.
            cruces_marcar_sin_identidad($row, "ambiguo", "Avistamiento con personas contradictorias");
            return ["cambio" => true, "estado" => "ambiguo", "avistamiento_id" => null,
                    "persona_id" => null, "motivo" => "Avistamiento con personas contradictorias"];
        }
        // Varias pistas/personas compatibles: no elegir a ciegas.
        cruces_marcar_sin_identidad($row, "ambiguo", "Varios candidatos compatibles");
        return ["cambio" => true, "estado" => "ambiguo", "avistamiento_id" => null,
                "persona_id" => null, "motivo" => "Varios candidatos compatibles"];
    }

    // Elige el avistamiento más cercano temporalmente.
    $mejorAv = null;
    $mejorD = null;
    $mejorPersona = null;
    foreach ($porAvist as $av => $filas) {
        foreach ($filas as $o) {
            $t = strtotime((string)($o["capture_ts"] ?? ""));
            if ($t === false) {
                continue;
            }
            $d = abs($t - $ts);
            if ($mejorD === null || $d < $mejorD) {
                $mejorD = $d;
                $mejorAv = (int)$av;
                $mejorPersona = isset($o["av_persona"]) && $o["av_persona"] !== null
                    ? (int)$o["av_persona"] : null;
            }
        }
    }
    if ($mejorAv === null) {
        return null;
    }
    cruces_aplicar_auto($row, $mejorAv, $mejorPersona, $metodo, $confianza, $motivo, $origen);
    return ["cambio" => true, "estado" => "identificado_auto",
            "avistamiento_id" => $mejorAv, "persona_id" => $mejorPersona,
            "motivo" => $motivo];
}

/**
 * Reconciliación puntual tras ingerir un avistamiento: revisa los cruces
 * pendientes recientes de esa cámara cerca del instante dado.
 */
function cruces_reconciliar_cercanos(
    int $local_id,
    string $camara_id,
    float $epoch,
    ?array $cfg = null
): int {
    $cfg = $cfg ?? cruces_cfg();
    if (!$cfg["enabled"] || $camara_id === "" || $epoch <= 0) {
        return 0;
    }
    $ventana = max((float)$cfg["track_window_s"], (float)$cfg["spatial_window_s"]) + 5.0;
    $desde = cruces_dt($epoch - $ventana);
    $hasta = cruces_dt($epoch + $ventana);
    $rows = DB::select(
        "SELECT cl.*, l.camara_id AS camara_id
           FROM cruces_lineas cl
           JOIN lineas l ON l.id = cl.linea_id
           JOIN camaras c ON c.id = l.camara_id
          WHERE c.local_id = ? AND l.camara_id = ?
            AND cl.asociacion_bloqueada = 0
            AND cl.estado_asociacion IN ('pendiente','no_identificado','ambiguo','legacy_sin_verificar')
            AND COALESCE(cl.capture_ts, cl.fecha) BETWEEN ? AND ?",
        [$local_id, $camara_id, $desde, $hasta]
    );
    $n = 0;
    foreach ($rows as $row) {
        $res = cruces_reconciliar_fila($row, $cfg);
        if (!empty($res["cambio"])) {
            $n++;
        }
    }
    return $n;
}

/**
 * Pasada periódica: reconcilia cruces revisables recientes de un local.
 * Devuelve el número de cruces cuyo estado cambió.
 */
function cruces_reconciliar_pendientes(int $local_id, ?array $cfg = null, int $limit = 500): int
{
    $cfg = $cfg ?? cruces_cfg();
    if (!$cfg["enabled"]) {
        return 0;
    }
    $rows = DB::select(
        "SELECT cl.*, l.camara_id AS camara_id
           FROM cruces_lineas cl
           JOIN lineas l ON l.id = cl.linea_id
           JOIN camaras c ON c.id = l.camara_id
          WHERE c.local_id = ?
            AND cl.asociacion_bloqueada = 0
            AND cl.estado_asociacion IN ('pendiente','no_identificado','ambiguo','legacy_sin_verificar')
            AND COALESCE(cl.capture_ts, cl.fecha) >= DATE_SUB(NOW(), INTERVAL ? DAY)
          ORDER BY COALESCE(cl.capture_ts, cl.fecha) DESC
          LIMIT ?",
        [$local_id, (int)$cfg["reconcile_days"], max(1, $limit)]
    );
    $n = 0;
    foreach ($rows as $row) {
        $res = cruces_reconciliar_fila($row, $cfg);
        if (!empty($res["cambio"])) {
            $n++;
        }
    }
    return $n;
}

/* ------------------------------------------------------------------------- */
/* Corrección manual                                                        */
/* ------------------------------------------------------------------------- */

/**
 * Asigna (o retira) manualmente la persona de un cruce. Bloquea la asociación
 * para que la reconciliación automática no la sobrescriba.
 *
 * @param int|null $persona_id null = marcar como no identificable
 */
function cruces_asignar_manual(
    int $cruce_id,
    ?int $persona_id,
    int $local_id,
    ?string $actor,
    string $motivo
): bool {
    $row = DB::selectOne(
        "SELECT cl.*, l.camara_id AS camara_id
           FROM cruces_lineas cl
           JOIN lineas l ON l.id = cl.linea_id
           JOIN camaras c ON c.id = l.camara_id
          WHERE cl.id = ? AND c.local_id = ?",
        [$cruce_id, $local_id]
    );
    if (!$row) {
        return false;
    }
    $persona = null;
    if ($persona_id !== null) {
        $existe = DB::selectOne(
            "SELECT id FROM personas WHERE id = ? AND local_id = ?",
            [$persona_id, $local_id]
        );
        if (!$existe) {
            return false;
        }
        // Redirige personas fusionadas a su destino.
        $estado = DB::selectOne(
            "SELECT estado, fusionada_en FROM personas WHERE id = ?",
            [$persona_id]
        );
        if ($estado && (string)$estado["estado"] === "fusionada" && $estado["fusionada_en"] !== null) {
            $persona = (int)$estado["fusionada_en"];
        } else {
            $persona = $persona_id;
        }
    }
    $estado_nuevo = $persona === null ? "no_identificado_manual" : "identificado_manual";
    $estado_antes = (string)($row["estado_asociacion"] ?? "pendiente");
    $persona_antes = isset($row["persona_id"]) && $row["persona_id"] !== null
        ? (int)$row["persona_id"] : null;

    DB::beginTransaction();
    try {
        DB::execute(
            "UPDATE cruces_lineas
                SET persona_id = ?, estado_asociacion = ?, metodo_asociacion = 'manual',
                    confianza_asociacion = 1, motivo_asociacion = ?,
                    asociacion_bloqueada = 1, asociado_en = ?
              WHERE id = ?",
            [$persona, $estado_nuevo, $motivo, cruces_dt(microtime(true)), $cruce_id]
        );
        cruces_historial(
            $cruce_id,
            isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null,
            isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null,
            $persona_antes, $persona, $estado_antes, $estado_nuevo,
            "manual", $actor, $motivo
        );
        DB::commit();
        // Índice de rutas: la asignación manual (o su retirada) es evidencia nueva.
        rutas_marcar_recalculo_cruce(
            $cruce_id, $persona_antes, $persona, "cruce_manual",
            isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null
        );
        return true;
    } catch (Throwable $e) {
        if (DB::inTransaction()) {
            DB::rollBack();
        }
        throw $e;
    }
}

/** Quita el bloqueo manual y devuelve el cruce al modo automático. */
function cruces_liberar_manual(int $cruce_id, int $local_id, ?string $actor, string $motivo): bool
{
    $row = DB::selectOne(
        "SELECT cl.* FROM cruces_lineas cl
           JOIN lineas l ON l.id = cl.linea_id
           JOIN camaras c ON c.id = l.camara_id
          WHERE cl.id = ? AND c.local_id = ?",
        [$cruce_id, $local_id]
    );
    if (!$row) {
        return false;
    }
    $estado_antes = (string)($row["estado_asociacion"] ?? "");
    $persona_antes = isset($row["persona_id"]) && $row["persona_id"] !== null
        ? (int)$row["persona_id"] : null;
    DB::beginTransaction();
    try {
        DB::execute(
            "UPDATE cruces_lineas
                SET asociacion_bloqueada = 0, estado_asociacion = 'pendiente',
                    metodo_asociacion = NULL, confianza_asociacion = NULL,
                    motivo_asociacion = ?, asociado_en = ?
              WHERE id = ?",
            [$motivo, cruces_dt(microtime(true)), $cruce_id]
        );
        cruces_historial(
            $cruce_id,
            isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null,
            isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null,
            $persona_antes, null, $estado_antes, "pendiente", "manual", $actor, $motivo
        );
        DB::commit();
    } catch (Throwable $e) {
        if (DB::inTransaction()) {
            DB::rollBack();
        }
        throw $e;
    }
    // Índice de rutas: el cruce deja de estar identificado manualmente.
    rutas_marcar_recalculo_cruce(
        $cruce_id, $persona_antes, null, "cruce_liberar_manual",
        isset($row["avistamiento_id"]) ? (int)$row["avistamiento_id"] : null
    );
    // Reintenta la asociación automática de inmediato.
    cruces_reconciliar_cruce($cruce_id);
    return true;
}

/* ------------------------------------------------------------------------- */
/* Registro de observación de avistamiento                                  */
/* ------------------------------------------------------------------------- */

/**
 * Guarda (idempotente) la observación espacial de un avistamiento. Sin datos
 * espaciales no inserta nada. Nunca lanza hacia arriba en la ingesta.
 */
function cruces_guardar_observacion(int $avistamiento_id, string $camara_id, array $sidecar): void
{
    if ($avistamiento_id <= 0 || $camara_id === "") {
        return;
    }
    $track = trim((string)($sidecar["body_track_key"] ?? ""));
    $face = $sidecar["face_bbox"] ?? null;
    $body = $sidecar["body_bbox"] ?? null;
    $faceOk = is_array($face) && count($face) === 4 && cruces_caja_valida((float)$face[0], (float)$face[1], (float)$face[2], (float)$face[3]);
    $bodyOk = is_array($body) && count($body) === 4 && cruces_caja_valida((float)$body[0], (float)$body[1], (float)$body[2], (float)$body[3]);
    if ($track === "" && !$faceOk && !$bodyOk) {
        return; // sin geometría útil: no hay nada que correlacionar
    }
    $capture = $sidecar["capture_ts"] ?? $sidecar["ts"] ?? null;
    $dt = is_numeric($capture) ? cruces_dt((float)$capture) : null;
    $frame = isset($sidecar["frame_idx"]) && is_numeric($sidecar["frame_idx"])
        ? (int)$sidecar["frame_idx"] : null;
    $event = isset($sidecar["event_id"]) ? (string)$sidecar["event_id"] : null;
    $clave = substr(
        $avistamiento_id . ":" . $camara_id . ":" . ($track !== "" ? $track : "-") . ":"
        . ($frame !== null ? $frame : "-") . ":" . ($dt ?? "-"),
        0,
        191
    );
    DB::execute(
        "INSERT INTO avistamiento_observaciones
            (avistamiento_id, camara_id, clave_obs, capture_ts, event_id, frame_idx,
             body_track_key, face_x1_norm, face_y1_norm, face_x2_norm, face_y2_norm,
             body_x1_norm, body_y1_norm, body_x2_norm, body_y2_norm)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON DUPLICATE KEY UPDATE capture_ts = VALUES(capture_ts)",
        [
            $avistamiento_id, substr($camara_id, 0, 64), $clave, $dt, $event, $frame,
            $track !== "" ? substr($track, 0, 191) : null,
            $faceOk ? (float)$face[0] : null, $faceOk ? (float)$face[1] : null,
            $faceOk ? (float)$face[2] : null, $faceOk ? (float)$face[3] : null,
            $bodyOk ? (float)$body[0] : null, $bodyOk ? (float)$body[1] : null,
            $bodyOk ? (float)$body[2] : null, $bodyOk ? (float)$body[3] : null,
        ]
    );
}

/* ------------------------------------------------------------------------- */
/* Cruce continuo por persona + línea (spec 55)                              */
/* ------------------------------------------------------------------------- */

/** Ruta del JPG de un cruce: motor/fotos_lineas/<linea>/<identificador>.jpg */
function cruces_continuo_foto_path(array $row): string
{
    $lid = (int)($row["linea_id"] ?? 0);
    $uid = preg_replace('/[^A-Za-z0-9._-]/', '', (string)($row["identificador"] ?? ""));
    if ($lid <= 0 || $uid === "" || $uid === "." || $uid === "..") {
        return "";
    }
    $raiz = defined("RUTA_PROYECTO") ? RUTA_PROYECTO : dirname(__DIR__);
    return rtrim($raiz, "/") . "/motor/fotos_lineas/" . $lid . "/" . $uid . ".jpg";
}

/** Archiva un fichero (lo mueve al backup; nunca lo borra). */
function cruces_continuo_archivar(string $origen, string $destino): bool
{
    if ($origen === "" || !is_file($origen)) {
        return false;
    }
    if (is_file($destino)) {
        return true; // ya archivado en una pasada anterior
    }
    $dir = dirname($destino);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return false;
    }
    if (@rename($origen, $destino)) {
        return true;
    }
    return @copy($origen, $destino) && @unlink($origen);
}

/**
 * Aplica un bloque de presencia continua: marca `continuacion_de` al principal
 * y archiva la foto de los cruces que sobran respecto a `$maxFotos`.
 *
 * @param array<string, mixed> $bloque
 * @param array<int, array<string, mixed>> $rows filas completas del bloque
 * @return array{marcadas:int, fotos_archivadas:int}
 */
function cruces_continuo_aplicar_bloque(
    array $bloque,
    array $rows,
    string $backupDir,
    string $origen,
    int $maxFotos
): array {
    $porId = [];
    foreach ($rows as $r) {
        $porId[(int)($r["id"] ?? 0)] = $r;
    }
    $principal = (int)($bloque["principal"] ?? 0);
    if ($principal <= 0) {
        return ["marcadas" => 0, "fotos_archivadas" => 0];
    }
    $conFoto = array_flip(cruces_continuo_ids_con_foto($bloque, $rows, $maxFotos));
    $marcadas = 0;
    $archivadas = 0;
    foreach ($bloque["continuaciones"] ?? [] as $cid) {
        $cid = (int)$cid;
        $row = $porId[$cid] ?? null;
        if ($row === null) {
            continue;
        }
        $avist = isset($row["avistamiento_id"]) && $row["avistamiento_id"] !== null
            ? (int)$row["avistamiento_id"] : null;
        $persona = isset($row["persona_id"]) && $row["persona_id"] !== null
            ? (int)$row["persona_id"] : null;
        $estado = (string)($row["estado_asociacion"] ?? "");
        $yaMarcado = isset($row["continuacion_de"]) && $row["continuacion_de"] !== null
            && (int)$row["continuacion_de"] === $principal;
        if (!$yaMarcado) {
            DB::execute(
                "UPDATE cruces_lineas SET continuacion_de = ?
                  WHERE id = ? AND asociacion_bloqueada = 0",
                [$principal, $cid]
            );
            $marcadas++;
            // Índice de rutas: consolidación de cruce continuo.
            rutas_marcar_recalculo_cruce($cid, $persona, $persona, "cruce_continuo");
            try {
                cruces_historial(
                    $cid, $avist, $avist, $persona, $persona, $estado, $estado,
                    $origen, null, "Continuacion del cruce #" . $principal
                );
            } catch (Throwable $e) {
                // El historial nunca bloquea la compactación.
            }
        }
        if (!isset($conFoto[$cid])) {
            $src = cruces_continuo_foto_path($row);
            if ($src !== "") {
                $dest = rtrim($backupDir, "/") . "/" . (int)($row["linea_id"] ?? 0)
                    . "/" . basename($src);
                if (cruces_continuo_archivar($src, $dest)) {
                    $archivadas++;
                }
            }
        }
    }
    return ["marcadas" => $marcadas, "fotos_archivadas" => $archivadas];
}

/**
 * Hook en vivo: tras identificar un cruce, aplica la regla de cruce continuo
 * a su bloque (misma persona + misma línea en la ventana). Idempotente.
 * No actúa sobre cruces con asociación manual bloqueada.
 *
 * @return array{marcadas:int, fotos_archivadas:int}
 */
function cruces_continuo_aplicar(int $cruce_id, ?array $cfg = null): array
{
    $vacio = ["marcadas" => 0, "fotos_archivadas" => 0];
    $cfg = $cfg ?? cruces_cfg();
    $gap = (int)($cfg["continuo_s"] ?? 0);
    if ($cruce_id <= 0 || $gap <= 0) {
        return $vacio;
    }
    $row = DB::selectOne("SELECT * FROM cruces_lineas WHERE id = ?", [$cruce_id]);
    if (!$row) {
        return $vacio;
    }
    if ((int)($row["asociacion_bloqueada"] ?? 0) === 1) {
        return $vacio;
    }
    if (!isset($row["persona_id"]) || $row["persona_id"] === null) {
        return $vacio;
    }
    $lid = (int)($row["linea_id"] ?? 0);
    $ts = cruces_continuo_epoch($row);
    if ($lid <= 0 || $ts === null) {
        return $vacio;
    }
    $desde = cruces_dt($ts - $gap * 4);
    $hasta = cruces_dt($ts + $gap);
    $rows = DB::select(
        "SELECT id, linea_id, persona_id, fecha, capture_ts, identificador,
                body_x1_norm, body_y1_norm, body_x2_norm, body_y2_norm,
                avistamiento_id, estado_asociacion, asociacion_bloqueada, continuacion_de
           FROM cruces_lineas
          WHERE linea_id = ? AND persona_id = ? AND asociacion_bloqueada = 0
            AND COALESCE(capture_ts, fecha) BETWEEN ? AND ?
          ORDER BY COALESCE(capture_ts, fecha), id",
        [$lid, (int)$row["persona_id"], $desde, $hasta]
    );
    if (!$rows) {
        return $vacio;
    }
    $bloques = cruces_continuo_agrupar($rows, $gap);
    $out = $vacio;
    $backup = (string)($cfg["continuo_backup_dir"] ?? "/root/onx-backups/cruces-continuos");
    $maxFotos = (int)($cfg["max_fotos"] ?? 1);
    foreach ($bloques as $b) {
        if (!in_array($cruce_id, array_map("intval", $b["ids"]), true)) {
            continue;
        }
        $res = cruces_continuo_aplicar_bloque($b, $rows, $backup, "auto", $maxFotos);
        $out["marcadas"] += $res["marcadas"];
        $out["fotos_archivadas"] += $res["fotos_archivadas"];
    }
    return $out;
}
