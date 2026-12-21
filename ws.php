<?php

/* 
 * Webservice — ws.php (REFACTOR Fase 4a).
 * Acceso a BD con PDO + prepared statements (B9). Contrato compatible con el motor.
 * Se llama por CLI (`php ws.php <accion> [args...]`) o HTTP GET (`?accion=...&...`).
 */

error_reporting(0);
ini_set('display_errors', '0');

require_once("config/rutas.php");
require_once("libs/db.php");
require_once("libs/accesos.php");
require_once("libs/alarmas.php");
require_once("libs/embudo.php");

// acción desde GET o argv[1]
$accion = $_GET["accion"] ?? ($argv[1] ?? "");

function arg($i) {
    global $argv;
    return $argv[$i] ?? null;
}

$return = ["cod" => "200", "resp" => "", "valores" => ""];

switch ($accion) {
    case "consultar":
        // solo lo usa capturador.php (tabla=camaras). Whitelist + condición parametrizada.
        $tabla = $_GET["tabla"] ?? "";
        $condicion = urldecode($_GET["condicion"] ?? "");
        $orden = urldecode($_GET["orden"] ?? "id asc");

        $tablas_ok = ["camaras", "locales", "lineas", "personas", "estancias", "fotos", "nodos", "cruces_lineas"];
        if (!in_array($tabla, $tablas_ok, true)) {
            $return["cod"] = "400";
            $return["resp"] = "Tabla no permitida";
            break;
        }
        list($where, $params) = parse_condicion($condicion);
        if ($where === false) {
            $return["cod"] = "400";
            $return["resp"] = "Condición no permitida";
            break;
        }
        if (!preg_match('/^[a-zA-Z_][a-zA-Z0-9_]*(\.`?[a-zA-Z_][a-zA-Z0-9_]*`?)?(\s+(asc|desc))?(\s*,\s*[a-zA-Z_][a-zA-Z0-9_]*(\s+(asc|desc))?)*$/', $orden)) {
            $return["cod"] = "400";
            $return["resp"] = "Orden no permitido";
            break;
        }
        $valores = DB::select("SELECT * FROM `$tabla`" . $where . " ORDER BY " . $orden, $params);
        $return["cod"] = "200";
        $return["valores"] = $valores;
        if (!$valores) {
            $return["resp"] = "No hay datos consultados";
        }
        break;

    case "nombreunico":
    case "fotos_identificadorunico":
        // código único de 25 caracteres
        echo generar_codigo_unico($accion === "nombreunico" ? "personas" : "fotos",
                                  $accion === "nombreunico" ? "cod_interno" : "identificador_unico");
        exit;

    case "listado_fotos_persona":
        // Barrido de fotos cruzadas (motor/detectar_fotos_cruzadas.py): por cada
        // foto del local, la persona asignada en BD (vía estancia) + cod_interno.
        // Solo lectura; JSON. Uso: php ws.php listado_fotos_persona <local_id>
        $local_id = (string) arg(2);
        $rows = DB::select(
            "SELECT f.id AS foto_id, e.persona_id, p.cod_interno, e.camara_id
             FROM fotos f
             JOIN estancias e ON e.id = f.estancia_id
             JOIN personas p ON p.id = e.persona_id
             WHERE p.local_id = ?
             ORDER BY f.id",
            [$local_id]
        );
        echo json_encode($rows);
        exit;

    case "listado_lineas":
        $camara_id = (int) arg(2);
        $ids = array_column(DB::select("SELECT id FROM lineas WHERE camara_id = ?", [$camara_id]), "id");
        echo implode(",", $ids);
        exit;

    case "coordenadas_linea":
        $linea_id = (int) arg(2);
        $l = DB::selectOne("SELECT x1, y1, x2, y2 FROM lineas WHERE id = ?", [$linea_id]);
        if ($l) {
            echo $l["x1"] . "," . $l["y1"] . "," . $l["x2"] . "," . $l["y2"];
        }
        exit;

    case "listado_camaras_bench":
        // Solo para el banco de pruebas offline (motor/scripts/stream_bench/build_bench.py):
        // devuelve id, nombre y URL RTSP de las cámaras activas. La URL lleva credenciales,
        // así que solo imprime a stdout del operador (igual que cualquier acción por CLI).
        // Mismo filtro que capturador.php: cámaras reales (sistema=0) encendidas.
        // Filtro opcional por local (multi-local, spec 47): `php ws.php
        // listado_camaras_bench <local_id>` aísla la captura de un solo local.
        $local_filtro = (int) (arg(2) ?? 0);
        $sql = "SELECT id, descripcion, url_conexion, local_id, fps, segundos_analizar,
                    porcentaje_mov, dontCare, sensibilidad, maximo_videos,
                    seg_antes, seg_despues, threshold, blur, dilate, redimesionframe
             FROM camaras WHERE sistema = 0 AND encendida = 1";
        if ($local_filtro > 0) {
            $rows = DB::select($sql . " AND local_id = ? ORDER BY id", [$local_filtro]);
        } else {
            $rows = DB::select($sql . " ORDER BY id");
        }
        $out = [];
        foreach ($rows as $r) {
            $url = (string) $r["url_conexion"];
            $out[] = [
                "cam" => (string) $r["id"],
                "nombre" => (string) $r["descripcion"],
                "url_conexion" => $url,
                // URL sin credenciales, para manifests y logs
                "url_publica" => preg_replace('#^(rtsp://)[^@/]+@#i', '$1', $url),
                "local_id" => (int) $r["local_id"],
                "fps" => (int) $r["fps"],
                "segundos_analizar" => (int) $r["segundos_analizar"],
                "porcentaje_mov" => (int) $r["porcentaje_mov"],
                "dontCare" => (int) $r["dontCare"],
                "sensibilidad" => (int) $r["sensibilidad"],
                "maximo_videos" => (int) $r["maximo_videos"],
                "redimesionframe" => (int) $r["redimesionframe"],
                "seg_antes" => $r["seg_antes"] !== null ? (float) $r["seg_antes"] : null,
                "seg_despues" => $r["seg_despues"] !== null ? (float) $r["seg_despues"] : null,
                "threshold" => $r["threshold"] !== null ? (int) $r["threshold"] : null,
                "blur" => $r["blur"] !== null ? (int) $r["blur"] : null,
                "dilate" => $r["dilate"] !== null ? (int) $r["dilate"] : null,
                "lineas" => array_map("intval", array_column(
                    DB::select("SELECT id FROM lineas WHERE camara_id = ?", [$r["id"]]), "id")),
            ];
        }
        echo json_encode($out, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        exit;

    case "metricas_clasico":
        // V4.6 F10/A02: metricas REALES y de solo lectura del pipeline clasico
        // (p. ej. instancia ojos). Devuelve conteos agregados por local; nunca
        // imagenes, vectores ni credenciales. Uso: php ws.php metricas_clasico <local_id>
        $local_id = (string) (arg(2) ?? "1");
        $out = ["local_id" => $local_id, "fotos" => 0, "personas" => 0,
                "estancias" => 0, "avistamientos" => 0,
                "ultima_foto_epoch" => null];
        try {
            $r = DB::selectOne(
                "SELECT COUNT(*) AS n FROM personas WHERE local_id = ? AND estado <> 'fusionada'",
                [$local_id]);
            $out["personas"] = (int) ($r["n"] ?? 0);
        } catch (Throwable $e) { }
        try {
            $r = DB::selectOne(
                "SELECT COUNT(*) AS n FROM estancias e JOIN personas p ON p.id = e.persona_id WHERE p.local_id = ?",
                [$local_id]);
            $out["estancias"] = (int) ($r["n"] ?? 0);
        } catch (Throwable $e) { }
        try {
            $r = DB::selectOne(
                "SELECT COUNT(*) AS n FROM fotos f JOIN estancias e ON e.id = f.estancia_id JOIN personas p ON p.id = e.persona_id WHERE p.local_id = ?",
                [$local_id]);
            $out["fotos"] = (int) ($r["n"] ?? 0);
        } catch (Throwable $e) { }
        try {
            $r = DB::selectOne(
                "SELECT COUNT(*) AS n, UNIX_TIMESTAMP(MAX(created)) AS t FROM avistamientos WHERE local_id = ?",
                [$local_id]);
            $out["avistamientos"] = (int) ($r["n"] ?? 0);
            if ($r && $r["t"] !== null) { $out["ultima_foto_epoch"] = (float) $r["t"]; }
        } catch (Throwable $e) { }
        echo json_encode($out, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        exit;

    case "local_id_por_nombre":
        // Resuelve el id numérico de un local por su nombre (multi-local, spec 47).
        // Permite arrancar un servicio de captura por local sin fijar el id en
        // la unit del sistema (el id es dato, no código). Sale 0 si no existe.
        $nombre = (string) (arg(2) ?? "");
        $row = $nombre !== ""
            ? DB::selectOne("SELECT id FROM locales WHERE nombre = ? LIMIT 1", [$nombre])
            : null;
        echo (int) ($row["id"] ?? 0);
        exit;

    case "calib_camaras":
        // Overrides de reconocimiento POR CÁMARA (columna `camaras.calib`,
        // docs/specs/31). Lo consume el motor (motor/core/camara_calib.py) para
        // resolver tamaño de cara, pose (pitch), nitidez y pistas de cada cámara.
        // Solo lectura; devuelve {camera_id: {clave: valor}} de las cámaras activas.
        $rows = [];
        try {
            $rows = DB::select(
                "SELECT id, calib FROM camaras WHERE encendida = 1 ORDER BY id"
            );
        } catch (Throwable $e) {
            // Columna aún no migrada en esta BD: sin overrides (todo global).
            $rows = [];
        }
        $out = [];
        foreach ($rows as $r) {
            if ($r["calib"] === null || $r["calib"] === "") {
                continue;
            }
            $data = json_decode((string) $r["calib"], true);
            if (is_array($data) && $data) {
                $out[(string) $r["id"]] = $data;
            }
        }
        echo json_encode($out, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        exit;

    case "lineas_identificadorunico":
        echo generar_codigo_unico("cruces_lineas", "identificador");
        exit;

    case "guarda_cruce":
        $linea_id = (int) arg(2);
        $fecha = (string) arg(3);
        $direccion = (int) arg(4);
        $x_cruce = (int) arg(5);
        $y_cruce = (int) arg(6);
        $identificador = (string) arg(7);
        DB::insert("INSERT INTO cruces_lineas (linea_id, fecha, direccion, x_cruce, y_cruce, identificador) VALUES (?, ?, ?, ?, ?, ?)",
                   [$linea_id, $fecha, $direccion, $x_cruce, $y_cruce, $identificador]);
        accesos_hook_cruce_nuevo($linea_id, $direccion);
        break;

    case "guarda_cruce_v2":
        // Contrato enriquecido (asociación conservadora cruce↔persona).
        // argv: linea_id, fecha, direccion, x, y, identificador, capture_ts(epoch),
        //       event_id, frame_idx, body_track_key, x1n, y1n, x2n, y2n
        $linea_id = (int) arg(2);
        $fecha = (string) arg(3);
        $direccion = (int) arg(4);
        $x_cruce = (int) arg(5);
        $y_cruce = (int) arg(6);
        $identificador = (string) arg(7);
        $capture = arg(8);
        $event_id = arg(9);
        $frame_idx = arg(10);
        $body_track = arg(11);
        $bx1 = arg(12); $by1 = arg(13); $bx2 = arg(14); $by2 = arg(15);

        $capture_ts = null;
        if (is_numeric($capture) && (float)$capture > 0) {
            $seg = (int)floor((float)$capture);
            $ms = (int)round(((float)$capture - $seg) * 1000);
            if ($ms >= 1000) { $seg++; $ms -= 1000; }
            $capture_ts = date("Y-m-d H:i:s", $seg) . sprintf(".%03d", $ms);
        }
        $bbox = null;
        if (is_numeric($bx1) && is_numeric($by1) && is_numeric($bx2) && is_numeric($by2)) {
            $fx1 = (float)$bx1; $fy1 = (float)$by1; $fx2 = (float)$bx2; $fy2 = (float)$by2;
            if ($fx2 > $fx1 && $fy2 > $fy1) {
                $bbox = [$fx1, $fy1, $fx2, $fy2];
            }
        }
        $track = is_string($body_track) ? trim($body_track) : "";
        $evt = is_string($event_id) ? trim($event_id) : "";
        $fidx = is_numeric($frame_idx) ? (int)$frame_idx : null;

        $cruce_nuevo_id = DB::insert(
            "INSERT INTO cruces_lineas
                (linea_id, fecha, direccion, x_cruce, y_cruce, identificador,
                 capture_ts, event_id, frame_idx, body_track_key,
                 body_x1_norm, body_y1_norm, body_x2_norm, body_y2_norm,
                 estado_asociacion)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pendiente')",
            [$linea_id, $fecha, $direccion, $x_cruce, $y_cruce, $identificador,
             $capture_ts, $evt !== "" ? $evt : null, $fidx,
             $track !== "" ? substr($track, 0, 191) : null,
             $bbox[0] ?? null, $bbox[1] ?? null, $bbox[2] ?? null, $bbox[3] ?? null]
        );
        if ($cruce_nuevo_id > 0) {
            accesos_hook_cruce_nuevo($linea_id, $direccion);
        }
        break;

    case "guardar_video":
        // argv: local_id, camara_id, nombre, ruta, fecha_ini, fecha_fin, duracion, peso, fps, ancho, alto [, poster]
        // Idempotente: si el MP4 ya está registrado (misma cámara + nombre) se devuelve su id
        // sin insertar de nuevo. Evita duplicados en `videos` cuando archiva_video.py se
        // reintenta (marcador limpiado como huérfano y relanzado con el mismo origen).
        $ya = DB::selectOne(
            "SELECT id FROM videos WHERE camara_id = ? AND nombre = ?",
            [(int) arg(3), (string) arg(4)]
        );
        if ($ya) {
            echo (string) (int) $ya["id"];
            exit;
        }
        $video_id = DB::insert(
            "INSERT INTO videos (local_id, camara_id, nombre, ruta, fecha_ini, fecha_fin, duracion, peso, fps, ancho, alto, poster)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(int) arg(2), (int) arg(3), (string) arg(4), (string) arg(5),
             (string) arg(6), (string) arg(7), (float) arg(8), (int) arg(9),
             (float) arg(10), (int) arg(11), (int) arg(12), (string) (arg(13) ?? "")]
        );
        echo $video_id;
        exit;

    case "video_info":
        // devuelve la fila de `videos` (JSON) por id
        $v = DB::selectOne("SELECT * FROM videos WHERE id = ?", [(int) arg(2)]);
        echo json_encode($v);
        exit;

    case "camaras_activas":
        // Cámaras encendidas (sistema=0) para vigilar la deriva (motor/vigilar_deriva.py).
        // Solo id + descripción + url_conexion (necesaria para capturar); nunca se loguea.
        $local_id_f = (int) arg(2);
        if ($local_id_f > 0) {
            $valores = DB::select(
                "SELECT id, descripcion, url_conexion FROM camaras WHERE sistema = 0 AND encendida = 1 AND local_id = ? ORDER BY id ASC",
                [$local_id_f]
            );
        } else {
            $valores = DB::select(
                "SELECT id, descripcion, url_conexion FROM camaras WHERE sistema = 0 AND encendida = 1 ORDER BY id ASC"
            );
        }
        echo json_encode($valores);
        exit;

    case "listado_videos":
        // argv: local_id [camara_id] [desde] [hasta] [limite]
        $v_where = ["local_id = ?"];
        $v_params = [(int) arg(2)];
        $cam_f = (int) (arg(3) ?? 0);
        if ($cam_f > 0) { $v_where[] = "camara_id = ?"; $v_params[] = $cam_f; }
        $desde_f = (string) (arg(4) ?? "");
        if ($desde_f !== "") { $v_where[] = "fecha_ini >= ?"; $v_params[] = $desde_f; }
        $hasta_f = (string) (arg(5) ?? "");
        if ($hasta_f !== "") { $v_where[] = "fecha_ini <= ?"; $v_params[] = $hasta_f; }
        $limite = min(500, max(1, (int) (arg(6) ?? 200)));
        $videos = DB::select(
            "SELECT * FROM videos WHERE " . implode(" AND ", $v_where) . " ORDER BY fecha_ini DESC LIMIT " . $limite,
            $v_params
        );
        echo json_encode($videos);
        exit;

    case "listado_videos_antiguos":
        // argv: dias  -> filas (id, ruta, poster) más antiguas que N días (para purgar)
        $dias = max(1, (int) arg(2));
        $rows = DB::select(
            "SELECT id, ruta, poster FROM videos WHERE fecha_ini < (NOW() - INTERVAL ? DAY) ORDER BY fecha_ini ASC LIMIT 500",
            [$dias]
        );
        echo json_encode($rows);
        exit;

    case "borrar_videos":
        // argv: id1,id2,...  -> borra las filas de `videos` indicadas (los ficheros los borra el llamante)
        $ids = [];
        foreach (explode(",", (string) (arg(2) ?? "")) as $id_raw) {
            $id_v = (int) trim($id_raw);
            if ($id_v > 0) { $ids[] = $id_v; }
        }
        if (!$ids) {
            echo "0";
            break;
        }
        $marks = implode(",", array_fill(0, count($ids), "?"));
        $n = DB::execute("DELETE FROM videos WHERE id IN (" . $marks . ")", $ids);
        echo (string) $n;
        break;

    case "alarma_estado":
        // Estado de vigilancia de una cámara (lo consulta guarda_movimientosV3.py).
        // Params: local_id, camara_id (HTTP GET o CLI argv) -> {"ok":bool,"armada":bool,"boost":bool}
        $estado = alarma_estado(
            (int)($_GET["local_id"] ?? arg(2) ?? 0),
            (int)($_GET["camara_id"] ?? arg(3) ?? 0)
        );
        echo json_encode($estado);
        exit;

    case "alarma_disparar":
        // Dispara una alarma (movimiento detectado estando armado).
        // Params: local_id, camara_id (HTTP GET o CLI argv) -> {"ok":bool,"id":int,"nueva":bool,"escalada":bool}
        $disparo = alarma_disparar(
            (int)($_GET["local_id"] ?? arg(2) ?? 0),
            (int)($_GET["camara_id"] ?? arg(3) ?? 0)
        );
        echo json_encode($disparo);
        exit;

    case "embudo_datos":
        // Fase 0 (recall): conteos de BD para el embudo (motor/embudo.py).
        // argv/GET: local_id [desde YYYY-MM-DD] -> JSON con cruces, estancias,
        // personas, videos y desglose por cámara. Solo lectura.
        $local_f = (int)($_GET["local_id"] ?? arg(2) ?? 0);
        $desde_f = (string)($_GET["desde"] ?? arg(3) ?? "");
        $filtro_cruce = $desde_f !== "" ? " AND c.fecha >= ?" : "";
        $filtro_est = $desde_f !== "" ? " AND e.fecha_ini >= ?" : "";
        $filtro_vid = $desde_f !== "" ? " AND fecha_ini >= ?" : "";
        $p_cruce = $desde_f !== "" ? [$local_f, $desde_f] : [$local_f];
        $p_est = $desde_f !== "" ? [$local_f, $desde_f] : [$local_f];
        $p_vid = $desde_f !== "" ? [$local_f, $desde_f] : [$local_f];

        $cruces = (int)(DB::selectOne(
            "SELECT COUNT(*) AS n FROM cruces_lineas c
             JOIN lineas l ON l.id = c.linea_id
             JOIN camaras ca ON ca.id = l.camara_id
             WHERE ca.local_id = ?" . $filtro_cruce,
            $p_cruce
        )["n"] ?? 0);
        $estancias = (int)(DB::selectOne(
            "SELECT COUNT(*) AS n FROM estancias e
             JOIN camaras ca ON ca.id = e.camara_id
             WHERE ca.local_id = ?" . $filtro_est,
            $p_est
        )["n"] ?? 0);
        $personas = (int)(DB::selectOne(
            "SELECT COUNT(*) AS n FROM personas WHERE local_id = ?", [$local_f]
        )["n"] ?? 0);
        $videos = (int)(DB::selectOne(
            "SELECT COUNT(*) AS n FROM videos WHERE local_id = ?" . $filtro_vid,
            $p_vid
        )["n"] ?? 0);

        $por_camara = [];
        $rows_c = DB::select(
            "SELECT l.camara_id AS cam, COUNT(*) AS n FROM cruces_lineas c
             JOIN lineas l ON l.id = c.linea_id
             JOIN camaras ca ON ca.id = l.camara_id
             WHERE ca.local_id = ?" . $filtro_cruce . "
             GROUP BY l.camara_id",
            $p_cruce
        );
        foreach ($rows_c as $r) {
            $por_camara[(string)$r["cam"]] = ["cruces" => (int)$r["n"], "estancias" => 0];
        }
        $rows_e = DB::select(
            "SELECT e.camara_id AS cam, COUNT(*) AS n FROM estancias e
             JOIN camaras ca ON ca.id = e.camara_id
             WHERE ca.local_id = ?" . $filtro_est . "
             GROUP BY e.camara_id",
            $p_est
        );
        foreach ($rows_e as $r) {
            $cam = (string)$r["cam"];
            if (!isset($por_camara[$cam])) { $por_camara[$cam] = ["cruces" => 0, "estancias" => 0]; }
            $por_camara[$cam]["estancias"] = (int)$r["n"];
        }
        echo json_encode([
            "local_id" => $local_f, "desde" => $desde_f,
            "cruces" => $cruces, "estancias" => $estancias,
            "personas" => $personas, "videos" => $videos,
            "por_camara" => $por_camara,
        ]);
        exit;

    case "embudo_latencia":
        // P0/WS1: percentiles de latencia por etapa (lectura del JSONL del motor).
        // argv/GET: local_id [desde YYYY-MM-DD] -> {extraccion_s,espera_cola_s,
        // clasificacion_s,e2e_s} con {n,p50,p95,max}. Solo lectura.
        $local_l = (int)($_GET["local_id"] ?? arg(2) ?? 0);
        $desde_l = (string)($_GET["desde"] ?? arg(3) ?? "");
        echo json_encode(embudo_resumen_latencia($local_l, $desde_l));
        exit;

    default:
        $return["cod"] = "200";
        $return["resp"] = "La accion solicitada no puede ser procesada";
        break;
}

if ($accion === "consultar") {
    echo json_encode($return);
}

/**
 * Parsea una condición tipo "col=valor and col=valor" a (SQL parametrizado, params).
 * Devuelve [false, []] si no es válida. Solo `=` y `and`, columnas [a-zA-Z_][a-zA-Z0-9_]*,
 * valores numéricos o cadenas entre comillas simples.
 */
function parse_condicion($cond) {
    $sql = [];
    $params = [];
    $parts = preg_split('/\s+and\s+/i', trim($cond));
    foreach ($parts as $p) {
        $p = trim($p);
        if ($p === "") {
            continue;
        }
        if (!preg_match('/^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+)$/', $p, $m)) {
            return [false, []];
        }
        $col = $m[1];
        $val = trim($m[2]);
        if (preg_match('/^-?\d+(\.\d+)?$/', $val)) {
            $sql[] = "`$col` = ?";
            $params[] = $val + 0;
        } elseif (preg_match("/^'([^']*)'$/", $val, $q)) {
            $sql[] = "`$col` = ?";
            $params[] = $q[1];
        } else {
            return [false, []];
        }
    }
    if (!$sql) {
        return [" WHERE 1=0", []];  // sin condición -> sin filas (evita SELECT * completo)
    }
    return [" WHERE " . implode(" AND ", $sql), $params];
}

/** Código alfanumérico único de 25 chars para la tabla/columna indicados. */
function generar_codigo_unico($tabla, $columna) {
    $alfabeto = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    do {
        $codigo = "";
        for ($i = 0; $i < 25; $i++) {
            $codigo .= $alfabeto[random_int(0, 61)];
        }
        $existe = DB::selectOne("SELECT 1 FROM `$tabla` WHERE `$columna` = ? LIMIT 1", [$codigo]);
    } while ($existe !== null);
    return $codigo;
}
