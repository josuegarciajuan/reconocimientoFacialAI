<?php

/* 
 * AJAX global del panel — admin/accionesAjax.php (REFACTOR Fase 4a).
 * PDO + prepared statements (B9). Esquema actual: estancias/personas (antes accesos/usuarios).
 * Fix B11: marcar notificación usaba local_id en vez del id de la estancia.
 */

@session_start();
require_once '../config/rutas.php';
require_once '../libs/db.php';
require_once '../libs/fotos.php';
require_once '../libs/accesos.php';
require_once '../libs/etiquetas.php';
require_once '../libs/alarmas.php';
require_once './includes/brand.php';
require_once './pages/dashboard/widgets.php';

$local_id = (int)($_SESSION["local_id"] ?? 0);

switch ($_GET["a"] ?? "") {
    case "9": // alarmas no vistas (La Almenara): banner/badge del panel
        header("Content-Type: application/json; charset=utf-8");
        $rows = DB::select(
            "SELECT a.id, a.camara_id, a.fecha, a.severidad, a.video_id, c.descripcion AS camara_desc
             FROM alarmas a
             LEFT JOIN camaras c ON c.id = a.camara_id
             WHERE a.local_id = ? AND a.notificacion_vista = 0
             ORDER BY a.id DESC LIMIT 5",
            [$local_id]
        );
        echo json_encode([
            "ok" => true,
            "total" => alarma_no_vistas_count($local_id),
            "alarmas" => $rows,
        ], JSON_UNESCAPED_UNICODE);
        break;

    case "10": // marcar alarmas como leídas
        alarma_marcar_leidas($local_id);
        echo "ok";
        break;
    case "8": // dashboard: capturas de quien está dentro (según modo de acceso)
        header("Content-Type: application/json; charset=utf-8");
        $aforo = dash_aforo($local_id);
        $loc = DB::selectOne("SELECT modo_acceso FROM locales WHERE id = ?", [$local_id]);
        $modo = (string)($loc["modo_acceso"] ?? "camaras");
        $items = [];

        if ($modo === "lineas") {
            // Modo líneas: no hace falta persona; mostramos la imagen de los últimos
            // N cruces de entrada (N = aforo actual), como en la sección Cruces.
            $n = max(0, (int)$aforo["actual"]);
            if ($n > 0) {
                $rows = DB::select(
                    "SELECT cl.id, cl.linea_id, cl.identificador,
                            l.nombre AS linea_nombre, c.descripcion AS camara,
                            COALESCE(cl.capture_ts, cl.fecha) AS instante
                     FROM cruces_lineas cl
                     JOIN lineas l ON l.id = cl.linea_id
                     JOIN camaras c ON c.id = l.camara_id
                     JOIN acceso_lineas al ON al.linea_id = cl.linea_id AND al.local_id = c.local_id
                     WHERE c.local_id = ? AND cl.direccion = al.direccion_entrada
                     ORDER BY instante DESC, cl.id DESC
                     LIMIT " . $n,
                    [$local_id]
                );
                foreach ($rows as $r) {
                    $items[] = [
                        "tipo"   => "cruce",
                        "titulo" => (string)($r["linea_nombre"] ?? "Línea"),
                        "sub"    => dash_tiempo_relativo((string)$r["instante"]) . " · " . (string)($r["camara"] ?? ""),
                        "foto"   => "../motor/fotos_lineas/" . (int)$r["linea_id"] . "/" . (string)$r["identificador"] . ".jpg",
                        "url"    => "",
                    ];
                }
            }
        } else {
            // Modo cámaras: personas identificadas dentro y la captura de su última entrada.
            $dentro = dash_almas_dentro($local_id);
            if ($dentro) {
                $ev = DB::select(
                    "SELECT v.persona_id, v.fuente, v.fuente_id, v.instante, c.descripcion AS camara
                     FROM v_acceso_eventos v
                     JOIN (
                         SELECT v2.persona_id, MAX(v2.instante) AS inst
                         FROM v_acceso_eventos v2
                         WHERE v2.local_id = ? AND v2.sentido = 'entrada' AND v2.persona_id IS NOT NULL
                         GROUP BY v2.persona_id
                     ) m ON m.persona_id = v.persona_id AND m.inst = v.instante
                     LEFT JOIN camaras c ON c.id = v.camara_id
                     WHERE v.local_id = ? AND v.sentido = 'entrada'",
                    [$local_id, $local_id]
                );
                $evmap = [];
                foreach ($ev as $r) {
                    $pid = (int)$r["persona_id"];
                    if (!isset($evmap[$pid])) { $evmap[$pid] = $r; }
                }
                foreach ($dentro as $p) {
                    $pid = (int)$p["id"];
                    $foto = "";
                    $camara = "";
                    if (isset($evmap[$pid])) {
                        $foto = accesos_foto_url((string)$evmap[$pid]["fuente"], (int)$evmap[$pid]["fuente_id"]);
                        $camara = (string)($evmap[$pid]["camara"] ?? "");
                    }
                    if ($foto === "" && (int)$p["foto_id"] > 0) {
                        $foto = "./caras_procesadas/" . (int)$p["foto_id"] . ".jpg";
                    }
                    $items[] = [
                        "tipo"   => "persona",
                        "titulo" => persona_label($p["nombre"], $p["cod_interno"]),
                        "sub"    => dash_tiempo_relativo((string)$p["ult_entrada"]) . ($camara !== "" ? " · " . $camara : ""),
                        "foto"   => $foto,
                        "url"    => "?page=visitantes&mode=editar&id=" . $pid,
                    ];
                }
            }
        }

        echo json_encode([
            "ok"       => true,
            "modo"     => $modo,
            "aforo"    => (int)$aforo["actual"],
            "total"    => count($items),
            "items"    => $items,
        ], JSON_UNESCAPED_UNICODE);
        break;

    case "4": // dashboard: fragmentos en vivo (feed + dentro + falta)
        header("Content-Type: application/json; charset=utf-8");
        $dentro = dash_almas_dentro($local_id);
        $falta  = dash_falta_fichar($local_id);
        $aforo  = dash_aforo($local_id);
        echo json_encode([
            "ok"          => true,
            "feed"        => dash_feed_html($local_id, 10),
            "dentro"      => dash_dentro_html($local_id),
            "falta"       => dash_falta_html($local_id),
            "dentro_count"=> (int)$aforo["actual"],
            "falta_count" => count($falta),
            "updated"     => "hace un momento",
        ], JSON_UNESCAPED_UNICODE);
        break;

    case "5": // dashboard: estado de los daemons
        header("Content-Type: application/json; charset=utf-8");
        echo json_encode(["ok" => true, "html" => dash_daemons_html()], JSON_UNESCAPED_UNICODE);
        break;

    case "6": // dashboard: fijar el aforo actual sin recargar
        header("Content-Type: application/json; charset=utf-8");
        $nuevo = (int)($_GET["nuevo_aforo"] ?? -1);
        $loc = DB::selectOne("SELECT aforo_max FROM locales WHERE id = ?", [$local_id]);
        $max = (int)($loc["aforo_max"] ?? 0);
        if ($nuevo < 0) {
            echo json_encode(["ok" => false, "error" => "valor inválido"]);
            break;
        }
        if ($max > 0 && $nuevo > $max) { $nuevo = $max; }
        DB::execute("UPDATE locales SET aforo_actual = ? WHERE id = ?", [$nuevo, $local_id]);
        $a = dash_aforo($local_id);
        $sem_estado = $a["estado"] === "full"
            ? ("🔴 " . rf_term("aforo-full"))
            : ($a["estado"] === "warn" ? ("🟡 " . rf_term("aforo-warn")) : ("🟢 " . rf_term("aforo-ok")));
        $sem_txt = $sem_estado . " · " . $a["pct"] . "%";
        echo json_encode([
            "ok" => true, "actual" => $a["actual"], "max" => $a["max"],
            "pct" => $a["pct"], "estado" => $a["estado"], "sem_txt" => $sem_txt,
        ], JSON_UNESCAPED_UNICODE);
        break;

    case "7": // anillo: resumen de anomalías (semáforo "El Anillo arde") + cabecera del hub
        header("Content-Type: application/json; charset=utf-8");
        $daemons = dash_daemons();
        $en_pie = 0; $caidos = [];
        foreach ($daemons as $d) {
            if ($d["estado"] === "active") { $en_pie++; } else { $caidos[] = $d["nombre"]; }
        }
        $cam = DB::selectOne(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN encendida = 0 THEN 1 ELSE 0 END) AS apagadas
             FROM camaras WHERE local_id = ?",
            [$local_id]
        );
        $aforo = dash_aforo($local_id);
        $anomalias = 0; $detalle = [];
        if ((int)($cam["apagadas"] ?? 0) > 0) { $anomalias++; $detalle[] = (int)$cam["apagadas"] . " " . rf_term("camaras-apagadas"); }
        if (count($caidos) > 0)               { $anomalias++; $detalle[] = count($caidos) . " " . rf_term("centinelas-caidos"); }
        if ((int)$aforo["pct"] >= 85)         { $anomalias++; $detalle[] = "aforo al " . $aforo["pct"] . "%"; }
        echo json_encode([
            "ok"        => true,
            "daemons"   => ["en_pie" => $en_pie, "total" => count($daemons), "caidos" => $caidos],
            "camaras"   => ["total" => (int)($cam["total"] ?? 0), "apagadas" => (int)($cam["apagadas"] ?? 0)],
            "aforo"     => ["actual" => $aforo["actual"], "max" => $aforo["max"], "pct" => $aforo["pct"], "estado" => $aforo["estado"]],
            "anomalias" => $anomalias,
            "detalle"   => $detalle,
        ], JSON_UNESCAPED_UNICODE);
        break;

    case "1": // notificaciones sin ver
        $return = "false";
        $rows = DB::select(
            "SELECT v.fuente, v.fuente_id, v.camara_id, v.persona_id, v.instante AS created, v.sentido,
                    p.cod_interno, p.nombre, c.descripcion
             FROM v_acceso_eventos v
             JOIN personas p ON p.id = v.persona_id
             JOIN camaras c ON c.id = v.camara_id
             WHERE v.local_id = ? AND v.notificacion_vista = 0
             ORDER BY v.instante DESC LIMIT 5",
            [$local_id]
        );
        if ($rows) {
            $return = "truee###";
            foreach ($rows as $r) {
                $nombre = persona_label($r["nombre"], $r["cod_interno"]);
                $cam_desc = camara_label($r["descripcion"]);
                $mode = "-";
                if ($r["sentido"] === "entrada") {
                    $mode = "Entrada al local por " . $cam_desc;
                } elseif ($r["sentido"] === "salida") {
                    $mode = "Salida del local por " . $cam_desc;
                }
                $img = accesos_foto_url((string)$r["fuente"], (int)$r["fuente_id"]);
                if ($img === "") { $img = rf_avatar_fallback_rel(); }
                $return .= (int)$r["persona_id"] . "///" . $nombre . "///" . (int)$r["camara_id"] . "///" . $cam_desc . "///" . $mode . "///" . $img . "///" . $img . "///" . $r["created"] . "###";
            }
        }
        echo $return;
        break;

    case "2": // marcar notificaciones como leídas
        DB::execute(
            "UPDATE estancias e JOIN camaras c ON c.id = e.camara_id
             SET e.notificacion_vista = 1 WHERE c.local_id = ? AND e.notificacion_vista = 0",
            [$local_id]
        );
        DB::execute(
            "UPDATE cruces_lineas cl JOIN lineas l ON l.id = cl.linea_id JOIN camaras c ON c.id = l.camara_id
             SET cl.notificacion_vista = 1 WHERE c.local_id = ? AND cl.notificacion_vista = 0",
            [$local_id]
        );
        break;

    case "3": // series para el gráfico
        $labels = "";
        $datos1 = "";
        $datos2 = "";
        $filtro = $_GET["filtro"] ?? "dia";

        switch ($filtro) {
            case "dia":
                $labels = implode(",", array_map(fn($i) => str_pad($i, 2, "0", STR_PAD_LEFT), range(0, 23)));
                for ($i = 0; $i <= 23; $i++) {
                    $h1 = str_pad($i, 2, "0", STR_PAD_LEFT);
                    $h2 = str_pad($i + 1, 2, "0", STR_PAD_LEFT);
                    $datos1 .= cuenta_entradas($local_id, date("Y-m-d $h1:00:00"), date("Y-m-d $h2:00:00"));
                    $datos2 .= cuenta_entradas($local_id, date("Y-m-d $h1:00:00", strtotime("-1 days")), date("Y-m-d $h2:00:00", strtotime("-1 days")));
                    if ($i < 23) { $datos1 .= ","; $datos2 .= ","; }
                }
                break;

            case "semana":
                $labels = "lun,mar,mie,jue,vie,sab,dom";
                $dias = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"];
                for ($i = 1; $i <= 7; $i++) {
                    $dia = $dias[$i - 1];
                    $datos1 .= cuenta_entradas($local_id, date("Y-m-d 00:00:00", strtotime("$dia this week")), date("Y-m-d 23:59:59", strtotime("$dia this week")));
                    $datos2 .= cuenta_entradas($local_id, date("Y-m-d 00:00:00", strtotime("$dia last week")), date("Y-m-d 23:59:59", strtotime("$dia last week")));
                    if ($i < 7) { $datos1 .= ","; $datos2 .= ","; }
                }
                break;

            case "mes":
                for ($i = 1; $i <= 31; $i++) {
                    $label = str_pad($i, 2, "0", STR_PAD_LEFT);
                    $labels .= $label;
                    $datos1 .= cuenta_entradas($local_id, date("Y-m-$label 00:00:00"), date("Y-m-$label 23:59:59"));
                    $datos2 .= cuenta_entradas($local_id, date("Y-m-$label 00:00:00", strtotime("-1 month")), date("Y-m-$label 23:59:59", strtotime("-1 month")));
                    if ($i < 31) { $datos1 .= ","; $datos2 .= ","; $labels .= ","; }
                }
                break;

            case "anyo":
                $labels = "Ene,Feb,Mar,Abr,May,Jun,Jul,Ago,Sep,Oct,Nov,Dic";
                $meses = ["January","February","March","April","May","June","July","August","September","October","November","December"];
                for ($i = 1; $i <= 12; $i++) {
                    $label = str_pad($i, 2, "0", STR_PAD_LEFT);
                    $datos1 .= cuenta_entradas($local_id, date("Y-$label-01 00:00:00"), date("Y-$label-01 23:59:59"));
                    $datos2 .= cuenta_entradas($local_id, date("Y-$label-01 00:00:00", strtotime("-1 year")), date("Y-$label-01 23:59:59", strtotime("-1 year")));
                    if ($i < 12) { $datos1 .= ","; $datos2 .= ","; }
                }
                break;
        }

        echo $labels . "---" . $datos1 . "---" . $datos2;
        break;

    case "8": // fotos HQ: devuelve qué fotos ya tienen su versión HQ (x4plus) lista
        header("Content-Type: application/json; charset=utf-8");
        $ids = array_filter(array_map("intval", explode(",", (string)($_GET["ids"] ?? ""))));
        $hq = [];
        if ($ids) {
            $marcas = str_repeat("?,", count($ids) - 1) . "?";
            $rows = DB::select("SELECT id FROM fotos WHERE id IN ($marcas) AND generada_hq = 1", array_values($ids));
            foreach ($rows as $r) {
                $hq[] = (int)$r["id"];
            }
        }
        echo json_encode(["ok" => true, "hq" => $hq], JSON_UNESCAPED_UNICODE);
        break;

    case "11": // encendido/apagado global del motor (solo superadmin)
        header("Content-Type: application/json; charset=utf-8");
        if ((int)($_SESSION["admin"] ?? 0) !== 1) {
            echo json_encode(["ok" => false, "error" => "sin permisos"], JSON_UNESCAPED_UNICODE);
            break;
        }
        $accion = (string)($_GET["accion_power"] ?? "");
        if (!in_array($accion, ["off", "on"], true)) {
            echo json_encode(["ok" => false, "error" => "acción inválida"], JSON_UNESCAPED_UNICODE);
            break;
        }
        $script = RUTA_PROYECTO . "deploy/rf_power.sh";
        if (!is_file($script)) {
            echo json_encode(["ok" => false, "error" => "script de control no encontrado"], JSON_UNESCAPED_UNICODE);
            break;
        }
        $out = [];
        $retval = 0;
        exec("sudo -n " . escapeshellarg($script) . " " . escapeshellarg($accion) . " 2>&1", $out, $retval);
        $salida = trim(implode("\n", $out));
        if ($retval !== 0) {
            echo json_encode([
                "ok"     => false,
                "error"  => "el control falló (código " . $retval . ")",
                "salida" => $salida,
            ], JSON_UNESCAPED_UNICODE);
            break;
        }
        // Confirmar el estado real para no reportar un cambio que no ocurrió.
        $estadoOut = [];
        $estadoRc = 0;
        exec("sudo -n " . escapeshellarg($script) . " status 2>&1", $estadoOut, $estadoRc);
        $estado = trim(implode("\n", $estadoOut));
        echo json_encode([
            "ok"     => true,
            "estado" => ($estado === "on" ? "on" : "off"),
            "salida" => $salida,
        ], JSON_UNESCAPED_UNICODE);
        break;
}

/** Nº de personas distintas (no trabajadoras) que entraron en el rango. */
function cuenta_entradas($local_id, $desde, $hasta) {
    $r = DB::selectOne(
        "SELECT COUNT(DISTINCT v.persona_id) AS cuenta
         FROM v_acceso_eventos v
         JOIN personas p ON p.id = v.persona_id
         WHERE p.trabajador = 0 AND v.sentido = 'entrada' AND v.local_id = ? AND v.instante >= ? AND v.instante < ?",
        [$local_id, $desde, $hasta]
    );
    return $r ? (int)$r["cuenta"] : 0;
}
