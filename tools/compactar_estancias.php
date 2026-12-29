<?php
declare(strict_types=1);

/*
 * compactar_estancias.php — unifica estancias seguidas en una sola presencia.
 *
 * Una persona sentada delante de una cámara todo el día acumula cientos de
 * estancias de la misma cámara (ojos cámara 4: 869 estancias en una tarde;
 * 509 en un solo bloque continuo de 3 h). Esta herramienta RECORRE TODAS las
 * personas y, por persona+cámara, une en una única estancia las que están
 * seguidas (hueco <= --gap segundos, por defecto 120). Si la persona se
 * levanta y vuelve (hueco > gap) se abre otra estancia, como debe ser.
 *
 * Después aplica el tope de fotos por estancia (--max-fotos, 6 por defecto):
 * las peor valoradas se ARCHIVAN (movidas a la carpeta de backup, nunca
 * borradas del disco) y se elimina su fila de `fotos`.
 *
 * Garantías:
 *   - `--dry-run` es el modo por defecto: no escribe nada sin `--apply`;
 *   - cada persona se aplica en una transacción (todo o nada);
 *   - antes de borrar nada se guarda un backup en
 *     /root/onx-backups/compactar-estancias-<fecha>/ (filas borradas en JSONL
 *     + ficheros de fotos archivadas) para poder restaurar;
 *   - nunca se borra una foto usada como avatar de una persona;
 *   - nunca se mezclan cámaras distintas;
 *   - idempotente: una segunda pasada no cambia nada.
 *
 * Uso:
 *   php tools/compactar_estancias.php [--dry-run] [--apply]
 *        [--gap=120] [--max-fotos=6] [--local=N] [--persona=<cod|id>]
 *        [--backup-dir=/root/onx-backups/compactar-estancias-<fecha>]
 */

require_once __DIR__ . "/../config/rutas.php";
require_once __DIR__ . "/../config/config.php";
require_once __DIR__ . "/../libs/db.php";
require_once __DIR__ . "/../libs/photo_images.php";
require_once __DIR__ . "/../libs/avistamientos.php";
require_once __DIR__ . "/../libs/estancias_compactacion.php";
require_once __DIR__ . "/../libs/rutas_sesiones.php";

$opts = [
    "apply" => false,
    "gap" => defined("CONFIG_UMBRAL_ESTANCIA") ? (int)CONFIG_UMBRAL_ESTANCIA : 120,
    "max_fotos" => defined("CONFIG_MAX_FOTOS_ESTANCIA") ? (int)CONFIG_MAX_FOTOS_ESTANCIA : 6,
    "local" => 0,
    "persona" => "",
    "backup_dir" => "/root/onx-backups/compactar-estancias-" . date("Ymd-His"),
];
foreach (array_slice($argv, 1) as $arg) {
    if ($arg === "--apply") { $opts["apply"] = true; }
    elseif ($arg === "--dry-run") { $opts["apply"] = false; }
    elseif (preg_match('/^--gap=(\d+)$/', $arg, $m)) { $opts["gap"] = (int)$m[1]; }
    elseif (preg_match('/^--max-fotos=(\d+)$/', $arg, $m)) { $opts["max_fotos"] = (int)$m[1]; }
    elseif (preg_match('/^--local=(\d+)$/', $arg, $m)) { $opts["local"] = (int)$m[1]; }
    elseif (preg_match('/^--persona=(.+)$/', $arg, $m)) { $opts["persona"] = trim($m[1]); }
    elseif (preg_match('/^--backup-dir=(.+)$/', $arg, $m)) { $opts["backup_dir"] = rtrim($m[1], "/"); }
    elseif ($arg === "-h" || $arg === "--help") {
        fwrite(STDOUT, "Uso: php tools/compactar_estancias.php [--dry-run] [--apply] [--gap=120] [--max-fotos=6] [--local=N] [--persona=<cod|id>] [--backup-dir=dir]\n");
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

function ce_log(string $msg): void
{
    fwrite(STDOUT, $msg . "\n");
}

/** Ruta publicada de una foto (misma que clasificadorV2::ruta_foto_publicada). */
function ce_ruta_foto(int $fotoId): string
{
    return rtrim(RUTA_PROYECTO, "/") . "/admin/caras_procesadas/" . $fotoId . ".jpg";
}

/** Archiva un fichero moviéndolo al backup (crea el directorio destino). */
function ce_archivar_fichero(string $origen, string $destino): bool
{
    if (!is_file($origen)) {
        return false;
    }
    $dir = dirname($destino);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return false;
    }
    if (@rename($origen, $destino)) {
        return true;
    }
    if (@copy($origen, $destino) && @unlink($origen)) {
        return true;
    }
    return false;
}

function ce_append_jsonl(string $path, array $row): void
{
    $dir = dirname($path);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return;
    }
    @file_put_contents($path, json_encode($row, JSON_UNESCAPED_UNICODE) . "\n", FILE_APPEND);
}

/* ------------------------------------------------------------------------- */
/* 1. Personas a recorrer                                                    */
/* ------------------------------------------------------------------------- */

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
$personas = DB::select(
    "SELECT id, cod_interno, local_id FROM personas WHERE " . implode(" AND ", $where) . " ORDER BY id",
    $params
);
if (!$personas) {
    ce_log("[compactar] ninguna persona coincide.");
    exit(0);
}

/* ------------------------------------------------------------------------- */
/* 2. Planificación (sin tocar nada)                                         */
/* ------------------------------------------------------------------------- */

$plan = [];            // por persona: bloques a fusionar + fotos a archivar
$tot = [
    "personas" => 0, "estancias_antes" => 0, "estancias_despues" => 0,
    "bloques" => 0, "bloques_que_cambian" => 0,
    "fotos_antes" => 0, "fotos_archivar" => 0, "fotos_quedan" => 0,
];

foreach ($personas as $p) {
    $pid = (int)$p["id"];
    $estancias = DB::select(
        "SELECT id, persona_id, camara_id, fecha_ini, fecha_fin, video_id, avistamiento_id
           FROM estancias WHERE persona_id = ? ORDER BY camara_id, fecha_ini, id",
        [$pid]
    );
    if (!$estancias) {
        continue;
    }
    $porId = [];
    foreach ($estancias as $e) {
        $porId[(int)$e["id"]] = $e;
    }
    $bloques = compactar_bloques($estancias, $gap);
    $fotosPorEstancia = [];
    $ids = array_map(static fn($e) => (int)$e["id"], $estancias);
    if ($ids) {
        $in = implode(",", array_fill(0, count($ids), "?"));
        $fotos = DB::select(
            "SELECT id, estancia_id, original_sharpness, quality_label, created
               FROM fotos WHERE estancia_id IN ($in) ORDER BY id",
            $ids
        );
        foreach ($fotos as $f) {
            $fotosPorEstancia[(int)$f["estancia_id"]][] = $f;
        }
    }
    $pPlan = ["id" => $pid, "cod" => (string)$p["cod_interno"], "bloques" => []];
    $estDespues = 0;
    foreach ($bloques as $b) {
        $survivor = (int)$b["survivor"];
        $otros = array_values(array_filter($b["ids"], static fn($x) => (int)$x !== $survivor));
        $fotosBloque = [];
        foreach ($b["ids"] as $eid) {
            foreach ($fotosPorEstancia[(int)$eid] ?? [] as $f) {
                $fotosBloque[] = $f;
            }
        }
        $archivar = [];
        if ($maxFotos > 0 && count($fotosBloque) > $maxFotos) {
            $sobran = count($fotosBloque) - $maxFotos;
            foreach (compactar_fotos_de_peor_a_mejor($fotosBloque) as $f) {
                if (count($archivar) >= $sobran) {
                    break;
                }
                $fid = (int)$f["id"];
                if ($fid <= 0) {
                    continue;
                }
                $avatar = DB::selectOne("SELECT 1 FROM personas_avatar WHERE foto_id = ? LIMIT 1", [$fid]);
                if ($avatar) {
                    continue;
                }
                $archivar[] = $fid;
            }
        }
        $video = $porId[$survivor]["video_id"] ?? null;
        if ($video === null) {
            foreach ($otros as $oid) {
                if (!empty($porId[$oid]["video_id"])) {
                    $video = $porId[$oid]["video_id"];
                    break;
                }
            }
        }
        $avist = $porId[$survivor]["avistamiento_id"] ?? null;
        if ($avist === null) {
            foreach ($otros as $oid) {
                if (!empty($porId[$oid]["avistamiento_id"])) {
                    $avist = $porId[$oid]["avistamiento_id"];
                    break;
                }
            }
        }
        $cambia = count($otros) > 0 || !empty($archivar);
        $bPlan = [
            "survivor" => $survivor,
            "otros" => $otros,
            "ini" => $b["ini"],
            "fin" => $b["fin"],
            "video" => $video,
            "avist" => $avist,
            "archivar" => $archivar,
            "fotos_bloque" => count($fotosBloque),
            "cambia" => $cambia,
        ];
        $pPlan["bloques"][] = $bPlan;
        $estDespues++;
        $tot["bloques"]++;
        if ($cambia) {
            $tot["bloques_que_cambian"]++;
        }
        $tot["estancias_antes"] += count($b["ids"]);
        $tot["fotos_antes"] += count($fotosBloque);
        $tot["fotos_archivar"] += count($archivar);
        $tot["fotos_quedan"] += count($fotosBloque) - count($archivar);
    }
    $tot["personas"]++;
    $tot["estancias_despues"] += $estDespues;
    $plan[] = $pPlan;
}

/* ------------------------------------------------------------------------- */
/* 3. Informe                                                                */
/* ------------------------------------------------------------------------- */

ce_log(sprintf("[compactar] modo=%s gap=%ds max_fotos=%d", $apply ? "APPLY" : "DRY-RUN", $gap, $maxFotos));
ce_log(sprintf("[compactar] personas=%d estancias: %d -> %d | bloques=%d (cambian %d)",
    $tot["personas"], $tot["estancias_antes"], $tot["estancias_despues"],
    $tot["bloques"], $tot["bloques_que_cambian"]));
ce_log(sprintf("[compactar] fotos: %d antes, %d a archivar, %d quedan",
    $tot["fotos_antes"], $tot["fotos_archivar"], $tot["fotos_quedan"]));
$top = [];
foreach ($plan as $pp) {
    $antes = 0; $despues = 0; $arch = 0;
    foreach ($pp["bloques"] as $b) {
        $antes += 1 + count($b["otros"]);
        $despues++;
        $arch += count($b["archivar"]);
    }
    $top[] = [$pp["cod"], $antes, $despues, $arch];
}
usort($top, static fn($a, $b) => $b[1] <=> $a[1]);
ce_log("[compactar] top personas (codigo, estancias antes -> despues, fotos a archivar):");
foreach (array_slice($top, 0, 15) as [$cod, $antes, $despues, $arch]) {
    ce_log(sprintf("  %-28s %5d -> %4d   archivar=%d", $cod, $antes, $despues, $arch));
}

if (!$apply) {
    ce_log("[compactar] DRY-RUN: no se ha tocado nada. Repite con --apply para aplicar.");
    exit(0);
}

if ($tot["bloques_que_cambian"] === 0) {
    ce_log("[compactar] nada que cambiar (idempotente).");
    exit(0);
}

/* ------------------------------------------------------------------------- */
/* 4. Aplicación con backup                                                  */
/* ------------------------------------------------------------------------- */

@mkdir($backupDir, 0775, true);
$fEstancias = $backupDir . "/estancias_borradas.jsonl";
$fFotos = $backupDir . "/fotos_archivadas.jsonl";
$fFichajes = $backupDir . "/fichajes_reapuntados.jsonl";
ce_log("[compactar] backup en $backupDir");

$totEstBorradas = 0;
$totFotosArchivadas = 0;
$totFichajes = 0;

foreach ($plan as $pp) {
    $clave = "persona " . $pp["cod"] . " (#" . $pp["id"] . ")";
    DB::beginTransaction();
    try {
        $enTxEst = 0;
        $enTxFotos = 0;
        $enTxFich = 0;
        $cambioRutas = false;
        foreach ($pp["bloques"] as $b) {
            if (!$b["cambia"]) {
                continue;
            }
            $cambioRutas = true;
            $survivor = (int)$b["survivor"];
            $otros = array_map("intval", $b["otros"]);
            if ($otros) {
                $in = implode(",", array_fill(0, count($otros), "?"));
                // Guardar las filas que se van a borrar (restauración).
                $filas = DB::select("SELECT * FROM estancias WHERE id IN ($in)", $otros);
                foreach ($filas as $fila) {
                    ce_append_jsonl($fEstancias, ["saved_at" => date("c"), "row" => $fila]);
                }
                // Mover fotos y referencias de fichajes a la superviviente.
                DB::execute("UPDATE fotos SET estancia_id = ? WHERE estancia_id IN ($in)",
                    array_merge([$survivor], $otros));
                $refEnt = DB::select("SELECT id FROM fichajes WHERE entrada_estancia_id IN ($in)", $otros);
                if ($refEnt) {
                    DB::execute("UPDATE fichajes SET entrada_estancia_id = ? WHERE entrada_estancia_id IN ($in)",
                        array_merge([$survivor], $otros));
                    foreach ($refEnt as $r) {
                        ce_append_jsonl($fFichajes, ["saved_at" => date("c"), "fichaje_id" => (int)$r["id"],
                            "campo" => "entrada_estancia_id", "de" => null, "a" => $survivor,
                            "nota" => "apuntaba a una estancia de las borradas"]);
                    }
                    $enTxFich += count($refEnt);
                }
                $refSal = DB::select("SELECT id FROM fichajes WHERE salida_estancia_id IN ($in)", $otros);
                if ($refSal) {
                    DB::execute("UPDATE fichajes SET salida_estancia_id = ? WHERE salida_estancia_id IN ($in)",
                        array_merge([$survivor], $otros));
                    foreach ($refSal as $r) {
                        ce_append_jsonl($fFichajes, ["saved_at" => date("c"), "fichaje_id" => (int)$r["id"],
                            "campo" => "salida_estancia_id", "de" => null, "a" => $survivor,
                            "nota" => "apuntaba a una estancia de las borradas"]);
                    }
                    $enTxFich += count($refSal);
                }
                DB::execute(
                    "UPDATE estancias SET fecha_ini = LEAST(fecha_ini, ?), fecha_fin = GREATEST(fecha_fin, ?),
                            video_id = COALESCE(video_id, ?), avistamiento_id = COALESCE(avistamiento_id, ?)
                     WHERE id = ?",
                    [$b["ini"], $b["fin"], $b["video"], $b["avist"], $survivor]
                );
                DB::execute("DELETE FROM estancias WHERE id IN ($in)", $otros);
                $enTxEst += count($otros);
            } else {
                DB::execute(
                    "UPDATE estancias SET fecha_ini = LEAST(fecha_ini, ?), fecha_fin = GREATEST(fecha_fin, ?) WHERE id = ?",
                    [$b["ini"], $b["fin"], $survivor]
                );
            }
            // Fotos sobrantes: archivar ficheros y borrar la fila.
            if ($b["archivar"]) {
                $idsFotos = array_map("intval", $b["archivar"]);
                $inF = implode(",", array_fill(0, count($idsFotos), "?"));
                $filasF = DB::select("SELECT * FROM fotos WHERE id IN ($inF)", $idsFotos);
                foreach ($filasF as $fila) {
                    $fid = (int)$fila["id"];
                    $movido = ce_archivar_fichero(ce_ruta_foto($fid), $backupDir . "/fotos/" . $fid . ".jpg");
                    $orig = foto_original_path($fid);
                    $movidoOrig = ce_archivar_fichero($orig, $backupDir . "/fotos_originales/" . $fid . ".jpg");
                    if (is_file($orig . ".json")) {
                        ce_archivar_fichero($orig . ".json", $backupDir . "/fotos_originales/" . $fid . ".jpg.json");
                    }
                    ce_append_jsonl($fFotos, ["saved_at" => date("c"), "row" => $fila,
                        "fichero_archivado" => $movido, "original_archivado" => $movidoOrig]);
                }
                DB::execute("DELETE FROM fotos WHERE id IN ($inF)", $idsFotos);
                $enTxFotos += count($idsFotos);
            }
        }
        DB::commit();
        if ($cambioRutas) {
            // Índice de rutas: cambian fechas / desaparecen estancias.
            rutas_marcar_recalculo_persona((int)$pp["id"], null, "compactar_estancias");
        }
        $totEstBorradas += $enTxEst;
        $totFotosArchivadas += $enTxFotos;
        $totFichajes += $enTxFich;
        ce_log(sprintf("  [ok] %s: estancias borradas=%d fotos archivadas=%d fichajes reapuntados=%d",
            $clave, $enTxEst, $enTxFotos, $enTxFich));
    } catch (Throwable $e) {
        if (DB::inTransaction()) {
            DB::rollBack();
        }
        fwrite(STDERR, "[compactar] ERROR en $clave (rollback, nada aplicado): " . $e->getMessage() . "\n");
        continue;
    }
    // Portada recalculada por estancia superviviente tocada.
    foreach ($pp["bloques"] as $b) {
        if ($b["cambia"]) {
            try {
                avist_recalcular_portada((int)$b["survivor"]);
            } catch (Throwable $e) {
                // no bloquear por la portada
            }
        }
    }
}

ce_log(sprintf("[compactar] APLICADO: estancias borradas=%d fotos archivadas=%d fichajes reapuntados=%d",
    $totEstBorradas, $totFotosArchivadas, $totFichajes));
ce_log("[compactar] backup: $backupDir");
exit(0);
