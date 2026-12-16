<?php

/*
 * Dashboard — widgets (2026-08-19).
 * Funciones compartidas de datos y render para el nuevo dashboard "La Torre".
 * Se usan tanto desde pages/dashboard/list.php (render server-side) como desde
 * admin/accionesAjax.php (a=4 feed en vivo, a=5 daemons, a=6 aforo) para que
 * el refresco AJAX pinte EXACTAMENTE el mismo markup que la carga inicial.
 *
 * Todas las funciones reciben $local_id explícito (nunca dependen de sesión).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
require_once __DIR__ . "/../../includes/terminos.php";
require_once __DIR__ . "/../../includes/brand.php";

/* ---------------------------------------------------------------
 * Utilidades
 * ------------------------------------------------------------- */

/** Escapado para atributos onclick (patrón ui-common: verFoto('url','titulo')). */
function dash_js_quote($s) {
    return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
}

/** Tiempo relativo en castellano ("hace 3 min") o fecha corta si es antiguo. */
function dash_tiempo_relativo($fecha) {
    $ts = strtotime($fecha);
    if ($ts === false) { return ""; }
    $d = time() - $ts;
    if ($d < 60)  { return "hace " . max(1, $d) . " s"; }
    if ($d < 3600){ return "hace " . floor($d / 60) . " min"; }
    if ($d < 86400){ return "hace " . floor($d / 3600) . " h"; }
    return date("d/m H:i", $ts);
}

/** Primera foto EXISTENTE (caras_procesadas/<fid>.jpg) de una persona, o 0. */
function dash_foto_persona($persona_id) {
    $rows = DB::select(
        "SELECT f.id AS fid FROM fotos f JOIN estancias e ON e.id = f.estancia_id
         WHERE e.persona_id = ? ORDER BY f.id ASC",
        [(int)$persona_id]
    );
    foreach ($rows as $r) {
        $fid = (int)$r["fid"];
        if (foto_existe($fid)) { return $fid; }
    }
    return 0;
}

/** Primera foto EXISTENTE de varias personas en una sola consulta. */
function dash_fotos_personas(array $persona_ids) {
    $ids = array_values(array_unique(array_filter(array_map("intval", $persona_ids))));
    if (!$ids) { return []; }
    $in = implode(",", array_fill(0, count($ids), "?"));
    $rows = DB::select(
        "SELECT e.persona_id AS pid, f.id AS fid
         FROM fotos f JOIN estancias e ON e.id = f.estancia_id
         WHERE e.persona_id IN ($in)
         ORDER BY e.persona_id ASC, f.id ASC",
        $ids
    );
    $map = [];
    foreach ($rows as $r) {
        $pid = (int)$r["pid"];
        if (isset($map[$pid])) { continue; }
        $fid = (int)$r["fid"];
        if (foto_existe($fid)) { $map[$pid] = $fid; }
    }
    return $map;
}

/* ---------------------------------------------------------------
 * Datos agregados
 * ------------------------------------------------------------- */

/** Personas distintas con evento de entrada o salida (v_acceso_eventos) en el rango. */
function dash_movimientos_periodo($local_id, $desde, $hasta, $tipo) {
    $sentido = $tipo === "salida" ? "salida" : "entrada";
    $r = DB::selectOne(
        "SELECT COUNT(DISTINCT v.persona_id) AS cuenta
         FROM v_acceso_eventos v
         JOIN personas p ON p.id = v.persona_id
         WHERE v.sentido = ? AND v.local_id = ? AND v.instante >= ? AND v.instante <= ?",
        [$sentido, $local_id, $desde, $hasta]
    );
    return $r ? (int)$r["cuenta"] : 0;
}

/** Aforo del local: actual, máximo, % y semáforo (ok <60, warn 60-85, full >85). */
function dash_aforo($local_id) {
    $loc = DB::selectOne("SELECT nombre, url_logo, aforo_max, aforo_actual FROM locales WHERE id = ?", [(int)$local_id]);
    $max    = (int)($loc["aforo_max"] ?? 0);
    $actual = (int)($loc["aforo_actual"] ?? 0);
    $pct    = $max > 0 ? round($actual / $max * 100) : 0;
    $estado = $pct >= 85 ? "full" : ($pct >= 60 ? "warn" : "ok");
    return [
        "nombre" => (string)($loc["nombre"] ?? ""),
        "logo"   => (string)($loc["url_logo"] ?? ""),
        "max"    => $max,
        "actual" => $actual,
        "pct"    => $pct,
        "estado" => $estado,
    ];
}

/**
 * Personas que están DENTRO ahora mismo: su último evento de entrada
 * es más reciente que su último de salida (o nunca salieron). Requiere persona
 * asociada (en modo líneas los cruces sin identificar no cuentan aquí).
 */
function dash_almas_dentro($local_id) {
    $rows = DB::select(
        "SELECT p.id, p.cod_interno, p.nombre, MAX(v.instante) AS ultimo,
                MAX(CASE WHEN v.sentido = 'entrada' THEN v.instante END) AS ult_entrada
         FROM personas p
         JOIN v_acceso_eventos v ON v.persona_id = p.id
         WHERE v.local_id = ?
         GROUP BY p.id
         HAVING MAX(CASE WHEN v.sentido = 'entrada' THEN v.instante END)
              > COALESCE(MAX(CASE WHEN v.sentido = 'salida' THEN v.instante END), '1970-01-01 00:00:00')
         ORDER BY ultimo DESC",
        [(int)$local_id]
    );
    $map = dash_fotos_personas(array_column($rows, "id"));
    foreach ($rows as &$r) { $r["foto_id"] = $map[(int)$r["id"]] ?? 0; }
    return $rows;
}

/** Trabajadores del local que aún no tienen fichaje hoy (ordenados por horario esperado). */
function dash_falta_fichar($local_id) {
    $rows = DB::select(
        "SELECT p.id, p.cod_interno, p.nombre
         FROM personas p
         WHERE p.trabajador = 1 AND p.local_id = ?
           AND p.id NOT IN (SELECT persona_id FROM fichajes WHERE local_id = ? AND fecha = CURDATE())
         ORDER BY p.nombre ASC, p.cod_interno ASC",
        [(int)$local_id, (int)$local_id]
    );
    $map = dash_fotos_personas(array_column($rows, "id"));
    foreach ($rows as &$r) { $r["foto_id"] = $map[(int)$r["id"]] ?? 0; }
    return $rows;
}

/** Fichajes de HOY (fecha = CURDATE()) del local. */
function dash_fichajes_hoy($local_id) {
    return DB::select(
        "SELECT f.id AS fid, f.fecha, f.bloque, f.estado,
                f.entrada_hora, f.salida_hora,
                f.entrada_estancia_id, f.salida_estancia_id,
                p.id AS persona_id, p.cod_interno, p.nombre
         FROM fichajes f
         JOIN personas p ON p.id = f.persona_id
         WHERE f.local_id = ? AND f.fecha = CURDATE()
         ORDER BY COALESCE(f.entrada_hora, f.salida_hora) ASC, p.nombre ASC, f.bloque ASC",
        [(int)$local_id]
    );
}

/** Top visitantes del último mes (por nº de estancias). */
function dash_ranking($local_id, $limite = 5) {
    $rows = DB::select(
        "SELECT e.persona_id AS pid, p.cod_interno, p.nombre, COUNT(*) AS n, MAX(e.fecha_ini) AS ultima
         FROM estancias e
         JOIN personas p ON p.id = e.persona_id
         JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND e.fecha_ini >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
         GROUP BY e.persona_id
         ORDER BY n DESC, ultima DESC
         LIMIT " . (int)$limite,
        [(int)$local_id]
    );
    $map = dash_fotos_personas(array_column($rows, "pid"));
    foreach ($rows as &$r) { $r["foto_id"] = $map[(int)$r["pid"]] ?? 0; }
    return $rows;
}

/** Días distintos de presencia por persona (últimos 14 días) — para "rachas". */
function dash_rachas($local_id, $limite = 3) {
    return DB::select(
        "SELECT e.persona_id AS pid, p.cod_interno, p.nombre,
                COUNT(DISTINCT DATE(e.fecha_ini)) AS dias
         FROM estancias e
         JOIN personas p ON p.id = e.persona_id
         JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND e.fecha_ini >= DATE_SUB(CURDATE(), INTERVAL 14 DAY)
         GROUP BY e.persona_id
         ORDER BY dias DESC, p.nombre ASC
         LIMIT " . (int)$limite,
        [(int)$local_id]
    );
}

/** Primera persona en cruzar hoy (el "alma madrugadora"). */
function dash_madrugadora($local_id) {
    $r = DB::selectOne(
        "SELECT p.id, p.cod_interno, p.nombre, MIN(e.fecha_ini) AS t
         FROM estancias e
         JOIN personas p ON p.id = e.persona_id
         JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND DATE(e.fecha_ini) = CURDATE()
         GROUP BY e.persona_id
         ORDER BY t ASC LIMIT 1",
        [(int)$local_id]
    );
    return $r ? $r : null;
}

/** Hora de hoy con más actividad (el "pico del asedio"). */
function dash_pico_hoy($local_id) {
    $r = DB::selectOne(
        "SELECT HOUR(e.fecha_ini) AS h, COUNT(*) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND DATE(e.fecha_ini) = CURDATE()
         GROUP BY h ORDER BY n DESC, h ASC LIMIT 1",
        [(int)$local_id]
    );
    return $r ? $r : null;
}

/** Cámara más activa hoy (el "vigía incansable"). */
function dash_vigia($local_id) {
    $r = DB::selectOne(
        "SELECT c.id, c.descripcion, COUNT(*) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND DATE(e.fecha_ini) = CURDATE()
         GROUP BY e.camara_id ORDER BY n DESC LIMIT 1",
        [(int)$local_id]
    );
    return $r ? $r : null;
}

/** Matriz de calor 7×24 (días Lun..Dom × horas) de los últimos 7 días. */
function dash_heatmap($local_id, $dias = 7) {
    $rows = DB::select(
        "SELECT DAYOFWEEK(e.fecha_ini) AS dow, HOUR(e.fecha_ini) AS h, COUNT(*) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND e.fecha_ini >= DATE_SUB(CURDATE(), INTERVAL " . (int)$dias . " DAY)
         GROUP BY dow, h",
        [(int)$local_id]
    );
    $mat = array_fill(0, 7, array_fill(0, 24, 0));
    $max = 1;
    foreach ($rows as $r) {
        $dow = (int)$r["dow"];            // 1=Dom .. 7=Sáb
        $idx = ($dow + 5) % 7;            // -> 0=Lun .. 6=Dom
        $v = (int)$r["n"];
        $mat[$idx][(int)$r["h"]] = $v;
        $max = max($max, $v);
    }
    return [$mat, $max];
}

/**
 * Profecía de afluencia: serie real de hoy (por hora) vs esperada
 * (media del mismo día de semana de las últimas 4 semanas).
 */
function dash_profecia($local_id) {
    $hoy_dow = (int)date("w") + 1;        // DAYOFWEEK MySQL: hoy
    $rows = DB::select(
        "SELECT HOUR(e.fecha_ini) AS h, COUNT(DISTINCT e.persona_id) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND e.fecha_ini >= DATE_SUB(CURDATE(), INTERVAL 28 DAY)
           AND e.fecha_ini < CURDATE() AND DAYOFWEEK(e.fecha_ini) = ?
         GROUP BY h",
        [(int)$local_id, $hoy_dow]
    );
    $esperado = array_fill(0, 24, 0);
    foreach ($rows as $r) { $esperado[(int)$r["h"]] = round((int)$r["n"] / 4); }

    $rows2 = DB::select(
        "SELECT HOUR(e.fecha_ini) AS h, COUNT(DISTINCT e.persona_id) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND DATE(e.fecha_ini) = CURDATE()
         GROUP BY h",
        [(int)$local_id]
    );
    $real = array_fill(0, 24, 0);
    foreach ($rows2 as $r) { $real[(int)$r["h"]] = (int)$r["n"]; }

    $ahora = (int)date("G");
    $total_esperado = array_sum($esperado);
    $total_real = array_sum($real);
    $pico_h = 0; $pico_v = 0;
    foreach ($esperado as $h => $v) { if ($v > $pico_v) { $pico_v = $v; $pico_h = $h; } }
    return [
        "esperado" => $esperado, "real" => $real, "ahora" => $ahora,
        "total_esperado" => $total_esperado, "total_real" => $total_real,
        "pico_h" => $pico_h, "pico_v" => $pico_v,
    ];
}

/** Cámaras por actividad del mes (para el donut "La Puerta vs Las Cámaras"). */
function dash_camaras_actividad($local_id, $limite = 5) {
    $rows = DB::select(
        "SELECT c.id, c.descripcion, COUNT(*) AS n
         FROM estancias e JOIN camaras c ON c.id = e.camara_id
         WHERE c.local_id = ? AND e.fecha_ini >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
         GROUP BY c.id
         ORDER BY n DESC
         LIMIT " . (int)$limite,
        [(int)$local_id]
    );
    return $rows;
}

/* ---------------------------------------------------------------
 * Estado de los daemons (systemd)
 * ------------------------------------------------------------- */

/**
 * Estados de VARIOS servicios systemd en UNA sola llamada (con caché corta
 * compartida entre peticiones).
 *
 * Antes cada `dash_daemon_estado()` lanzaba un `systemctl is-active` (fork +
 * round-trip a systemd). Los polls del panel (a=5 cada 10 s y a=7 cada 15 s, en
 * TODAS las páginas) pedían los 6 centinelas -> ~6 forks por petición, que es
 * lo que mantenía php-fpm al ~45 % de CPU. Ahora: un único
 * `systemctl is-active svc1 svc2 ...` y un fichero de caché con TTL de 5 s en
 * /tmp para que N peticiones/clientes compartan el mismo sondeo. Solo afecta al
 * semáforo del panel; nunca a la decisión de reconocimiento.
 */
function dash_daemons_estados(array $svcs) {
    if (!$svcs) { return []; }
    $ttl = 5; // segundos
    $cache_file = sys_get_temp_dir() . "/rf_daemon_state_" . md5(RUTA_PROYECTO) . ".json";
    $cached = [];
    if (is_file($cache_file) && (time() - (int)@filemtime($cache_file)) < $ttl) {
        $j = json_decode((string)@file_get_contents($cache_file), true);
        if (is_array($j)) { $cached = $j; }
    }
    $missing = array_values(array_diff($svcs, array_keys($cached)));
    if ($missing && function_exists("shell_exec")) {
        $cmd = "systemctl is-active "
            . implode(" ", array_map("escapeshellarg", $missing)) . " 2>/dev/null";
        $out = preg_split('/\s+/', trim((string)@shell_exec($cmd)));
        foreach ($missing as $i => $svc) {
            $st = trim((string)($out[$i] ?? ""));
            $cached[$svc] = ($st !== "") ? $st : "unknown";
        }
        @file_put_contents($cache_file, json_encode($cached), LOCK_EX);
    }
    $res = [];
    foreach ($svcs as $svc) {
        $res[$svc] = $cached[$svc] ?? "unknown";
    }
    return $res;
}

/** Estado de un servicio systemd ("active", "inactive", "failed", "unknown"). */
function dash_daemon_estado($svc) {
    $m = dash_daemons_estados([$svc]);
    return $m[$svc] ?? "unknown";
}

/** Lista de daemons con estado (los 6 centinelas). */
function dash_daemons() {
    $lista = [
        ["svc" => "rf-capturador",   "term" => "daemon-vigia",       "emoji" => "📡", "rol" => "Graba movimientos", "lore" => "el-vigia"],
        ["svc" => "rf-detector",     "term" => "daemon-rastreador",  "emoji" => "🐺", "rol" => "Cruces + caras",      "lore" => "el-rastreador"],
        ["svc" => "rf-clasificador", "term" => "daemon-mirada",      "emoji" => "👁️", "rol" => "Ingesta a la BD",    "lore" => "la-mirada"],
        ["svc" => "rf-vinculador",   "term" => "daemon-atador",      "emoji" => "⛓️", "rol" => "Vídeo ↔ personas",  "lore" => "el-atador"],
        ["svc" => "rf-conciliador",  "term" => "daemon-conciliador", "emoji" => "⚖️", "rol" => "Fichajes diarios",  "lore" => "el-conciliador"],
        ["svc" => "rf-live",         "term" => "daemon-mensajero",   "emoji" => "📯", "rol" => "Snapshots en vivo", "lore" => "el-mensajero"],
    ];
    // Un solo `systemctl is-active` (con caché de 5 s) para los 6 centinelas.
    $estados = dash_daemons_estados(array_column($lista, "svc"));
    foreach ($lista as &$d) {
        $d["nombre"] = rf_term($d["term"]);
        $st = $estados[$d["svc"]] ?? "unknown";
        $d["estado"] = $st;
        if ($st === "active")       { $d["clase"] = "active";   $d["term_estado"] = "estado-en-pie"; }
        elseif ($st === "failed")   { $d["clase"] = "failed";   $d["term_estado"] = "estado-caido"; }
        elseif ($st === "inactive") { $d["clase"] = "idle";     $d["term_estado"] = "estado-dormido"; }
        else                        { $d["clase"] = "unknown";  $d["term_estado"] = "estado-desconocido"; }
        $d["texto"] = rf_term($d["term_estado"]);
    }
    return $lista;
}

/**
 * Estado global del motor ("on"/"off") según el centinela principal
 * (rf-capturador). Es lo que mueve el botón Apagar/Encender el Ojo.
 */
function dash_power_estado() {
    // "Encendido" si CUALQUIER servicio del motor está vivo. Mirar solo el
    // capturador ocultaba detectores/pipeline huérfanos tras un apagado parcial.
    foreach (["rf-capturador", "rf-detector", "rf-pipeline", "rf-clasificador", "rf-reprocesa"] as $svc) {
        if (dash_daemon_estado($svc) === "active") { return "on"; }
    }
    return "off";
}

/* ---------------------------------------------------------------
 * Render de fragmentos (usados por list.php y por el AJAX)
 * ------------------------------------------------------------- */

/** Feed en vivo: últimos movimientos con miniatura de cara. */
function dash_feed_html($local_id, $limite = 10) {
    $rows = DB::select(
        "SELECT e.id, e.fecha_ini, e.persona_id, e.camara_id, c.descripcion AS cam,
                CASE WHEN lo.modo_acceso = 'camaras' THEN ac.sentido ELSE NULL END AS sentido,
                p.cod_interno, p.nombre
         FROM estancias e
         JOIN camaras c ON c.id = e.camara_id
         JOIN locales lo ON lo.id = c.local_id
         LEFT JOIN acceso_camaras ac ON ac.camara_id = e.camara_id AND ac.local_id = c.local_id
         JOIN personas p ON p.id = e.persona_id
         WHERE c.local_id = ?
         ORDER BY e.id DESC LIMIT " . (int)$limite,
        [(int)$local_id]
    );
    if (!$rows) {
        return '<div class="empty-state"><div class="empty-state__icon">🕸️</div>'
            . '<div class="empty-state__title">' . rf_term_html("feed-vacio") . '</div>'
            . '<div class="empty-state__hint">' . rf_term_html("feed-vacio-hint") . '</div></div>';
    }
    $fids = DB::select(
        "SELECT estancia_id, MIN(id) AS fid FROM fotos WHERE estancia_id IN ("
        . implode(",", array_map("intval", array_column($rows, "id")))
        . ") GROUP BY estancia_id"
    );
    $foto_por_est = [];
    foreach ($fids as $f) { $foto_por_est[(int)$f["estancia_id"]] = (int)$f["fid"]; }

    $out = "";
    $i = 0;
    foreach ($rows as $r) {
        $nombre = persona_label($r["nombre"], $r["cod_interno"]);
        $fid = $foto_por_est[(int)$r["id"]] ?? 0;
        $img = "./caras_procesadas/" . $fid . ".jpg";
        if ($r["sentido"] === "entrada")      { $tag = "entrada"; $tag_txt = "⚔️ Entrada"; }
        elseif ($r["sentido"] === "salida")   { $tag = "salida";  $tag_txt = "🚪 Salida"; }
        else                              { $tag = "mov";     $tag_txt = "👣 " . rf_term_html("tag-acceso"); }
        $titulo = $nombre . " · " . $r["cam"];
        $out .= '<div class="feed-item" style="--i:' . $i . '">'
            . '<img class="feed-avatar" src="' . htmlspecialchars($img) . '" alt="Foto de ' . htmlspecialchars($nombre) . '" loading="lazy"'
            . ' onclick="verFoto(\'' . dash_js_quote($img) . '\',\'' . dash_js_quote($titulo) . '\')"'
            . ' onerror="this.onerror=null;this.src=\'' . rf_avatar_fallback_rel() . '\';">'
            . '<div class="feed-item__body">'
            . '<div class="feed-item__name">' . persona_link((int)$r["persona_id"], $nombre)
            . ' <span class="feed-item__tag feed-item__tag--' . $tag . '">' . $tag_txt . '</span></div>'
            . '<div class="feed-item__meta">📷 ' . camara_link((int)$r["camara_id"], $r["cam"]) . ' · ' . dash_tiempo_relativo($r["fecha_ini"]) . '</div>'
            . '</div>'
            . ($i === 0 ? '<span class="feed-item__dot" aria-hidden="true"></span>' : '')
            . '</div>';
        $i++;
    }
    return $out;
}

/** Quién está dentro ahora: pila de avatares + lista. */
function dash_dentro_html($local_id) {
    $dentro = dash_almas_dentro($local_id);
    if (!$dentro) {
        return '<div class="empty-state"><div class="empty-state__icon">🕊️</div>'
            . '<div class="empty-state__title">' . rf_term_html("dentro-vacio") . '</div>'
            . '<div class="empty-state__hint">' . rf_term_html("dentro-vacio-hint") . '</div></div>';
    }
    $out = '<div class="avatar-stack" aria-hidden="true">';
    foreach ($dentro as $i => $p) {
        if ($i >= 6) { break; }
        $img = "./caras_procesadas/" . (int)$p["foto_id"] . ".jpg";
        $out .= '<img class="avatar-stack__img" src="' . htmlspecialchars($img) . '" alt="" loading="lazy"'
            . ' onerror="this.onerror=null;this.src=\'' . rf_avatar_fallback_rel() . '\';">';
    }
    if (count($dentro) > 6) {
        $out .= '<span class="avatar-stack__more">+' . (count($dentro) - 6) . '</span>';
    }
    $aforo_actual = (int)dash_aforo($local_id)["actual"];
    $out .= '</div>'
        . '<div class="inside-now__count tnum"><span class="count-up" data-count="' . $aforo_actual . '">' . $aforo_actual . '</span>'
        . ' <span class="inside-now__lbl">' . rf_term_html("dash-almas-dentro") . '</span></div>'
        . '<ul class="inside-now__list">';
    foreach ($dentro as $p) {
        $nombre = persona_label($p["nombre"], $p["cod_interno"]);
        $img = "./caras_procesadas/" . (int)$p["foto_id"] . ".jpg";
        $out .= '<li class="inside-now__li">'
            . '<img class="inside-now__avatar" src="' . htmlspecialchars($img) . '" alt="" loading="lazy"'
            . ' onerror="this.onerror=null;this.src=\'' . rf_avatar_fallback_rel() . '\';">'
            . '<span class="inside-now__name">' . persona_link((int)$p["id"], $nombre) . '</span>'
            . '<span class="inside-now__when">' . dash_tiempo_relativo($p["ultimo"]) . '</span>'
            . '</li>';
    }
    $out .= '</ul>';
    return $out;
}

/** Quién falta por fichar hoy. */
function dash_falta_html($local_id) {
    $hay_trabajadores = (int)(DB::selectOne("SELECT COUNT(*) AS n FROM personas WHERE local_id = ? AND trabajador = 1", [(int)$local_id])["n"] ?? 0);
    if ($hay_trabajadores === 0) {
        return '<div class="empty-state"><div class="empty-state__icon">🫏</div>'
            . '<div class="empty-state__title">' . rf_term_html("falta-sin-legion") . '</div>'
            . '<div class="empty-state__hint">' . rf_term_html("falta-sin-legion-hint") . '</div></div>';
    }
    $falta = dash_falta_fichar($local_id);
    if (!$falta) {
        return '<div class="empty-state"><div class="empty-state__icon">🛡️</div>'
            . '<div class="empty-state__title">' . rf_term_html("falta-guardia-completa") . '</div>'
            . '<div class="empty-state__hint">' . rf_term_html("falta-guardia-hint") . '</div></div>';
    }
    $loc = DB::selectOne("SELECT hora_entrada1, hora_entrada2, jornada_partida FROM locales WHERE id = ?", [(int)$local_id]);
    $hora_esp = $loc && $loc["hora_entrada1"] ? substr($loc["hora_entrada1"], 0, 5) : "";
    $out = '<ul class="missing__list">';
    foreach ($falta as $p) {
        $nombre = persona_label($p["nombre"], $p["cod_interno"]);
        $img = "./caras_procesadas/" . (int)$p["foto_id"] . ".jpg";
        $out .= '<li class="missing__li">'
            . '<img class="missing__avatar" src="' . htmlspecialchars($img) . '" alt="" loading="lazy"'
            . ' onerror="this.onerror=null;this.src=\'' . rf_avatar_fallback_rel() . '\';">'
            . '<span class="missing__name">' . persona_link((int)$p["id"], $nombre) . '</span>'
            . '<span class="missing__when">' . ($hora_esp !== "" ? "🕐 esperado ~" . $hora_esp : "sin horario") . '</span>'
            . '</li>';
    }
    $out .= '</ul>';
    return $out;
}

/** Fichajes de hoy: tabla compacta (trabajador, entrada, salida, duración, estado). */
function dash_fichajes_html($local_id) {
    $rows = dash_fichajes_hoy($local_id);
    if (!$rows) {
        return '<div class="empty-state"><div class="empty-state__icon">🕰️</div>'
            . '<div class="empty-state__title">Aún no hay fichajes hoy</div>'
            . '<div class="empty-state__hint">' . rf_term_html("fichajes-vacio-hint") . '</div></div>';
    }

    $js_quote = function ($s) {
        return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
    };
    $foto_por_persona = dash_fotos_personas(array_column($rows, "persona_id"));

    $out = '<div class="table-wrap dash-fichajes">';
    $out .= '<table class="table table-report table-report--bordered w-full">';
    $out .= '<thead><tr>'
        . '<th class="border-b-2 text-center">TRABAJADOR</th>'
        . '<th class="border-b-2 text-center">ENTRADA</th>'
        . '<th class="border-b-2 text-center">SALIDA</th>'
        . '<th class="border-b-2 text-center">DURACIÓN</th>'
        . '<th class="border-b-2 text-center">ESTADO</th>'
        . '</tr></thead><tbody>';

    $par = "odd";
    foreach ($rows as $r) {
        $nombre  = persona_label($r["nombre"], $r["cod_interno"]);
        $fid     = (int)($foto_por_persona[(int)$r["persona_id"]] ?? 0);
        $avatar  = "./caras_procesadas/" . $fid . ".jpg";

        $entrada = $r["entrada_hora"] ? date("H:i", strtotime($r["entrada_hora"])) : "—";
        $salida  = $r["salida_hora"]  ? date("H:i", strtotime($r["salida_hora"]))  : "—";

        $duracion = "—";
        if ($r["entrada_hora"] && $r["salida_hora"]) {
            $duracion = formato_duracion(strtotime($r["salida_hora"]) - strtotime($r["entrada_hora"]));
        }

        $estado = ($r["estado"] === "conciliado")
            ? '<span class="tendencia-pill tendencia-pill--up">Conciliado</span>'
            : '<span class="tendencia-pill tendencia-pill--flat">Provisional</span>';

        $out .= '<tr class="' . $par . '">'
            . '<td class="border-b">'
            . '<div class="flex items-center gap-2">'
            . '<img class="img-thumb" src="' . htmlspecialchars($avatar) . '" alt="" loading="lazy"'
            . ' onerror="this.onerror=null;this.src=\'' . rf_avatar_fallback_rel() . '\';">'
            . '<span class="truncate">' . persona_link((int)$r["persona_id"], $nombre) . '</span>'
            . '</div></td>'
            . '<td class="border-b text-center tnum">' . htmlspecialchars($entrada) . '</td>'
            . '<td class="border-b text-center tnum">' . htmlspecialchars($salida) . '</td>'
            . '<td class="border-b text-center">' . htmlspecialchars($duracion) . '</td>'
            . '<td class="border-b text-center">' . $estado . '</td>'
            . '</tr>';
        $par = ($par === "odd") ? "pair" : "odd";
    }
    $out .= '</tbody></table></div>';
    return $out;
}

/** Tiles de estado de los 6 daemons. */
function dash_daemons_html() {
    $daemons = dash_daemons();
    $out = "";
    foreach ($daemons as $d) {
        $out .= '<div class="daemon-tile daemon-tile--' . $d["clase"] . '" data-svc="' . htmlspecialchars($d["svc"]) . '" data-lore="' . htmlspecialchars($d["lore"]) . '">'
            . '<span class="daemon-tile__led" aria-hidden="true"></span>'
            . '<div class="daemon-tile__emoji" aria-hidden="true">' . $d["emoji"] . '</div>'
            . '<div class="daemon-tile__name">' . htmlspecialchars($d["nombre"]) . '</div>'
            . '<div class="daemon-tile__svc">' . htmlspecialchars($d["svc"]) . '</div>'
            . '<div class="daemon-tile__estado">' . rf_term_html($d["term_estado"]) . '</div>'
            . '</div>';
    }
    return $out;
}
