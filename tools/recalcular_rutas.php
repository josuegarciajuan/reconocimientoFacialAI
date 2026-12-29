<?php

declare(strict_types=1);

/*
 * recalcular_rutas.php — reconstruye el índice de rutas (sesiones de actividad).
 *
 * La fuente de verdad son `estancias` y `cruces_lineas`; este CLI regenera
 * `rutas_sesiones` + `rutas_eventos` por persona+local (libs/rutas_sesiones.php).
 * Conserva los ids existentes y es idempotente: una segunda pasada no cambia
 * nada.
 *
 * Garantías:
 *   - `--dry-run` es el modo por defecto: no escribe nada sin `--apply`;
 *   - `--apply` es transaccional por persona (todo o nada);
 *   - informa por persona de sesiones creadas/actualizadas/retiradas y de las
 *     evidencias usadas.
 *
 * Uso:
 *   php tools/recalcular_rutas.php [--dry-run] [--apply]
 *        [--local=N] [--persona=<cod|id>] [--limite=N]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/rutas_sesiones.php";

$opts = [
    "apply" => false,
    "local" => 0,
    "persona" => "",
    "limite" => 0,
];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") {
        $opts["apply"] = true;
    } elseif ($arg === "--dry-run") {
        $opts["apply"] = false;
    } elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) {
        $opts["local"] = (int)$m[1];
    } elseif (preg_match('/^--persona=(.+)$/', $arg, $m)) {
        $opts["persona"] = trim($m[1]);
    } elseif (preg_match('/^--limite=(\d+)$/', $arg, $m)) {
        $opts["limite"] = (int)$m[1];
    } elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/recalcular_rutas.php [--dry-run] [--apply] [--local=N] [--persona=<cod|id>] [--limite=N]\n");
        exit(0);
    } else {
        fwrite(STDERR, "Argumento desconocido: $arg\n");
        exit(2);
    }
}

function rr_log(string $msg): void
{
    fwrite(STDOUT, $msg . "\n");
}

/** Cuenta evidencias por tipo (incluye cruces anidados). */
function rr_contar_evidencias(array $eventos): array
{
    $n = ["estancias" => 0, "cruces" => 0];
    foreach ($eventos as $ev) {
        if (($ev["tipo"] ?? "") === "estancia") {
            $n["estancias"]++;
        } else {
            $n["cruces"]++;
        }
        foreach (($ev["anidados"] ?? []) as $a) {
            $n["cruces"]++;
        }
    }
    return $n;
}

$apply = (bool)$opts["apply"];
$limite = max(0, (int)$opts["limite"]);

/* 1. Personas a recorrer */
$where = ["estado <> 'fusionada'"];
$params = [];
if ($opts["local"] > 0) {
    $where[] = "local_id = ?";
    $params[] = (string)$opts["local"];
}
if ($opts["persona"] !== "") {
    if (ctype_digit($opts["persona"])) {
        $where[] = "id = ?";
        $params[] = (int)$opts["persona"];
    } else {
        $where[] = "cod_interno = ?";
        $params[] = $opts["persona"];
    }
}
$sql = "SELECT id, cod_interno, local_id FROM personas WHERE " . implode(" AND ", $where) . " ORDER BY id";
if ($limite > 0) {
    $sql .= " LIMIT " . $limite;
}
$personas = DB::select($sql, $params);
if (!$personas) {
    rr_log("[recalcular_rutas] ninguna persona coincide.");
    exit(0);
}

rr_log(sprintf("[recalcular_rutas] modo=%s personas=%d", $apply ? "APPLY" : "DRY-RUN", count($personas)));

/* 2. Recálculo por persona */
$tot = [
    "personas" => 0, "errores" => 0,
    "creadas" => 0, "actualizadas" => 0, "retiradas" => 0,
    "estancias" => 0, "cruces" => 0, "sesiones" => 0,
];

foreach ($personas as $p) {
    $pid = (int)$p["id"];
    $cod = (string)($p["cod_interno"] ?? "");
    $local = (int)$opts["local"] > 0 ? (int)$opts["local"] : rutas_local_de_persona($pid);
    if ($local <= 0) {
        fwrite(STDERR, "[recalcular_rutas] persona $cod (#$pid): sin local, se omite\n");
        $tot["errores"]++;
        continue;
    }
    try {
        $umbral = rutas_config_inactividad_minutos($local);
        $evidencias = rutas_evidencias_persona($local, $pid);
        $cuenta = rr_contar_evidencias($evidencias);
        $sesiones = rutas_sesiones_agrupar($evidencias, $umbral);
        $res = rutas_reconstruir_persona($local, $pid, ["dry_run" => !$apply]);
        $tot["personas"]++;
        $tot["creadas"] += (int)$res["creadas"];
        $tot["actualizadas"] += (int)$res["actualizadas"];
        $tot["retiradas"] += (int)$res["retiradas"];
        $tot["estancias"] += $cuenta["estancias"];
        $tot["cruces"] += $cuenta["cruces"];
        $tot["sesiones"] += count($sesiones);
        rr_log(sprintf(
            "  persona %-24s #%d local=%d: creadas=%d actualizadas=%d retiradas=%d | evidencias: estancias=%d cruces=%d -> sesiones=%d",
            $cod !== "" ? $cod : "?",
            $pid,
            $local,
            (int)$res["creadas"],
            (int)$res["actualizadas"],
            (int)$res["retiradas"],
            $cuenta["estancias"],
            $cuenta["cruces"],
            count($sesiones)
        ));
    } catch (Throwable $e) {
        $tot["errores"]++;
        fwrite(STDERR, "[recalcular_rutas] ERROR persona $cod (#$pid, local=$local): " . $e->getMessage() . "\n");
    }
}

rr_log(sprintf(
    "[recalcular_rutas] TOTAL personas=%d creadas=%d actualizadas=%d retiradas=%d | evidencias: estancias=%d cruces=%d sesiones=%d errores=%d",
    $tot["personas"],
    $tot["creadas"],
    $tot["actualizadas"],
    $tot["retiradas"],
    $tot["estancias"],
    $tot["cruces"],
    $tot["sesiones"],
    $tot["errores"]
));
if (!$apply) {
    rr_log("[recalcular_rutas] DRY-RUN: no se ha tocado nada. Repite con --apply para aplicar.");
}
exit($tot["errores"] > 0 ? 1 : 0);
