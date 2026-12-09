<?php

/* 
 * Config — AJAX (REFACTOR Fase 4b): PDO (B9).
 */

require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/nodos.php";
require_once __DIR__ . "/../../../libs/lineas_plano.php";
require_once __DIR__ . "/../../../libs/camara_perfil.php";
require_once __DIR__ . "/../../../libs/snapshots.php";
require_once __DIR__ . "/../../../libs/planos.php";
require_once __DIR__ . "/../../../libs/plano3d.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../libs/live_camara.php";

/* La sesión debe estar iniciada para leer $_SESSION["local_id"] (caso 8: mover cámara).
 * Este fichero se llama por fetch directo (no pasa por index.php), así que hay que
 * iniciarla aquí. Patrón idéntico a admin/accionesAjax.php. */
@session_start();

switch ($_GET["a"]) {
    case "1": // datos de una cámara
        $camara = (int)$_GET["camara"];
        $c = DB::selectOne("SELECT * FROM camaras WHERE id = ?", [$camara]);
        if ($c) {
            echo implode(";;;", [
                $c["descripcion"], $c["directorio"], $c["x"], $c["y"], $c["puerta"], $c["salida"],
                $c["encendida"], $c["url_conexion"], $c["sistema"], $c["ipcamlive_alias"], $c["url_desdeserver"],
                $c["segundos_analizar"], $c["porcentaje_mov"], $c["dontCare"], $c["fps"],
                $c["maximo_videos"], $c["redimesionframe"], $c["sensibilidad"],
                $c["alarma_heredar"] ?? 1, $c["alarma_24h"] ?? 0,
                $c["alarma_hora_inicio"] ?? "", $c["alarma_hora_fin"] ?? "",
            ]);
        }
        break;

    case "2": // insertar nodo
        DB::insert(
            "INSERT INTO nodos (camara_id1, camara_id2, x, y, orden) VALUES (?, ?, ?, ?, ?)",
            [(int)$_GET["camara1"], (int)$_GET["camara2"], (int)$_GET["x"], (int)$_GET["y"], (int)$_GET["actual"] + 1]
        );
        break;

    case "3": // refrescar snapshot de cámara (dofoto.py en segundo plano si está viejo)
        /* Solo cámaras del local de la sesión: no se lanzan capturas sobre
           cámaras ajenas. `fresh=1` fuerza una captura nueva (se usa al cargar
           la pestaña de líneas); por defecto se respeta la ventana de frescura. */
        $cam_id = (int)($_GET["camara"] ?? 0);
        $local_id_snap = (int)($_SESSION["local_id"] ?? 0);
        $fresh = (int)($_GET["fresh"] ?? 0) === 1;
        $cam = DB::selectOne(
            "SELECT id, url_conexion FROM camaras WHERE id = ? AND local_id = ?",
            [$cam_id, $local_id_snap]
        );
        if ($cam) {
            snapshot_refrescar((int)$cam["id"], (string)$cam["url_conexion"], $fresh ? 0 : 120);
        }
        echo "ok";
        break;

    case "12": // overrides de reconocimiento por cámara (columna calib, docs/specs/31)
        $cam_id = (int)($_GET["camara"] ?? 0);
        try {
            $row = DB::selectOne("SELECT calib FROM camaras WHERE id = ?", [$cam_id]);
            $data = $row && $row["calib"] ? json_decode((string)$row["calib"], true) : [];
        } catch (Throwable $e) {
            $data = [];
        }
        echo json_encode(is_array($data) ? $data : [], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "4": // líneas de una cámara (para el lienzo en modo foto, sin recargar)
        $cam_id = (int)($_GET["camara"] ?? 0);
        $local_id_lin = (int)($_SESSION["local_id"] ?? 0);
        $lineas = DB::select(
            "SELECT l.id, l.nombre, l.x1, l.y1, l.x2, l.y2
               FROM lineas l
               JOIN camaras c ON c.id = l.camara_id
              WHERE l.camara_id = ? AND c.local_id = ? AND l.eliminada = 0
              ORDER BY l.id ASC",
            [$cam_id, $local_id_lin]
        );
        echo json_encode($lineas, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "5": // guardar cadena de nodos en lote (JSON POST): {camara1, camara2, camino, nodos:[{x,y},...]}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $camara1 = (int)($body["camara1"] ?? 0);
        $camara2 = (int)($body["camara2"] ?? 0);
        $camino  = (int)($body["camino"] ?? 0);
        $nodos   = $body["nodos"] ?? [];

        if ($camara1 <= 0 || $camara2 <= 0 || $camara1 === $camara2 || !is_array($nodos) || count($nodos) === 0) {
            http_response_code(400);
            echo "error: datos inválidos";
            break;
        }

        DB::beginTransaction();
        try {
            // Reemplazo idempotente de la cadena de este par+camino (evita nodos duplicados).
            DB::execute(
                "DELETE FROM nodos WHERE camara_id1 = ? AND camara_id2 = ? AND camino = ?",
                [$camara1, $camara2, $camino]
            );
            $orden = 1;
            foreach ($nodos as $n) {
                DB::execute(
                    "INSERT INTO nodos (camara_id1, camara_id2, x, y, orden, camino) VALUES (?, ?, ?, ?, ?, ?)",
                    [$camara1, $camara2, (int)$n["x"], (int)$n["y"], $orden++, $camino]
                );
            }
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo "error: " . $e->getMessage();
            break;
        }
        echo "ok";
        break;

    case "6": // mover un nodo individual (JSON POST): {id, x, y}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        $x = (int)($body["x"] ?? 0);
        $y = (int)($body["y"] ?? 0);
        if ($id <= 0) {
            http_response_code(400);
            echo "error: id de nodo inválido";
            break;
        }
        DB::execute("UPDATE nodos SET x = ?, y = ? WHERE id = ?", [$x, $y, $id]);
        echo "ok";
        break;

    case "7": // eliminar un nodo individual (JSON POST): {id}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        if ($id <= 0) {
            http_response_code(400);
            echo "error: id de nodo inválido";
            break;
        }
        DB::execute("DELETE FROM nodos WHERE id = ?", [$id]);
        echo "ok";
        break;

    case "8": // mover una cámara en el plano (JSON POST): {id, x, y}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        $x = (int)($body["x"] ?? 0);
        $y = (int)($body["y"] ?? 0);
        $local = (int)($_SESSION["local_id"] ?? 0);
        if ($id <= 0 || $local <= 0) {
            http_response_code(400);
            echo "error: id de cámara inválido";
            break;
        }
        DB::execute(
            "UPDATE camaras SET x = ?, y = ?, colocada = 1 WHERE id = ? AND local_id = ?",
            [$x, $y, $id, $local]
        );
        echo "ok";
        break;

    case "9": // guardar cadena de nodos con camino automático (JSON POST): {camara1, camara2, nodos:[{x,y},...]}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $camara1 = (int)($body["camara1"] ?? 0);
        $camara2 = (int)($body["camara2"] ?? 0);
        $nodos   = $body["nodos"] ?? [];

        if ($camara1 <= 0 || $camara2 <= 0 || $camara1 === $camara2 || !is_array($nodos) || count($nodos) === 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "datos inválidos"]);
            break;
        }
        foreach ($nodos as $n) {
            if (!is_array($n) || !isset($n["x"], $n["y"])) {
                http_response_code(400);
                echo json_encode(["ok" => false, "error" => "nodo inválido en el lote"]);
                break 2;
            }
        }

        // Camino automático: 0 si es el primero entre el par, si no MAX(camino)+1.
        // Consulta canónica del par en ambos sentidos (como nodos_caminos_entre()).
        $filas = DB::select(
            "SELECT camino FROM nodos
             WHERE (camara_id1 = ? AND camara_id2 = ?) OR (camara_id1 = ? AND camara_id2 = ?)",
            [$camara1, $camara2, $camara2, $camara1]
        );
        $camino = siguiente_camino($filas);

        DB::beginTransaction();
        try {
            $guardados = [];
            $orden = 1;
            foreach ($nodos as $n) {
                $id = DB::insert(
                    "INSERT INTO nodos (camara_id1, camara_id2, x, y, orden, camino) VALUES (?, ?, ?, ?, ?, ?)",
                    [$camara1, $camara2, (int)$n["x"], (int)$n["y"], $orden, $camino]
                );
                $guardados[] = [
                    "id"          => $id,
                    "camara_id1"  => $camara1,
                    "camara_id2"  => $camara2,
                    "camino"      => $camino,
                    "x"           => (int)$n["x"],
                    "y"           => (int)$n["y"],
                    "orden"       => $orden,
                ];
                $orden++;
            }
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo json_encode(["ok" => false, "error" => $e->getMessage()]);
            break;
        }
        echo json_encode(["ok" => true, "camino" => $camino, "nodos" => $guardados]);
        break;

    case "10": // eliminar cadena completa por par+camino (JSON POST): {camara1, camara2, camino}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $camara1 = (int)($body["camara1"] ?? 0);
        $camara2 = (int)($body["camara2"] ?? 0);
        $camino  = (int)($body["camino"] ?? 0);
        if ($camara1 <= 0 || $camara2 <= 0 || $camara1 === $camara2) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "datos inválidos"]);
            break;
        }
        DB::execute(
            "DELETE FROM nodos
             WHERE ((camara_id1 = ? AND camara_id2 = ?) OR (camara_id1 = ? AND camara_id2 = ?)) AND camino = ?",
            [$camara1, $camara2, $camara2, $camara1, $camino]
        );
        echo json_encode(["ok" => true]);
        break;

    case "11": // crear línea del plano (JSON POST): {camara_id, nombre, x1,y1,x2,y2, linea_id?}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $camara_id = (int)($body["camara_id"] ?? 0);
        $nombre = trim((string)($body["nombre"] ?? ""));
        $x1 = (int)($body["x1"] ?? 0);
        $y1 = (int)($body["y1"] ?? 0);
        $x2 = (int)($body["x2"] ?? 0);
        $y2 = (int)($body["y2"] ?? 0);
        $linea_id = (int)($body["linea_id"] ?? 0);
        $local = (int)($_SESSION["local_id"] ?? 0);
        if ($local <= 0 || $camara_id <= 0 || $nombre === "") {
            http_response_code(400);
            echo "error: datos inválidos (cámara, nombre y dos clics en el plano)";
            break;
        }
        // Segmento válido: al menos una coordenada distinta (longitud no nula).
        if ($x1 === $x2 && $y1 === $y2) {
            http_response_code(400);
            echo "error: la línea necesita inicio y fin distintos";
            break;
        }
        DB::beginTransaction();
        try {
            // 1:1: si la línea de cámara ya estaba representada, se desvincula de la anterior.
            if ($linea_id > 0) {
                DB::execute("UPDATE lineas_plano SET linea_id = NULL WHERE linea_id = ?", [$linea_id]);
            }
            $id = DB::insert(
                "INSERT INTO lineas_plano (camara_id, linea_id, nombre, x1, y1, x2, y2) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [$camara_id, $linea_id > 0 ? $linea_id : null, $nombre, $x1, $y1, $x2, $y2]
            );
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo "error: " . $e->getMessage();
            break;
        }
        echo "ok:" . $id;
        break;

    case "12": // mover extremos de una línea del plano (JSON POST): {id, x1,y1,x2,y2, linea_id?}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        $x1 = (int)($body["x1"] ?? 0);
        $y1 = (int)($body["y1"] ?? 0);
        $x2 = (int)($body["x2"] ?? 0);
        $y2 = (int)($body["y2"] ?? 0);
        if ($id <= 0) {
            http_response_code(400);
            echo "error: id de línea del plano inválido";
            break;
        }
        $set = "x1 = ?, y1 = ?, x2 = ?, y2 = ?";
        $params = [$x1, $y1, $x2, $y2];
        if (array_key_exists("linea_id", $body)) {
            $linea_id = (int)($body["linea_id"] ?? 0);
            $set .= ", linea_id = ?";
            $params[] = $linea_id > 0 ? $linea_id : null;
        }
        $params[] = $id;
        DB::execute("UPDATE lineas_plano SET $set WHERE id = ? AND eliminada = 0", $params);
        echo "ok";
        break;

    case "13": // borrar una línea del plano (JSON POST): {id} (soft delete)
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        if ($id <= 0) {
            http_response_code(400);
            echo "error: id de línea del plano inválido";
            break;
        }
        DB::execute("UPDATE lineas_plano SET eliminada = 1 WHERE id = ?", [$id]);
        echo "ok";
        break;

    case "14": // líneas de cámara de una cámara: sin plano + ya mapeadas (GET: ?a=14&camara=N)
        header("Content-Type: application/json; charset=utf-8");
        $cam_id = (int)($_GET["camara"] ?? 0);
        if ($cam_id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "cámara inválida"]);
            break;
        }
        $sin_plano = array_map("lineas_plano_utf8", lineas_sin_plano($cam_id));
        $mapeadas = DB::select(
            "SELECT l.id AS linea_id, l.nombre AS linea_nombre, lp.id AS plano_id, lp.nombre AS plano_nombre
             FROM lineas l
             JOIN lineas_plano lp ON lp.linea_id = l.id
             WHERE l.camara_id = ? AND l.eliminada = 0 AND lp.eliminada = 0
             ORDER BY l.id ASC",
            [$cam_id]
        );
        echo json_encode([
            "ok"       => true,
            "sin_plano"=> array_map("lineas_plano_utf8", $sin_plano),
            "mapeadas" => array_map("lineas_plano_utf8", $mapeadas),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    case "15": // vincular/desvincular línea del plano con línea de cámara (JSON POST): {plano_id, linea_id}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $plano_id = (int)($body["plano_id"] ?? 0);
        $linea_id = (int)($body["linea_id"] ?? 0);
        if ($plano_id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "línea del plano inválida"]);
            break;
        }
        $ok = ($linea_id > 0)
            ? lineas_plano_vincular($plano_id, $linea_id)
            : lineas_plano_desvincular($plano_id);
        echo json_encode(["ok" => $ok]);
        break;

    case "16": // crear sendero (JSON POST): {origen_tipo, origen_id, destino_tipo, destino_id, estilo, puntos:[[x,y],...]}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $local = (int)($_SESSION["local_id"] ?? 0);
        $origen_tipo  = ($body["origen_tipo"] ?? "") === "linea_plano" ? "linea_plano" : "camara";
        $origen_id    = (int)($body["origen_id"] ?? 0);
        $destino_tipo = ($body["destino_tipo"] ?? "") === "linea_plano" ? "linea_plano" : "camara";
        $destino_id   = (int)($body["destino_id"] ?? 0);
        $estilo = in_array($body["estilo"] ?? "", ["recto", "ortogonal", "curvo"], true) ? $body["estilo"] : "recto";
        $puntos = is_array($body["puntos"] ?? null) ? $body["puntos"] : [];

        if ($local <= 0 || $origen_id <= 0 || $destino_id <= 0
            || ($origen_tipo === $destino_tipo && $origen_id === $destino_id)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "datos inválidos"]);
            break;
        }

        DB::beginTransaction();
        try {
            $id = DB::insert(
                "INSERT INTO senderos (local_id, origen_tipo, origen_id, destino_tipo, destino_id, estilo) VALUES (?, ?, ?, ?, ?, ?)",
                [$local, $origen_tipo, $origen_id, $destino_tipo, $destino_id, $estilo]
            );
            $orden = 1;
            foreach ($puntos as $p) {
                if (!is_array($p) || !isset($p[0], $p[1])) continue;
                DB::execute(
                    "INSERT INTO senderos_puntos (sendero_id, x, y, orden) VALUES (?, ?, ?, ?)",
                    [$id, (int)$p[0], (int)$p[1], $orden++]
                );
            }
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo json_encode(["ok" => false, "error" => $e->getMessage()]);
            break;
        }
        echo json_encode(["ok" => true, "id" => $id]);
        break;

    case "17": // actualizar sendero (JSON POST): {id, estilo, puntos:[[x,y],...]}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        $estilo = in_array($body["estilo"] ?? "", ["recto", "ortogonal", "curvo"], true) ? $body["estilo"] : "recto";
        $puntos = is_array($body["puntos"] ?? null) ? $body["puntos"] : [];
        if ($id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "id de sendero inválido"]);
            break;
        }
        DB::beginTransaction();
        try {
            DB::execute("UPDATE senderos SET estilo = ? WHERE id = ?", [$estilo, $id]);
            DB::execute("DELETE FROM senderos_puntos WHERE sendero_id = ?", [$id]);
            $orden = 1;
            foreach ($puntos as $p) {
                if (!is_array($p) || !isset($p[0], $p[1])) continue;
                DB::execute(
                    "INSERT INTO senderos_puntos (sendero_id, x, y, orden) VALUES (?, ?, ?, ?)",
                    [$id, (int)$p[0], (int)$p[1], $orden++]
                );
            }
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo json_encode(["ok" => false, "error" => $e->getMessage()]);
            break;
        }
        echo json_encode(["ok" => true]);
        break;

    case "18": // eliminar sendero (JSON POST): {id}
        $body = json_decode((string)file_get_contents("php://input"), true);
        $id = (int)($body["id"] ?? 0);
        if ($id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "id de sendero inválido"]);
            break;
        }
        DB::beginTransaction();
        try {
            DB::execute("DELETE FROM senderos_puntos WHERE sendero_id = ?", [$id]);
            DB::execute("DELETE FROM senderos WHERE id = ?", [$id]);
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo json_encode(["ok" => false, "error" => $e->getMessage()]);
            break;
        }
        echo json_encode(["ok" => true]);
        break;

    /* ---------- Templar · calibrador guiado ---------- */

    case "20": // iniciar ritual del calibrador (GET: camara, ritual A-F, segundos, fase?, esperados?)
        $cam_id = (int)($_GET["camara"] ?? 0);
        $ritual = in_array($_GET["ritual"] ?? "", ["A", "B", "C", "D", "E", "F"], true) ? $_GET["ritual"] : "";
        $seg = max(5, min(60, (int)($_GET["segundos"] ?? 20)));
        $fase = in_array($_GET["fase"] ?? "", ["c1", "c2"], true) ? $_GET["fase"] : "c1";
        $esperados = max(1, min(20, (int)($_GET["esperados"] ?? 3)));

        if ($ritual !== "E") {
            // Los rituales en vivo necesitan cámara + URL.
            $cam = DB::selectOne("SELECT * FROM camaras WHERE id = ?", [$cam_id]);
            if (!$cam || trim((string)$cam["url_conexion"]) === "") {
                http_response_code(400);
                echo json_encode(["ok" => false, "error" => "cámara inválida o sin URL"]);
                break;
            }
            $url = str_replace("'", "", (string)$cam["url_conexion"]);
            $fps_cam = rf_camara_perfil_fps($url, (int)$cam["fps"]);
            $parametros = implode(",", [
                (int)$cam["segundos_analizar"], (int)$cam["porcentaje_mov"], (int)$cam["dontCare"],
                $fps_cam, (int)$cam["redimesionframe"], (int)$cam["sensibilidad"],
            ]);
        } else {
            // Ritual E (identidad): offline, no necesita cámara ni URL.
            $url = "-";
            $parametros = "2,60,220,14,60,1";
        }
        $det = getenv("RF_DET_SIZE") ?: "1280";
        $sharp = getenv("RF_MIN_SHARPNESS") ?: "55";
        $sr = getenv("RF_SR_EMBED_MIN_FACE") ?: "96";

        $job = substr(bin2hex(random_bytes(6)), 0, 12);
        $dir_jobs = rtrim(RUTA_PROYECTO, "/") . "/motor/calibrador/jobs";
        if (!is_dir($dir_jobs)) { @mkdir($dir_jobs, 0777, true); }
        @file_put_contents($dir_jobs . "/" . $job . ".json", json_encode([
            "camara_id" => $cam_id, "ritual" => $ritual, "segundos" => $seg,
            "fase" => $fase, "esperados" => $esperados, "iniciado" => date("Y-m-d H:i:s"),
        ]));

        $cmd = RUTA_PYTHON . " " . RUTA_PROYECTO . "motor/calibrador.py "
             . (int)$cam_id . " '" . $url . "' " . $ritual . " " . $job . " " . $seg
             . " --ruta '" . RUTA_PROYECTO . "'"
             . " --parametros '" . $parametros . "'"
             . " --fase " . $fase . " --esperados " . $esperados
             . " --det-size " . (int)$det . " --min-sharpness " . (float)$sharp
             . " --sr-embed-min-face " . (int)$sr
             . " > /dev/null 2>&1 &";
        exec($cmd);
        echo json_encode(["ok" => true, "job" => $job]);
        break;

    case "21": // estado/resultado de un ritual (GET: job)
        $job = (string)($_GET["job"] ?? "");
        if (!preg_match('/^[a-f0-9]{12}$/', $job)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "estado" => "error", "error" => "job inválido"]);
            break;
        }
        $base = rtrim(RUTA_PROYECTO, "/") . "/motor/calibrador";
        $res = $base . "/resultados/" . $job . ".json";
        if (is_file($res)) {
            header("Content-Type: application/json; charset=utf-8");
            echo (string) file_get_contents($res);
            break;
        }
        if (is_file($base . "/frames/" . $job . ".jpg")) {
            echo json_encode(["ok" => true, "estado" => "corriendo"]);
            break;
        }
        echo json_encode(["ok" => true, "estado" => "pendiente"]);
        break;

    case "22": // frame anotado del ritual (GET: job) -> image/jpeg
        $job = (string)($_GET["job"] ?? "");
        if (!preg_match('/^[a-f0-9]{12}$/', $job)) {
            http_response_code(400);
            echo "job inválido";
            break;
        }
        $f = rtrim(RUTA_PROYECTO, "/") . "/motor/calibrador/frames/" . $job . ".jpg";
        if (is_file($f)) {
            header("Content-Type: image/jpeg");
            header("Cache-Control: no-store");
            readfile($f);
        } else {
            http_response_code(404);
            echo "sin frame todavía";
        }
        break;

    /* =====================================================================
     * Plano 3D (maqueta) — Fase 2026-12-07.
     *   a=23 GET  -> maqueta + texto + estado (lo que pinta el visor)
     *   a=24 POST -> genera (texto libre + croquis + snapshots) en segundo plano
     *   a=25 GET  -> estado del trabajo de generación
     *   a=26 POST -> guarda la maqueta editada a mano (JSON validado)
     *   a=27 GET  -> cancela el trabajo en curso
     * ===================================================================== */

    case "23": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // maqueta 3D del local
        header("Content-Type: application/json; charset=utf-8");
        header("Cache-Control: no-store");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $errores = [];
        $maqueta = plano3d_cargar($local3d, $errores);
        echo json_encode([
            "ok"      => true,
            "local"   => $local3d,
            "existe"  => plano3d_existe($local3d),
            "maqueta" => $maqueta,
            "errores" => $errores,
            "texto"   => plano3d_texto_leer($local3d),
            "estado"  => plano3d_estado_leer($local3d),
            "plano2d" => plano_url($local3d),
            "camaras" => plano3d_inventario_camaras($local3d),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "24": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // generar maqueta en segundo plano
        header("Content-Type: application/json; charset=utf-8");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $body = json_decode((string)file_get_contents("php://input"), true);
        $texto = is_array($body) ? (string)($body["texto"] ?? "") : "";
        $sin_snap = is_array($body) ? (bool)($body["sin_snapshots"] ?? false) : false;
        $r = plano3d_lanzar($local3d, $texto, $sin_snap);
        echo json_encode([
            "ok"     => (bool)$r["ok"],
            "pid"    => (int)$r["pid"],
            "estado" => $r["estado"] ?? plano3d_estado_leer($local3d),
            "error"  => $r["error"] ?? "",
        ], JSON_UNESCAPED_UNICODE);
        break;
    }

    case "25": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // estado del trabajo
        header("Content-Type: application/json; charset=utf-8");
        header("Cache-Control: no-store");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $st = plano3d_estado_leer($local3d);
        $errs = [];
        $maq = plano3d_cargar($local3d, $errs);
        echo json_encode([
            "ok" => true,
            "estado" => $st,
            "existe" => ($maq !== null),
            "errores" => $errs,
        ], JSON_UNESCAPED_UNICODE);
        break;
    }

    case "26": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // guardar maqueta editada a mano
        header("Content-Type: application/json; charset=utf-8");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $body = json_decode((string)file_get_contents("php://input"), true);
        $maq = is_array($body) ? ($body["maqueta"] ?? null) : null;
        if (is_string($maq)) {
            $maq = json_decode($maq, true);
        }
        if (!is_array($maq)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "JSON no válido."], JSON_UNESCAPED_UNICODE);
            break;
        }
        list($ok, $errs) = plano3d_guardar($local3d, $maq);
        echo json_encode([
            "ok" => $ok,
            "errores" => $errs,
            "maqueta" => $ok ? plano3d_cargar($local3d) : null,
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "27": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // cancelar generación
        header("Content-Type: application/json; charset=utf-8");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $st = plano3d_estado_leer($local3d);
        $pid = (int)($st["pid"] ?? 0);
        if ($pid > 0 && is_dir("/proc/" . $pid)) {
            @exec("kill " . $pid . " 2>/dev/null");
        }
        $st["estado"] = "error";
        $st["mensaje"] = "Generación cancelada por el usuario.";
        $st["fin"] = time();
        plano3d_estado_escribir($local3d, $st);
        echo json_encode(["ok" => true, "estado" => $st], JSON_UNESCAPED_UNICODE);
        break;
    }

    case "28": {
        if (empty($_SESSION["user"])) { http_response_code(403); echo json_encode(["ok" => false, "error" => "Sesión no válida."]); break; }
 // URL del stream en directo de una cámara del plano 3D (token fresco, 5 min)
        header("Content-Type: application/json; charset=utf-8");
        header("Cache-Control: no-store");
        $local3d = (int)($_SESSION["local_id"] ?? 0);
        $cam3d = (int)($_GET["camara"] ?? 0);
        /* La cámara debe pertenecer al local de la sesión: no se firma ni se
           sirve el stream de cámaras ajenas. */
        $row = DB::selectOne("SELECT id, descripcion FROM camaras WHERE id = ? AND local_id = ?", [$cam3d, $local3d]);
        if (!$row) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."], JSON_UNESCAPED_UNICODE);
            break;
        }
        $stream = "../live?id=" . $cam3d;
        $firma3d = token_live_camara($cam3d);
        if ($firma3d !== "") {
            $stream .= "&token=" . urlencode($firma3d);
        }
        /* La conexión PDO es latin1: normalizamos a UTF-8 o json_encode falla. */
        $desc3d = (string)$row["descripcion"];
        if (!mb_check_encoding($desc3d, "UTF-8")) {
            $desc3d = mb_convert_encoding($desc3d, "UTF-8", "ISO-8859-1");
        }
        $snap = snapshot_info($cam3d);
        echo json_encode([
            "ok"       => true,
            "id"       => $cam3d,
            "titulo"   => camara_label($desc3d),
            "stream"   => $stream,
            "snapshot" => $snap["url"] . ($snap["existe"] ? "?v=" . (int)$snap["mtime"] : ""),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;
    }

    case "20": // guardar todas las líneas de una cámara (JSON POST) — editor unificado
        header("Content-Type: application/json; charset=utf-8");
        header("Cache-Control: no-store");
        $local_lin = (int)($_SESSION["local_id"] ?? 0);
        $body_lin = json_decode((string)file_get_contents("php://input"), true);
        if (!is_array($body_lin)) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "Datos inválidos."]);
            break;
        }
        $cam_lin = (int)($body_lin["camara"] ?? 0);
        $cam_ok = DB::selectOne(
            "SELECT id FROM camaras WHERE id = ? AND local_id = ?",
            [$cam_lin, $local_lin]
        );
        if (!$cam_ok) {
            http_response_code(404);
            echo json_encode(["ok" => false, "error" => "Cámara no encontrada en este local."]);
            break;
        }
        $entrantes = is_array($body_lin["lineas"] ?? null) ? $body_lin["lineas"] : [];
        $eliminar  = is_array($body_lin["eliminar"] ?? null) ? $body_lin["eliminar"] : [];

        DB::beginTransaction();
        try {
            foreach ($entrantes as $l) {
                if (!is_array($l)) { continue; }
                $id_l     = (int)($l["id"] ?? 0);
                $nombre_l = trim((string)($l["nombre"] ?? ""));
                if ($nombre_l === "") { $nombre_l = "Línea"; }
                $x1_l = (int)round((float)($l["x1"] ?? 0));
                $y1_l = (int)round((float)($l["y1"] ?? 0));
                $x2_l = (int)round((float)($l["x2"] ?? 0));
                $y2_l = (int)round((float)($l["y2"] ?? 0));

                if ($id_l > 0) {
                    /* Solo se actualizan líneas que ya pertenecen a esta cámara. */
                    DB::execute(
                        "UPDATE lineas SET nombre=?, x1=?, y1=?, x2=?, y2=? WHERE id=? AND camara_id=? AND eliminada=0",
                        [$nombre_l, $x1_l, $y1_l, $x2_l, $y2_l, $id_l, $cam_lin]
                    );
                } else {
                    $nuevo_id = DB::insert(
                        "INSERT INTO lineas (camara_id, nombre, x1, y1, x2, y2) VALUES (?, ?, ?, ?, ?, ?)",
                        [$cam_lin, $nombre_l, $x1_l, $y1_l, $x2_l, $y2_l]
                    );
                    /* Directorios que espera el motor para las evidencias de cruce. */
                    @mkdir(RUTA_PROYECTO . "motor/fotos_lineas/" . $nuevo_id, 0777, true);
                    @mkdir(RUTA_PROYECTO . "motor/videos_lineas/" . $local_lin . "/" . $cam_lin . "/" . $nuevo_id, 0777, true);
                }
            }
            foreach ($eliminar as $id_del) {
                $id_del = (int)$id_del;
                if ($id_del > 0) {
                    DB::execute(
                        "UPDATE lineas SET eliminada=1 WHERE id=? AND camara_id=?",
                        [$id_del, $cam_lin]
                    );
                }
            }
            DB::commit();
        } catch (Throwable $e) {
            DB::rollBack();
            http_response_code(500);
            echo json_encode(["ok" => false, "error" => "No se pudieron guardar las líneas."]);
            break;
        }

        $filas_lin = DB::select(
            "SELECT id, nombre, x1, y1, x2, y2 FROM lineas WHERE camara_id=? AND eliminada=0 ORDER BY id ASC",
            [$cam_lin]
        );
        /* Conexión latin1 → normalizar nombres para que json_encode no falle. */
        foreach ($filas_lin as &$fila_lin) {
            $nom = (string)$fila_lin["nombre"];
            if ($nom !== "" && function_exists("mb_check_encoding") && !mb_check_encoding($nom, "UTF-8")) {
                $nom = mb_convert_encoding($nom, "UTF-8", "latin1");
            }
            $fila_lin["nombre"] = $nom;
            $fila_lin["id"]   = (int)$fila_lin["id"];
            $fila_lin["x1"]   = (int)round((float)$fila_lin["x1"]);
            $fila_lin["y1"]   = (int)round((float)$fila_lin["y1"]);
            $fila_lin["x2"]   = (int)round((float)$fila_lin["x2"]);
            $fila_lin["y2"]   = (int)round((float)$fila_lin["y2"]);
        }
        unset($fila_lin);
        echo json_encode(["ok" => true, "lineas" => $filas_lin], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    default:
        break;
}
