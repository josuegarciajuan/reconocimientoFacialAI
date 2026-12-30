<?php
if (session_status() !== PHP_SESSION_ACTIVE) @session_start();

/* 
 * Visitantes — AJAX (REFACTOR Fase 4b): PDO (B9).
 */

require_once __DIR__ . "/../../../config/rutas.php";
require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/avatars.php";
require_once __DIR__ . "/../../../libs/security.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
$local_id = rf_require_local_session();

/** Respuesta JSON uniforme de las acciones manuales de identidad. */
function rf_im_json(array $payload, int $status = 200): void
{
    http_response_code($status);
    header("Content-Type: application/json; charset=utf-8");
    echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE);
    exit;
}

/** Persona viva del local de la sesión (o null). */
function rf_im_persona(int $id, int $local): ?array
{
    if ($id <= 0) {
        return null;
    }
    $row = DB::selectOne("SELECT id, cod_interno, nombre, estado, local_id FROM personas WHERE id = ?", [$id]);
    if (!$row) {
        return null;
    }
    $l = trim((string)($row["local_id"] ?? ""));
    if ($l !== "" && $l !== (string)$local) {
        return null;
    }
    return $row;
}

/**
 * Ejecuta motor/identidad_manual.py y devuelve su JSON.
 *
 * En producción el panel (Apache) corre como www-data, pero los datos que toca
 * el CLI (motor/backups, face_enc_v2, identity_evidence, caras) son de root.
 * Por eso se ejecuta a través del wrapper `deploy/rf_identidad.sh` con la regla
 * sudoers `/etc/sudoers.d/rf-identidad` (mismo patrón que `rf_power.sh`).
 * Si PHP ya corre como root, se llama al wrapper directamente.
 *
 * La última línea JSON válida de la salida es la respuesta; los prints de las
 * librerías van a stderr y no contaminan (se leen de atrás hacia delante).
 */
function rf_im_cli(array $args): array
{
    $raiz = rtrim(RUTA_PROYECTO, "/");
    $wrapper = $raiz . "/deploy/rf_identidad.sh";
    $es_root = function_exists("posix_geteuid") && posix_geteuid() === 0;
    if (is_file($wrapper) && !$es_root) {
        $cmd = "sudo -n " . escapeshellarg($wrapper);
    } elseif (is_file($wrapper)) {
        $cmd = escapeshellarg($wrapper);
    } else {
        $cmd = escapeshellarg(RUTA_PYTHON) . " " . escapeshellarg($raiz . "/motor/identidad_manual.py");
    }
    foreach ($args as $a) {
        $cmd .= " " . escapeshellarg((string)$a);
    }
    $cmd .= " --ruta " . escapeshellarg($raiz) . " 2>&1";
    $out = trim((string)shell_exec($cmd));
    if ($out === "") {
        return ["ok" => false, "error" => "El motor no respondió. Revisa la regla sudoers "
            . "/etc/sudoers.d/rf-identidad (deploy/install_identity_ctl.sh)."];
    }
    $lines = preg_split('/\r?\n/', $out);
    for ($i = count($lines) - 1; $i >= 0; $i--) {
        $dec = json_decode((string)$lines[$i], true);
        if (is_array($dec)) {
            return $dec;
        }
    }
    $detalle = trim((string)end($lines));
    return ["ok" => false, "error" => "Respuesta inválida del motor: "
        . substr($detalle, 0, 300)];
}

switch ($_GET["a"] ?? "") {
    case "1": // guarda el nombre de la persona
        rf_require_csrf();
        DB::execute("UPDATE personas SET nombre = ? WHERE id = ? AND local_id = ?", [(string)($_POST["valor"] ?? ""), (int)($_POST["persona_id"] ?? 0), $local_id]);
        echo "ok";
        break;

    case "2": // es trabajador
        rf_require_csrf();
        DB::execute("UPDATE personas SET trabajador = ? WHERE id = ? AND local_id = ?", [min(1, max(0, (int)($_POST["valor"] ?? 0))), (int)($_POST["persona_id"] ?? 0), $local_id]);
        echo "ok";
        break;

    case "candidatos": // GET: búsqueda de personas vivas para el selector
        $q = trim((string)($_GET["q"] ?? ""));
        $excluir = array_values(array_filter(
            array_map("intval", explode(",", (string)($_GET["excluir"] ?? ""))),
            static fn($v) => $v > 0
        ));
        $where = [
            "(p.local_id = ? OR p.local_id IS NULL OR p.local_id = '')",
            "(p.estado IS NULL OR p.estado <> 'fusionada')",
        ];
        $params = [$local_id];
        if ($excluir) {
            $where[] = "p.id NOT IN (" . implode(",", array_fill(0, count($excluir), "?")) . ")";
            $params = array_merge($params, $excluir);
        }
        if ($q !== "") {
            $where[] = "(p.nombre LIKE ? OR p.cod_interno LIKE ?)";
            $params[] = "%" . $q . "%";
            $params[] = "%" . $q . "%";
        }
        $rows = DB::select(
            "SELECT p.id, p.cod_interno, p.nombre,
                    (SELECT COUNT(*) FROM estancias e WHERE e.persona_id = p.id) AS estancias,
                    (SELECT COUNT(*) FROM fotos f JOIN estancias e ON e.id = f.estancia_id WHERE e.persona_id = p.id) AS fotos,
                    (SELECT MAX(e.fecha_ini) FROM estancias e WHERE e.persona_id = p.id) AS ultima
             FROM personas p
             WHERE " . implode(" AND ", $where) . "
             ORDER BY (p.nombre = ''), p.nombre ASC, p.id ASC
             LIMIT 30",
            $params
        );
        // La miniatura es la foto más reciente dentro de los filtros con los que
        // está cargado el listado (camara/desde/hasta); sin filtros, la más reciente.
        $filtros_foto = fotos_filtros_visitante($_GET, $local_id);
        $out = [];
        foreach ($rows as $r) {
            $pid = (int)$r["id"];
            $out[] = [
                "id" => $pid,
                "label" => persona_label((string)$r["nombre"], (string)$r["cod_interno"]),
                "cod" => (string)$r["cod_interno"],
                "thumb" => foto_persona_reciente_url($pid, $filtros_foto),
                "fotos" => (int)$r["fotos"],
                "estancias" => (int)$r["estancias"],
                "ultima" => (string)($r["ultima"] ?? ""),
            ];
        }
        rf_im_json(["ok" => true, "candidatos" => $out]);
        break;

    case "preview_unir": // GET: vista previa de una unión
        $dst_id = (int)($_GET["dst"] ?? 0);
        $src_id = (int)($_GET["src"] ?? 0);
        if ($dst_id <= 0 || $src_id <= 0 || $dst_id === $src_id) {
            rf_im_json(["ok" => false, "error" => "Personas no válidas."], 400);
        }
        $dst = rf_im_persona($dst_id, $local_id);
        $src = rf_im_persona($src_id, $local_id);
        if (!$dst || !$src) {
            rf_im_json(["ok" => false, "error" => "Persona no encontrada en este local."], 404);
        }
        $stats = static function (int $pid): array {
            $row = DB::selectOne(
                "SELECT COUNT(DISTINCT e.id) AS estancias, COUNT(f.id) AS fotos,
                        COUNT(DISTINCT e.camara_id) AS camaras, MAX(e.fecha_ini) AS ultima
                 FROM estancias e LEFT JOIN fotos f ON f.estancia_id = e.id
                 WHERE e.persona_id = ?",
                [$pid]
            );
            return [
                "estancias" => (int)($row["estancias"] ?? 0),
                "fotos" => (int)($row["fotos"] ?? 0),
                "camaras" => (int)($row["camaras"] ?? 0),
                "ultima" => (string)($row["ultima"] ?? ""),
            ];
        };
        $enc_res = rf_im_cli(["encodings", (string)$local_id,
            (string)$dst["cod_interno"], (string)$src["cod_interno"]]);
        $enc = is_array($enc_res["encodings"] ?? null) ? $enc_res["encodings"] : [];
        $filtros_foto = fotos_filtros_visitante($_GET, $local_id);
        $card = static function (array $p, array $st) use ($enc, $filtros_foto): array {
            $pid = (int)$p["id"];
            $cod = (string)$p["cod_interno"];
            return [
                "id" => $pid,
                "label" => persona_label((string)$p["nombre"], $cod),
                "cod" => $cod,
                "thumb" => foto_persona_reciente_url($pid, $filtros_foto),
                "fotos" => $st["fotos"],
                "estancias" => $st["estancias"],
                "camaras" => $st["camaras"],
                "ultima" => $st["ultima"],
                "encodings" => (int)($enc[$cod] ?? 0),
            ];
        };
        $nunca = DB::selectOne(
            "SELECT 1 AS x FROM restricciones_identidad
             WHERE tipo = 'nunca_unir' AND a_tipo = 'persona' AND b_tipo = 'persona'
               AND ((a_id = ? AND b_id = ?) OR (a_id = ? AND b_id = ?)) LIMIT 1",
            [$dst_id, $src_id, $src_id, $dst_id]
        );
        rf_im_json([
            "ok" => true,
            "dst" => $card($dst, $stats($dst_id)),
            "src" => $card($src, $stats($src_id)),
            "restriccion" => (bool)$nunca,
        ]);
        break;

    case "unir": // POST: fusiona src en dst (dst sobrevive)
        rf_require_csrf();
        $dst = (int)($_POST["dst"] ?? 0);
        $src = (int)($_POST["src"] ?? 0);
        $forzar = ((int)($_POST["forzar"] ?? 0)) === 1;
        if ($dst <= 0 || $src <= 0 || $dst === $src) {
            rf_im_json(["ok" => false, "error" => "Personas no válidas."], 400);
        }
        if (!rf_im_persona($dst, $local_id) || !rf_im_persona($src, $local_id)) {
            rf_im_json(["ok" => false, "error" => "Persona no encontrada en este local."], 404);
        }
        $args = ["unir", (string)$local_id, (string)$dst, (string)$src];
        if ($forzar) {
            $args[] = "--forzar";
        }
        $res = rf_im_cli($args);
        rf_im_json($res, !empty($res["ok"]) ? 200 : 409);
        break;

    case "mover_fotos": // POST: mueve fotos a otra persona (0 = nueva)
        rf_require_csrf();
        $origen = (int)($_POST["origen"] ?? 0);
        $destino = (int)($_POST["destino"] ?? 0);
        $ids = array_values(array_filter(
            array_map("intval", explode(",", (string)($_POST["fotos"] ?? ""))),
            static fn($v) => $v > 0
        ));
        if ($origen <= 0 || !$ids) {
            rf_im_json(["ok" => false, "error" => "Faltan fotos o persona de origen."], 400);
        }
        if (!rf_im_persona($origen, $local_id)) {
            rf_im_json(["ok" => false, "error" => "Persona de origen no encontrada."], 404);
        }
        if ($destino > 0 && !rf_im_persona($destino, $local_id)) {
            rf_im_json(["ok" => false, "error" => "Persona de destino no encontrada."], 404);
        }
        $res = rf_im_cli(["mover", (string)$local_id, (string)$origen,
            (string)$destino, implode(",", $ids)]);
        rf_im_json($res, !empty($res["ok"]) ? 200 : 409);
        break;

    case "deshacer": // POST: revierte la última operación manual de una copia
        rf_require_csrf();
        $backup = trim((string)($_POST["backup"] ?? ""));
        if ($backup === "" || !preg_match('/^[A-Za-z0-9._-]+$/D', $backup)) {
            rf_im_json(["ok" => false, "error" => "Copia de seguridad no válida."], 400);
        }
        $res = rf_im_cli(["deshacer", (string)$local_id, $backup]);
        rf_im_json($res, !empty($res["ok"]) ? 200 : 409);
        break;

    case "3": // avatar: estado y (si falta) lanzar generación (GET: ?a=3&persona=N)
        header("Content-Type: application/json; charset=utf-8");
        $persona_id = (int)($_GET["persona"] ?? 0);
        if (!DB::selectOne("SELECT id FROM personas WHERE id = ? AND local_id = ?", [$persona_id, $local_id])) { http_response_code(404); echo json_encode(["ok" => false]); break; }
        if ($persona_id <= 0) {
            http_response_code(400);
            echo json_encode(["ok" => false, "error" => "persona inválida"]);
            break;
        }
        $fotos = avatar_fotos_candidatas($persona_id);
        $res = avatar_generar($persona_id, $fotos);
        echo json_encode([
            "ok"       => $res["ok"],
            "estado"   => $res["estado"],
            "foto_id"  => $res["foto_id"],
            "png"      => avatar_url($persona_id),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        break;

    default:
        break;
}
