<?php
declare(strict_types=1);

/*
 * compactar_cruces.php — marca cruces seguidos de la misma persona en la misma
 * línea como continuación de una sola presencia (spec 55).
 *
 * Una persona parada/oscilando junto a una línea (o un track que se pierde y
 * se recrea) dejaba decenas de cruces con foto de la misma persona en la misma
 * línea cada pocos segundos. Esta herramienta RECORRE TODOS los cruces
 * identificados automáticamente y, por persona+línea, agrupa los que están
 * seguidos (hueco <= --gap segundos, 120 por defecto):
 *
 *   - el cruce PRINCIPAL del bloque se conserva tal cual (mejor caja corporal
 *     y, a igualdad, el más antiguo);
 *   - el resto se marca `continuacion_de = <principal>` (la fila se conserva:
 *     el aforo y los fichajes NO cambian);
 *   - la foto de las continuaciones se ARCHIVA (movida a la carpeta de backup,
 *     nunca borrada), conservando solo --max-fotos por bloque (1 por defecto).
 *
 * Garantías:
 *   - `--dry-run` es el modo por defecto: no escribe nada sin `--apply`;
 *   - un bloque = una transacción para el marcado; las fotos se archivan
 *     después de confirmar la BD;
 *   - backup en /root/onx-backups/compactar-cruces-<fecha>/ (JSONL de filas
 *     afectadas + JPG archivados) para poder restaurar;
 *   - nunca mezcla líneas ni personas; nunca toca cruces con asociación
 *     manual bloqueada (`asociacion_bloqueada = 1`) ni cruces sin identificar;
 *   - idempotente: una segunda pasada no cambia nada.
 *
 * Uso:
 *   php tools/compactar_cruces.php [--dry-run] [--apply]
 *        [--gap=120] [--max-fotos=1] [--local=N] [--linea=<id>]
 *        [--backup-dir=/root/onx-backups/compactar-cruces-<fecha>]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/cruces_personas.php";
require_once __DIR__ . "/../libs/cruces_continuo.php";

$opts = [
    "apply" => false,
    "gap" => defined("CONFIG_CRUCE_CONTINUO_S") ? (int)CONFIG_CRUCE_CONTINUO_S : 120,
    "max_fotos" => defined("CONFIG_CRUCE_MAX_FOTOS") ? (int)CONFIG_CRUCE_MAX_FOTOS : 1,
    "local" => 0,
    "linea" => 0,
    "backup_dir" => "/root/onx-backups/compactar-cruces-" . date("Ymd-His"),
];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") { $opts["apply"] = true; }
    elseif ($arg === "--dry-run") { $opts["apply"] = false; }
    elseif (preg_match('/^--gap=(\d+)$/', $arg, $m)) { $opts["gap"] = (int)$m[1]; }
    elseif (preg_match('/^--max-fotos=(\d+)$/', $arg, $m)) { $opts["max_fotos"] = (int)$m[1]; }
    elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) { $opts["local"] = (int)$m[1]; }
    elseif (preg_match('/^--linea=(\d+)$/', $arg, $m)) { $opts["linea"] = (int)$m[1]; }
    elseif (preg_match('/^--backup-dir=(.+)$/', $arg, $m)) { $opts["backup_dir"] = rtrim($m[1], "/"); }
    elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/compactar_cruces.php [--dry-run] [--apply] [--gap=120] [--max-fotos=1] [--local=N] [--linea=<id>] [--backup-dir=dir]\n");
        exit(0);
    } else {
        fwrite(STDERR, "Argumento desconocido: $arg\n");
        exit(2);
    }
}

$gap = max(0, (int)$opts["gap"]);
$maxFotos = max(0, (int)$opts["max_fotos"]);
$apply = (bool)$opts["apply"];
$backupDir = (string)$opts["backup_dir"];

if (!preg_match('/^[A-Za-z0-9._\/-]+$/', $backupDir) || $backupDir === "" || $backupDir === "/") {
    fwrite(STDERR, "backup-dir no válido: $backupDir\n");
    exit(2);
}

function cc_log(string $msg): void
{
    fwrite(STDOUT, $msg . "\n");
}

function cc_append_jsonl(string $path, array $row): void
{
    $dir = dirname($path);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return;
    }
    @file_put_contents($path, json_encode($row, JSON_UNESCAPED_UNICODE) . "\n", FILE_APPEND);
}

/* ------------------------------------------------------------------------- */
/* 1. Candidatos: cruces identificados automáticamente (sin bloqueo manual)  */
/* ------------------------------------------------------------------------- */

$where = [
    "cl.persona_id IS NOT NULL",
    "cl.asociacion_bloqueada = 0",
    "cl.estado_asociacion = 'identificado_auto'",
];
$params = [];
if ($opts["local"] > 0) {
    $where[] = "c.local_id = ?";
    $params[] = $opts["local"];
}
if ($opts["linea"] > 0) {
    $where[] = "cl.linea_id = ?";
    $params[] = $opts["linea"];
}
$rows = DB::select(
    "SELECT cl.id, cl.linea_id, cl.persona_id, cl.fecha, cl.capture_ts,
            cl.identificador, cl.avistamiento_id, cl.estado_asociacion,
            cl.asociacion_bloqueada, cl.continuacion_de,
            cl.body_x1_norm, cl.body_y1_norm, cl.body_x2_norm, cl.body_y2_norm
       FROM cruces_lineas cl
       JOIN lineas l ON l.id = cl.linea_id
       JOIN camaras c ON c.id = l.camara_id
      WHERE " . implode(" AND ", $where) . "
      ORDER BY cl.linea_id, cl.persona_id, COALESCE(cl.capture_ts, cl.fecha), cl.id",
    $params
);
if (!$rows) {
    cc_log("[compactar-cruces] ningun cruce identificado coincide.");
    exit(0);
}

/* ------------------------------------------------------------------------- */
/* 2. Planificación (sin tocar nada)                                         */
/* ------------------------------------------------------------------------- */

$porId = [];
foreach ($rows as $r) {
    $porId[(int)$r["id"]] = $r;
}
$bloques = cruces_continuo_agrupar($rows, $gap);

$plan = [];
$tot = [
    "bloques" => 0, "bloques_multi" => 0, "cruces" => 0,
    "a_marcar" => 0, "a_archivar" => 0, "fotos_conservadas" => 0,
];
foreach ($bloques as $b) {
    $ids = array_map("intval", $b["ids"]);
    $bloqueRows = [];
    foreach ($ids as $id) {
        $bloqueRows[] = $porId[$id];
    }
    $conFoto = array_flip(cruces_continuo_ids_con_foto($b, $bloqueRows, $maxFotos));
    $principal = (int)$b["principal"];
    $aMarcar = [];
    $aArchivar = [];
    foreach ($b["continuaciones"] as $cid) {
        $cid = (int)$cid;
        $row = $porId[$cid];
        $ya = isset($row["continuacion_de"]) && $row["continuacion_de"] !== null
            && (int)$row["continuacion_de"] === $principal;
        if (!$ya) {
            $aMarcar[] = $cid;
        }
        if (!isset($conFoto[$cid])) {
            $src = cruces_continuo_foto_path($row);
            if ($src !== "" && is_file($src)) {
                $aArchivar[] = $cid;
            }
        }
    }
    $tot["bloques"]++;
    $tot["cruces"] += count($ids);
    if (count($ids) > 1) {
        $tot["bloques_multi"]++;
    }
    $tot["a_marcar"] += count($aMarcar);
    $tot["a_archivar"] += count($aArchivar);
    $tot["fotos_conservadas"] += count($conFoto);
    if ($aMarcar || $aArchivar) {
        $plan[] = [
            "bloque" => $b,
            "rows" => $bloqueRows,
            "marcar" => $aMarcar,
            "archivar" => $aArchivar,
        ];
    }
}

/* ------------------------------------------------------------------------- */
/* 3. Informe                                                                */
/* ------------------------------------------------------------------------- */

cc_log(sprintf("[compactar-cruces] modo=%s gap=%ds max_fotos=%d",
    $apply ? "APPLY" : "DRY-RUN", $gap, $maxFotos));
cc_log(sprintf("[compactar-cruces] cruces=%d bloques=%d (multiples %d) | a marcar=%d | fotos a archivar=%d (conservadas=%d)",
    $tot["cruces"], $tot["bloques"], $tot["bloques_multi"],
    $tot["a_marcar"], $tot["a_archivar"], $tot["fotos_conservadas"]));

$top = [];
foreach ($plan as $p) {
    $b = $p["bloque"];
    $top[] = [count($b["ids"]), (int)$b["linea_id"], (int)$b["persona_id"],
              (int)$b["principal"], count($p["marcar"]), count($p["archivar"])];
}
usort($top, static fn($x, $y) => $y[0] <=> $x[0]);
cc_log("[compactar-cruces] top bloques (cruces, linea, persona, principal, marcar, archivar):");
foreach (array_slice($top, 0, 15) as $t) {
    cc_log(sprintf("  %5d  linea=%-4d persona=%-6d principal=%-6d marcar=%d archivar=%d",
        $t[0], $t[1], $t[2], $t[3], $t[4], $t[5]));
}

if (!$apply) {
    cc_log("[compactar-cruces] DRY-RUN: no se ha tocado nada. Repite con --apply para aplicar.");
    exit(0);
}

if (!$plan) {
    cc_log("[compactar-cruces] nada que cambiar (idempotente).");
    exit(0);
}

/* ------------------------------------------------------------------------- */
/* 4. Aplicación con backup                                                  */
/* ------------------------------------------------------------------------- */

@mkdir($backupDir, 0775, true);
$fCambios = $backupDir . "/cruces_continuacion.jsonl";
$fFotos = $backupDir . "/fotos_archivadas.jsonl";
cc_log("[compactar-cruces] backup en $backupDir");

$totMarcados = 0;
$totArchivadas = 0;
$totErrores = 0;

foreach ($plan as $p) {
    $b = $p["bloque"];
    $clave = "linea=" . (int)$b["linea_id"] . " persona=" . (int)$b["persona_id"]
        . " principal=#" . (int)$b["principal"];
    DB::beginTransaction();
    try {
        $res = cruces_continuo_aplicar_bloque(
            $b, $p["rows"], $backupDir, "migracion", $maxFotos
        );
        foreach ($p["marcar"] as $cid) {
            $fila = $porId[$cid];
            cc_append_jsonl($fCambios, [
                "saved_at" => date("c"),
                "cruce_id" => $cid,
                "linea_id" => (int)$b["linea_id"],
                "persona_id" => (int)$b["persona_id"],
                "continuacion_de_antes" => $fila["continuacion_de"] ?? null,
                "continuacion_de_despues" => (int)$b["principal"],
            ]);
        }
        DB::commit();
        $totMarcados += (int)$res["marcadas"];
        $totArchivadas += (int)$res["fotos_archivadas"];
        cc_log(sprintf("  [ok] %s: marcadas=%d fotos_archivadas=%d",
            $clave, (int)$res["marcadas"], (int)$res["fotos_archivadas"]));
    } catch (Throwable $e) {
        if (DB::inTransaction()) {
            DB::rollBack();
        }
        $totErrores++;
        fwrite(STDERR, "[compactar-cruces] ERROR en $clave (rollback): " . $e->getMessage() . "\n");
        continue;
    }
}

cc_log(sprintf("[compactar-cruces] APLICADO: marcadas=%d fotos_archivadas=%d errores=%d",
    $totMarcados, $totArchivadas, $totErrores));
cc_log("[compactar-cruces] backup: $backupDir");
exit($totErrores > 0 ? 1 : 0);
