<?php

/* 
 * Clasificador V2 — p3: ingesta a BD (REFACTOR Fase 5: PDO).
 * Recorre `motor/caras/<local>/<cam>/<persona>/` y crea personas/estancias/fotos.
 * (El motor Python clasificador.py escribe las fotos clasificadas + face_enc_v2;
 * este daemon es el puente hacia la BD del panel.)
 */

require_once("config/rutas.php");
require_once("libs/db.php");
require_once("libs/accesos.php");
require_once("libs/fotos.php");
require_once("libs/fechas.php");
require_once("libs/vinculos.php");
require_once("libs/photo_audit.php");
require_once("libs/photo_ingest.php");
require_once("libs/photo_images.php");
require_once("libs/avistamientos.php");
require_once("libs/embudo.php");
require_once("libs/clasificador_backoff.php");
require_once(__DIR__ . "/libs/rutas_sesiones.php");

/**
 * Asegura el directorio runtime donde el panel sirve las fotos publicadas
 * (`admin/caras_procesadas/<foto_id>.jpg`). Es un directorio de DATOS
 * (gitignored): en una instalación limpia no existe y los `rename` fallaban
 * en silencio, dejando las fotos sin publicar (panel con imágenes rotas).
 */
function asegura_dir_fotos(): bool {
    $dir = rtrim(RUTA_PROYECTO, "/") . "/admin/caras_procesadas";
    if (!is_dir($dir)) {
        @mkdir($dir, 0755, true);
    }
    return is_dir($dir);
}

/** Ruta absoluta de destino de una foto publicada. */
function ruta_foto_publicada($foto_id): string {
    return rtrim(RUTA_PROYECTO, "/") . "/admin/caras_procesadas/" . (int)$foto_id . ".jpg";
}

$path = "motor/caras/";

while (true) {
    recorre_dir($path, 1);
    sleep(1);
}

function recorre_dir($path, $nivel) {
    // Estado por fichero (persistente entre pasadas del while(true)):
    //  - $fallos[ruta]       fallos consecutivos
    //  - $ultimo_fallo[ruta] ts del último fallo (backoff)
    //  - $ultimo_log[ruta]   ts del último error_log (rate-limit 1/min)
    static $fallos = [];
    static $ultimo_fallo = [];
    static $ultimo_log = [];
    // Racha de fallos de CONEXIÓN (2006/2013) sin ningún éxito entre medias; si
    // se alarga, el daemon se reinicia para reabrir conexión limpia.
    static $fallos_conexion = 0;
    static $ts_primer_fallo_conexion = 0;

    if (!is_dir($path)) {
        return;
    }
    $dir = opendir($path);
    if (!$dir) {
        return;
    }
    while (($elemento = readdir($dir)) !== false) {
        if ($elemento === "." || $elemento === "..") {
            continue;
        }
        $ruta = rtrim($path, "/") . "/" . $elemento;
        if (is_dir($ruta)) {
            switch ($nivel) {
                case 1:
                    $local_id = $elemento;
                    if ($local_id !== "aux" && $local_id !== "sinclasificar" && $local_id !== "inicial"
                        && $local_id !== "sinclasificar_videos" && $local_id !== "sinclasificar_bck_haycarasde2022") {
                        recorre_dir($ruta . "/", 2);
                    }
                    break;
                case 2:
                    recorre_dir($ruta . "/", 3);
                    break;
                case 3:
                    recorre_dir($ruta . "/", 4);
                    break;
                default:
                    break;
            }
        } else {
            $ahora = time();
            // Backoff: no reintentar en bucle caliente un fichero que acaba de
            // fallar (evita ~925 errores/min con la BD caída).
            if (!clasificador_debe_reintentar($ultimo_fallo[$ruta] ?? 0, $ahora)) {
                continue;
            }
            try {
                procesa_foto($ruta, $elemento);
                unset($fallos[$ruta], $ultimo_fallo[$ruta]);
                // Éxito real: la conexión funciona, se cierra la racha.
                $fallos_conexion = 0;
                $ts_primer_fallo_conexion = 0;
            } catch (Throwable $e) {
                // Un deadlock/error transitorio NO debe tumbar el daemon: el
                // fichero origen permanece (el rename no ocurrió) y se reintenta
                // tras el backoff; sin esto, un 40001 mataba el servicio.
                $ultimo_fallo[$ruta] = $ahora;

                // Fallo de CONEXIÓN (2006/2013): es infraestructura, no un
                // fichero irrecuperable. DB::conReintento ya intentó reconectar;
                // si aun así falla, la BD está caída o la conexión quedó muerta.
                if ($e instanceof PDOException && DB::esReconexionable($e->errorInfo)) {
                    // Descartar el PDO inservible: una conexión muerta no se
                    // arregla reintentando con ella (fue la causa del bloqueo).
                    DB::abortarConexion();

                    $fallos_conexion++;
                    if ($ts_primer_fallo_conexion <= 0) {
                        $ts_primer_fallo_conexion = $ahora;
                    }
                    if (clasificador_debe_reiniciar($fallos_conexion, $ts_primer_fallo_conexion, $ahora)) {
                        // Salir permite que systemd (Restart=always) arranque un
                        // proceso nuevo con conexión limpia, en lugar de quedar
                        // vivo pero sin guardar nada durante horas.
                        error_log(
                            "[clasificadorV2] {$fallos_conexion} fallos de conexión seguidos "
                            . "durante " . ($ahora - $ts_primer_fallo_conexion) . "s; "
                            . "reinicio para reabrir la conexión a la BD"
                        );
                        exit(1);
                    }

                    // El backoff se aplica igualmente (evita el bucle caliente),
                    // pero sin contar para cuarentena: si no, una caída global
                    // vaciaría motor/caras/ entera a fallidos.
                    $ultimo_fallo[$ruta] = $ahora;
                    clasificador_log_throttled(
                        $ultimo_log,
                        $ruta,
                        "[clasificadorV2] BD no disponible, reintento diferido de {$ruta}: " . $e->getMessage()
                    );
                    continue;
                }

                $decision = clasificador_decision_fallo($fallos[$ruta] ?? 0);
                $fallos[$ruta] = $decision["fallos"];

                if ($decision["accion"] === "cuarentena") {
                    // Tras N fallos el fichero deja de ser reintentable: se mueve
                    // a motor/caras/sinclasificar/<local>/fallidos/ (ignorado por
                    // el escáner) para no bloquear la ingesta del resto.
                    if (clasificador_cuarentena($ruta)) {
                        unset($fallos[$ruta], $ultimo_fallo[$ruta]);
                        clasificador_log_throttled(
                            $ultimo_log,
                            $ruta,
                            "[clasificadorV2] fichero en cuarentena tras {$decision['fallos']} fallos: {$ruta}"
                        );
                    } else {
                        clasificador_log_throttled(
                            $ultimo_log,
                            $ruta,
                            "[clasificadorV2] no se pudo mover a cuarentena {$ruta}: " . $e->getMessage()
                        );
                    }
                } else {
                    clasificador_log_throttled(
                        $ultimo_log,
                        $ruta,
                        "[clasificadorV2] fallo {$decision['fallos']}/" . CLASIF_MAX_FALLOS
                        . " procesando {$ruta}: " . $e->getMessage()
                    );
                }
            }
        }
    }
    closedir($dir);
}

/** Mueve un fichero irrecuperable a la cuarentena del escáner. */
function clasificador_cuarentena(string $ruta): bool {
    $dir = clasificador_dir_cuarentena($ruta, RUTA_PROYECTO);
    if ($dir === null) {
        return false;
    }
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return false;
    }
    // $ruta suele ser relativa ("motor/caras/..."): se resuelve contra el cwd
    // del daemon (raíz del proyecto). Si no existe, se prueba con RUTA_PROYECTO.
    $origen = $ruta;
    if (!is_file($origen)) {
        $abs = rtrim(RUTA_PROYECTO, "/") . "/" . ltrim($ruta, "/");
        if (is_file($abs)) {
            $origen = $abs;
        }
    }
    return @rename($origen, rtrim($dir, "/") . "/" . basename($ruta));
}

/** error_log como mucho una vez por fichero y ventana (anti-spam). */
function clasificador_log_throttled(array &$ultimoLog, string $clave, string $mensaje): void {
    $ahora = time();
    if (!clasificador_log_permitido($ultimoLog[$clave] ?? 0, $ahora)) {
        return;
    }
    $ultimoLog[$clave] = $ahora;
    error_log($mensaje);
}

function procesa_foto_hq($ruta, $elemento) {
    // $elemento = "<nombre>.jpg.hq". El "<nombre>.jpg" es el
    // `nombre_real_antesconversion` de la foto rápida ya publicada.
    $base = substr($elemento, 0, -3);   // quita ".hq"
    $foto = DB::selectOne(
        "SELECT id FROM fotos WHERE nombre_real_antesconversion = ? LIMIT 1",
        [$base]
    );
    if (!$foto) {
        // la foto rápida aún no se ha ingerido: reintentar en la siguiente pasada
        return;
    }
    if (is_file($ruta) && filesize($ruta) > 0) {
        asegura_dir_fotos();
        $dest = ruta_foto_publicada($foto["id"]);
        if (@rename($ruta, $dest)) {
            @chmod($dest, 0644);
            DB::execute("UPDATE fotos SET generada_hq = 1 WHERE id = ?", [(int)$foto["id"]]);
        } else {
            error_log("[clasificadorV2] no se pudo publicar la foto HQ " . (int)$foto["id"] . ": {$ruta} -> {$dest}");
        }
    }
}

function procesa_foto($ruta, $elemento) {
    // El worker escribe primero `<out>.hq.tmp.jpg` y luego hace os.replace a
    // `<out>.hq`. Nunca ingerir una extensión intermedia aunque el escaneo vea
    // el fichero entre ambas operaciones.
    if (!foto_ingestable_nombre($elemento)) {
        return;
    }
    // Fase HQ: "<nombre>.jpg.hq" es la versión mejorada (x4plus) de una foto
    // rápida ya publicada. Se aplica SOBREESCRIBIENDO la rápida (sin duplicar)
    // y marca generada_hq=1 para que el panel la "autonitida" sin recargar.
    if (substr($elemento, -3) === ".hq") {
        procesa_foto_hq($ruta, $elemento);
        return;
    }

    $aux = explode("/", $ruta);
    // motor/caras/<local>/<cam>/<persona>/<foto>
    $n = count($aux);
    if ($n < 5) {
        return;
    }
    $local_id = $aux[$n - 4];
    $camara_id = $aux[$n - 3];
    $persona = $aux[$n - 2];
    if ($camara_id === "C0") {
        $camara_id = "0";
    }

    $kk = explode("_", $elemento);
    $identificador_unico = str_replace(".jpg", "", $kk[count($kk) - 1]);

    // entrada/salida (nombres unidos con ----)
    $entrada = $elemento;
    $salida = $elemento;
    if (strpos($elemento, "----") !== false) {
        $aux2 = explode("----", $elemento);
        $entrada = $aux2[0] !== "" ? $aux2[0] : $aux2[1];
        $salida = $aux2[1];
    }

    $datos["entrada"] = extrae_datos($entrada);
    $datos["salida"] = extrae_datos($salida);
    if ($camara_id === "0") {
        $datos["entrada"]["fecha_completa_consegs"] = $datos["entrada"]["fecha_completa"];
        $datos["salida"]["fecha_completa_consegs"] = $datos["salida"]["fecha_completa"];
    }

    $persona = str_replace("'", "", $persona);

    // F4: si el motor Python dejó un sidecar de avistamiento junto al JPEG, la
    // ingesta la manda el sidecar (avistamiento + persona/estancia/foto) y no
    // la ruta clásica. Sin sidecar, todo sigue exactamente igual que antes.
    $sidecar = avist_leer_sidecar($ruta);
    if ($sidecar !== null) {
        if (procesa_foto_sidecar($sidecar, $ruta, $elemento, (string)$local_id, (string)$camara_id, (string)$identificador_unico, $datos)) {
            return;
        }
        // Sidecar presente pero no utilizable: se continúa con la ruta clásica.
    }

    // V4.12: 'sin_rostro' es una CARPETA de evidencia de pases sin identidad
    // resuelta, NO una persona. Si el sidecar no era utilizable, la ruta
    // clásica creaba una persona fantasma con cod_interno='sin_rostro' y su
    // estancia (caso real: persona 408, 29-dic 09:55). No se crea nunca.
    if (strtolower(trim((string)$persona)) === "sin_rostro") {
        error_log("[clasificadorV2] evidencia sin_rostro sin sidecar utilizable: no se crea persona ($elemento)");
        return;
    }

    $p = DB::selectOne("SELECT id FROM personas WHERE cod_interno = ?", [$persona]);
    if (!$p) {
        // persona nueva
        $persona_id = DB::insert("INSERT INTO personas (local_id, cod_interno) VALUES (?, ?)", [$local_id, $persona]);
        $estancia_id = DB::insert(
            "INSERT INTO estancias (persona_id, camara_id, fecha_ini, fecha_fin) VALUES (?, ?, ?, ?)",
            [$persona_id, $camara_id, $datos["entrada"]["fecha_completa_consegs"], $datos["salida"]["fecha_completa_consegs"]]
        );
        if ($camara_id !== "0") {
            accesos_hook_estancia_nueva($camara_id, $local_id);
        }
        rutas_marcar_recalculo((int)$local_id, (int)$persona_id, null, "clasificador_estancia");
    } else {
        $persona_id = $p["id"];

        $entrada = $datos["entrada"]["fecha_completa_consegs"];
        $salida = $datos["salida"]["fecha_completa_consegs"];
        // 2026-12-21: la estancia es CONTINUA por SOLAPE con la ventana
        // [entrada - umbral, salida + umbral], no solo si `fecha_fin <= entrada`.
        // Antes, con fotos que llegan desordenadas o se solapan (varios clips a
        // la vez), la estancia ya había avanzado, la condición fallaba y se
        // abría otra de la misma persona/cámara (326 estancias de 0 s y 619 de
        // una persona en 6 h en ojos).
        $ventana_ini = date("Y-m-d H:i:s", strtotime("-" . CONFIG_UMBRAL_ESTANCIA . " second", strtotime($entrada)));
        $ventana_fin = date("Y-m-d H:i:s", strtotime("+" . CONFIG_UMBRAL_ESTANCIA . " second", strtotime($salida)));

        // 2026-12-04: el filtro por `persona_id` es IMPRESCINDIBLE. Sin él,
        // con dos personas delante de la misma cámara la foto de una se
        // colgaba de la estancia de la otra (y el borrado de duplicados de
        // abajo podía eliminar la foto correcta): era la causa de las caras
        // infiltradas en álbumes ajenos (cam 16 juanra/josue, etc.).
        $est = DB::selectOne(
            "SELECT id, fecha_fin FROM estancias
             WHERE persona_id = ? AND camara_id = ?
               AND fecha_ini <= ? AND fecha_fin >= ?
             ORDER BY fecha_fin DESC, id DESC LIMIT 1",
            [$persona_id, $camara_id, $ventana_fin, $ventana_ini]
        );
        if ($est) {
            // Ampliar la estancia (ya filtrada por persona). F4: NO se borran
            // fotos; la portada se recalcula al insertar (ver avist_recalcular_portada).
            DB::execute(
                "UPDATE estancias SET fecha_ini = LEAST(fecha_ini, ?), fecha_fin = GREATEST(fecha_fin, ?) WHERE id = ?",
                [$entrada, $salida, $est["id"]]
            );
            $estancia_id = $est["id"];
            rutas_marcar_recalculo((int)$local_id, (int)$persona_id, null, "clasificador_estancia");
        } else {
            $estancia_id = DB::insert(
                "INSERT INTO estancias (persona_id, camara_id, fecha_ini, fecha_fin) VALUES (?, ?, ?, ?)",
                [$persona_id, $camara_id, $datos["entrada"]["fecha_completa_consegs"], $datos["salida"]["fecha_completa_consegs"]]
            );
            if ($camara_id !== "0") {
                accesos_hook_estancia_nueva($camara_id, $local_id);
            }
            rutas_marcar_recalculo((int)$local_id, (int)$persona_id, null, "clasificador_estancia");
        }
    }

    // Enlace inmediato de la estancia con su vídeo de movimiento (misma cámara + solape).
    // El daemon vinculador.php (libs/vinculos.php) es la red de seguridad/backfill.
    vinculos_vincular_estancia(
        ["id" => $estancia_id, "camara_id" => $camara_id,
         "fecha_ini" => $datos["entrada"]["fecha_completa_consegs"],
         "fecha_fin" => $datos["salida"]["fecha_completa_consegs"]],
        (int)CONFIG_VINCULO_MARGEN_SEGS
    );

    // Instante REAL de captura (la ficha ordena por captured_at, no por id/created).
    $captured_at = foto_captured_at_desde_nombre($elemento)
        ?? ($datos["entrada"]["fecha_completa_consegs"] ?? null);
    $foto_id = DB::insert(
        "INSERT INTO fotos (estancia_id, nombre_real_antesconversion, identificador_unico, captured_at) VALUES (?, ?, ?, ?)",
        [$estancia_id, $elemento, $identificador_unico, $captured_at]
    );
    // Publica el crop antes de consumir el sidecar: si la publicación falla, se
    // descarta la fila recién creada y se reintenta en la siguiente pasada (así
    // nunca quedan filas `fotos` sin fichero, que rompen las miniaturas del panel).
    asegura_dir_fotos();
    $dest = ruta_foto_publicada($foto_id);
    if (!@rename($ruta, $dest)) {
        DB::execute("DELETE FROM fotos WHERE id = ?", [(int)$foto_id]);
        error_log("[clasificadorV2] no se pudo publicar la foto {$foto_id}: {$ruta} -> {$dest}");
        return;
    }
    @chmod($dest, 0644);
    if (!ingest_photo_original((int)$foto_id, $identificador_unico, (string)$local_id, (string)$camara_id)) {
        // El crop ya está publicado; el frame completo falta. No se bloquea el alta
        // pero queda trazado para recuperarlo con tools/backfill_frames.php.
        error_log("[clasificadorV2] frame original no publicado foto={$foto_id} corr={$identificador_unico}");
    }
    // identificador_unico is the classifier-generated correlation id. The audit
    // sidecar was produced before the INSERT; consume it once fotos.id + fichero existen.
    ingest_photo_audit((int)$foto_id, $identificador_unico, (string)$local_id, (string)$camara_id);

    // F4: ahora que el audit puede haber rellenado `original_sharpness` y
    // `quality_label`, se recalcula la portada con la métrica real.
    if ((int)$estancia_id > 0) {
        avist_recalcular_portada((int)$estancia_id);
        // 2026-12-21: tope de fotos por estancia (conserva las mejores).
        avist_cuota_fotos((int)$estancia_id);
    }

    // P0/WS1: latencia end-to-end (fotograma -> foto publicada en BD). El instante
    // del fotograma viene en el nombre del fichero (fecha_completa_consegs).
    $frame_ts = strtotime((string)($datos["entrada"]["fecha_completa_consegs"] ?? ""));
    if ($frame_ts) {
        embudo_log_latencia($local_id, "bd", [
            "cam" => (string)$camara_id,
            "foto_id" => (int)$foto_id,
            "frame_ts" => $frame_ts,
            "e2e_s" => round(microtime(true) - $frame_ts, 3),
        ]);
    }
}

/**
 * Ingesta guiada por sidecar (F4). Devuelve true si el sidecar quedó consumido
 * (aunque la publicación fallara y se reintente), false si no era utilizable
 * (el llamador debe seguir con la ruta clásica).
 *
 * Atomicidad: las filas se crean dentro de una transacción; el JPEG se mueve
 * antes del commit. Si el rename falla -> rollback (no quedan filas); si el
 * commit falla -> se devuelve el fichero a su origen y se propaga el error.
 */
function procesa_foto_sidecar(
    array $sidecar,
    string $ruta,
    string $elemento,
    string $local_id,
    string $camara_id,
    string $identificador_unico,
    array $datos
): bool {
    $foto_id = null;
    $tx = false;
    $dest = "";
    try {
        if (!DB::inTransaction()) {
            DB::beginTransaction();
            $tx = true;
        }
        $avist_id = avist_ingestar($sidecar, $ruta, $local_id, $camara_id, $foto_id);
        if ($avist_id === null || $foto_id === null) {
            if ($tx) {
                DB::rollBack();
            }
            return false;
        }

        asegura_dir_fotos();
        $dest = ruta_foto_publicada($foto_id);
        if (!@rename($ruta, $dest)) {
            if ($tx) {
                DB::rollBack();
            }
            error_log("[clasificadorV2] no se pudo publicar la foto {$foto_id}: {$ruta} -> {$dest}");
            return true;
        }
        @chmod($dest, 0644);

        if ($tx) {
            try {
                DB::commit();
            } catch (Throwable $e) {
                // El fichero ya está publicado pero sin fila: se devuelve al
                // origen para que el reintento lo vuelva a intentar completo.
                @rename($dest, $ruta);
                if (DB::inTransaction()) {
                    DB::rollBack();
                }
                throw $e;
            }
        }
    } catch (Throwable $e) {
        if ($tx && DB::inTransaction()) {
            DB::rollBack();
        }
        throw $e;
    }

    if (!ingest_photo_original((int)$foto_id, $identificador_unico, $local_id, $camara_id)) {
        error_log("[clasificadorV2] frame original no publicado foto={$foto_id} corr={$identificador_unico}");
    }
    ingest_photo_audit((int)$foto_id, $identificador_unico, $local_id, $camara_id);
    // Spec 41: el sidecar ya está persistido en `avistamientos`. Se archiva
    // junto a la evidencia para no dejar huérfanos en motor/caras (el escáner
    // ignora .json, pero acumularlos ensucia el árbol y confunde al depurar).
    avist_archivar_sidecar($ruta, $local_id, (string)$foto_id);

    $fila = DB::selectOne("SELECT estancia_id FROM fotos WHERE id = ?", [(int)$foto_id]);
    $estancia_id = $fila ? (int)$fila["estancia_id"] : 0;
    if ($estancia_id > 0) {
        // Enlace con el vídeo de movimiento (misma cámara + solape), igual que
        // la ruta clásica. El vinculador sigue siendo la red de seguridad.
        $ini = avist_dt($sidecar["ts_ini"] ?? null)
            ?? (string)($datos["entrada"]["fecha_completa_consegs"] ?? date("Y-m-d H:i:s"));
        $fin = avist_dt($sidecar["ts_fin"] ?? null) ?? $ini;
        vinculos_vincular_estancia(
            ["id" => $estancia_id, "camara_id" => $camara_id,
             "fecha_ini" => $ini, "fecha_fin" => $fin],
            (int)CONFIG_VINCULO_MARGEN_SEGS
        );
        // Recalcular tras el audit (que rellena sharpness/quality de esta foto).
        avist_recalcular_portada($estancia_id);
    }

    $frame_ts = strtotime((string)($datos["entrada"]["fecha_completa_consegs"] ?? ""));
    if ($frame_ts) {
        embudo_log_latencia($local_id, "bd", [
            "cam" => $camara_id,
            "foto_id" => (int)$foto_id,
            "frame_ts" => $frame_ts,
            "e2e_s" => round(microtime(true) - $frame_ts, 3),
        ]);
    }
    return true;
}

function extrae_datos($file) {
    $return = [];
    $file = str_replace(".jpg", "", $file);
    $file = str_replace(".avi", "", $file);

    $aux = explode("_", $file);
    if (count($aux) < 4) {
        return ["fecha_completa" => date("Y-m-d H:i:s"), "fecha_completa_consegs" => date("Y-m-d H:i:s")];
    }
    $return["camara_id"] = $aux[0];
    $return["fecha"] = $aux[1];

    $aux2 = explode(".", $aux[2]);
    $return["hora"] = $aux2[0];

    $aux2 = explode(".", $aux[3]);
    $return["segundos"] = $aux2[0];

    $return["fecha_completa"] = $return["fecha"] . " " . $return["hora"];
    $fecha_foto = strtotime("+" . $return["segundos"] . " second", strtotime($return["fecha_completa"]));
    $return["fecha_completa_consegs"] = date("Y-m-d H:i:s", $fecha_foto);

    return $return;
}
