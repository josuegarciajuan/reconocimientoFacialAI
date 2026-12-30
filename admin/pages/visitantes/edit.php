<?php

/* 
 * Perfil de persona + galería (REFACTOR Fase 4c): PDO (B9).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/avatars.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/rutas_sesiones.php";
require_once __DIR__ . "/../../includes/brand.php";

$local_id = (int)($_SESSION["local_id"] ?? 0);
$persona_id = (int)($_GET["id"] ?? 0);

$persona = DB::selectOne('SELECT * FROM personas WHERE id = ?', [$persona_id]);
if (!$persona) {
    echo "Persona no encontrada";
    return;
}
/* Una ficha absorbida por una fusión no se muestra: redirige a su canónico
   vivo (siguiendo la cadena `fusionada_en`, con tope para no colgarse en un
   ciclo de datos corrupto). */
if ((string)($persona["estado"] ?? "") === "fusionada") {
    $destino = $persona["fusionada_en"] ?? null;
    $vistos = [$persona_id => true];
    $guard = 0;
    while ($destino !== null && (int)$destino > 0 && !isset($vistos[(int)$destino]) && $guard++ < 10) {
        $vistos[(int)$destino] = true;
        $siguiente = DB::selectOne('SELECT estado, fusionada_en FROM personas WHERE id = ?', [(int)$destino]);
        if (!$siguiente) { break; }
        if ((string)($siguiente["estado"] ?? "") !== "fusionada") {
            header("Location: ?page=visitantes&mode=editar&id=" . (int)$destino);
            exit;
        }
        $destino = $siguiente["fusionada_en"] ?? null;
    }
    // Canónico no resoluble (cadena rota o ciclo): no se pinta una ficha muerta.
    echo "Persona fusionada; su ficha canónica no está disponible.";
    return;
}
/* Aislamiento por local: una persona solo es visible en su local. Las
   personas antiguas sin local_id se dejan pasar, pero todas sus consultas
   quedan además acotadas a las cámaras de la sesión. */
if ((string)($persona["local_id"] ?? "") !== "" && (string)$persona["local_id"] !== (string)$local_id) {
    echo "Persona no encontrada";
    return;
}
$nombre_pers = ($persona["nombre"] !== "") ? $persona["nombre"] : $persona["cod_interno"];

$imagen_perfil = foto_persona_reciente_url($persona_id, ["local_id" => $local_id]);
$imagen_perfil_src = $imagen_perfil !== "" ? $imagen_perfil : rf_avatar_fallback_rel();
$avatar_url = avatar_url($persona_id);
$videos_habilitados = function_exists("videos_habilitados") && videos_habilitados();

// cámaras del local + nº de estancias por cámara (una sola consulta agregada,
// sin N+1 por cámara)
$camaras = DB::select("SELECT * FROM camaras WHERE local_id = ?", [$local_id]);
$counts = [];
foreach ($camaras as $c) {
    $counts[(int)$c["id"]] = 0;
}
foreach (DB::select(
    "SELECT e.camara_id, COUNT(*) AS n
     FROM estancias e JOIN camaras c ON c.id = e.camara_id
     WHERE e.persona_id = ? AND c.local_id = ?
     GROUP BY e.camara_id",
    [$persona_id, $local_id]
) as $row) {
    $counts[(int)$row["camara_id"]] = (int)$row["n"];
}

// escapado para atributos onclick (patrón ui-common: verFoto('url','titulo'))
$js_quote = function ($s) {
    return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
};

// galería de fotos (estancias + fotos)
$galeria = [];  // [{fecha_ini, fecha_fin, fotos: [ids]}]
$audit_by_foto = [];
$audit_rows = DB::select(
    "SELECT fa.foto_id, fa.classification, fa.classification_phase, fa.attributes_json
     FROM foto_audits fa JOIN fotos f ON f.id = fa.foto_id
     JOIN estancias e ON e.id = f.estancia_id
     JOIN camaras c ON c.id = e.camara_id
     WHERE e.persona_id = ? AND c.local_id = ? ORDER BY fa.id DESC",
    [$persona_id, $local_id]
);
foreach ($audit_rows as $ar) {
    $audit_by_foto[(int)$ar["foto_id"]][] = $ar;
}
$audit_events_by_foto = [];
$event_rows = DB::select(
    "SELECT foto_id, event_type, from_person_code, to_person_code, event_at
     FROM foto_audit_events WHERE foto_id IN
     (SELECT f.id FROM fotos f
      JOIN estancias e ON e.id = f.estancia_id
      JOIN camaras c ON c.id = e.camara_id
      WHERE e.persona_id = ? AND c.local_id = ?)
     ORDER BY id ASC", [$persona_id, $local_id]
);
foreach ($event_rows as $event) {
    $audit_events_by_foto[(int)$event["foto_id"]][] = $event;
}
$estancias = DB::select(
    "SELECT e.* FROM estancias e
     JOIN camaras c ON c.id = e.camara_id
     WHERE e.persona_id = ? AND c.local_id = ?
     ORDER BY e.id ASC",
    [$persona_id, $local_id]
);
$cam_nombre = [];
foreach ($camaras as $c) {
    $cam_nombre[(int)$c["id"]] = camara_label((string)$c["descripcion"]);
}

/* Todas las fotos de la persona en UNA sola consulta, ya ordenadas de más
 * reciente a más antigua por el instante REAL de captura (`captured_at`, con
 * respaldo en `estancias.fecha_ini` para filas antiguas sin backfill) y, a
 * igualdad de instante, por id descendente (orden estable). */
$fotos_persona_ordenadas = DB::select(
    "SELECT f.id, f.estancia_id, f.captured_at, f.original_width, f.original_height,
            f.processed_width, f.processed_height, f.original_face_width, f.original_face_height,
            f.quality_label, f.sr_applied, f.display_upscaled,
            e.fecha_ini, e.fecha_fin, e.camara_id, c.descripcion AS camara_descripcion
     FROM fotos f
     JOIN estancias e ON e.id = f.estancia_id
     JOIN camaras c ON c.id = e.camara_id
     WHERE e.persona_id = ? AND c.local_id = ?
     ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC",
    [$persona_id, $local_id]
);
foreach ($fotos_persona_ordenadas as $f) {
    $cam_id_e = (int)$f["camara_id"];
    $galeria[] = [
        "fecha"     => (string)($f["captured_at"] ?? $f["fecha_ini"]),
        "camara_id" => $cam_id_e,
        "camara"    => $cam_nombre[$cam_id_e] ?? camara_label((string)($f["camara_descripcion"] ?? "")),
        "foto"      => $f,
    ];
}

// vídeos de movimiento vinculados a la persona (vía estancias.video_id).
// Interruptor global: con RF_VIDEOS_ENABLED=0 no se consultan ni se muestran.
$videos_persona = [];
if ($videos_habilitados) {
    $videos_persona = DB::select(
        "SELECT DISTINCT v.id, v.camara_id, v.fecha_ini, v.poster, v.nombre, c.descripcion AS camara_nombre
         FROM videos v
         JOIN estancias e ON e.video_id = v.id
         JOIN camaras c ON c.id = v.camara_id
         WHERE e.persona_id = ? AND c.local_id = ?
         ORDER BY v.fecha_ini DESC",
        [$persona_id, $local_id]
    );
}

// cruces de línea atribuidos a la persona (persona efectiva: manual manda; si
// no, la identidad actual del avistamiento asociado y, si no, la caché).
$persona_expr = "CASE WHEN cl.asociacion_bloqueada = 1 THEN cl.persona_id ELSE COALESCE(av.persona_id, cl.persona_id) END";
$cruces_cnt = DB::selectOne(
    "SELECT COUNT(*) AS n FROM cruces_lineas cl
     JOIN lineas l ON l.id = cl.linea_id
     JOIN camaras c ON c.id = l.camara_id
     LEFT JOIN avistamientos av ON av.id = cl.avistamiento_id
     WHERE ($persona_expr) = ? AND c.local_id = ?
       AND cl.estado_asociacion IN ('identificado_auto','identificado_manual')",
    [$persona_id, $local_id]
);
$num_cruces = $cruces_cnt ? (int)$cruces_cnt["n"] : 0;

$cruces_recientes = DB::select(
    "SELECT COALESCE(cl.capture_ts, cl.fecha) AS fecha, cl.direccion, cl.estado_asociacion,
            l.nombre AS linea_nombre, c.descripcion AS camara
     FROM cruces_lineas cl
     JOIN lineas l ON l.id = cl.linea_id
     JOIN camaras c ON c.id = l.camara_id
     LEFT JOIN avistamientos av ON av.id = cl.avistamiento_id
     WHERE ($persona_expr) = ? AND c.local_id = ?
       AND cl.estado_asociacion IN ('identificado_auto','identificado_manual')
     ORDER BY cl.created DESC LIMIT 10",
    [$persona_id, $local_id]
);

// rutas recientes de la persona (sesiones de actividad, libs/rutas_sesiones.php)
$foto_resaltada = (int)($_GET["foto_id"] ?? 0);
$rutas_recientes = [];
try {
    rutas_procesar_pendientes($local_id, 50);
    $rutas_recientes = rutas_listar($local_id, ["persona_id" => $persona_id], 10, 0);
} catch (Throwable $e) {
    error_log("[visitantes edit] rutas local $local_id persona $persona_id: " . $e->getMessage());
    $rutas_recientes = [];
}

// métricas resumidas para la cabecera compacta
$num_presencias = count($estancias);
$num_camaras_vistas = 0;
foreach ($counts as $n_cam) { if ($n_cam > 0) { $num_camaras_vistas++; } }
$num_videos = count($videos_persona);
$ultima_vista = "";
if ($estancias) {
    $ult = end($estancias);
    $ts_ult = strtotime((string)$ult["fecha_ini"]);
    $ultima_vista = $ts_ult ? date("d/m/Y H:i", $ts_ult) : (string)$ult["fecha_ini"];
}
?>

<div class="intro-y box mt-5">
    <div class="rf-persona-hero">
        <div class="rf-persona-hero__media">
            <img alt="Foto de perfil de <?= htmlspecialchars($persona["nombre"]); ?>" src="<?= htmlspecialchars($imagen_perfil_src); ?>" onerror="this.onerror=null;this.src='<?= htmlspecialchars(rf_avatar_fallback_rel(), ENT_QUOTES); ?>';">
            <?php if ($avatar_url !== ""): ?>
            <img alt="Avatar de <?= htmlspecialchars($persona["nombre"]); ?>"
                 title="<?= htmlspecialchars(rf_term("avatar-monigote"), ENT_QUOTES); ?>"
                 style="width:44px;height:44px;object-fit:contain;border-radius:9999px;background:#111;border:1px solid #333;margin-top:-24px;margin-left:56px;position:relative"
                 src="<?= htmlspecialchars($avatar_url); ?>">
            <?php endif; ?>
        </div>

        <div class="rf-persona-hero__data">
            <span class="rf-persona-hero__name"><?= htmlspecialchars($nombre_pers); ?></span>
            <span class="rf-persona-hero__meta">ID <?= $persona_id; ?> · Código <?= htmlspecialchars($persona["cod_interno"]); ?><?= $ultima_vista !== "" ? " · Última vista " . htmlspecialchars($ultima_vista) : ""; ?></span>
            <div class="flex flex-wrap items-center gap-2 mt-1">
                <input type="text" class="input border" value="<?= htmlspecialchars($persona["nombre"]); ?>" onblur="cambiar_nombre(this.value,<?= $persona_id; ?>)" style="max-width:16rem" aria-label="Nombre">
                <label class="flex items-center gap-1 text-xs text-gray-600 dark:text-gray-300 cursor-pointer">
                    <input type="checkbox" name="trabajador_edit" id="trabajador_edit" value="1" <?php if ((int)$persona["trabajador"] === 1) { echo "checked='checked'"; } ?> onclick="cambiar_trabajador(<?= $persona_id; ?>)"> Trabajador
                </label>
                <span style="display:none" id="cargador<?= $persona_id; ?>"></span>
                <span style="display:none" id="cargador2<?= $persona_id; ?>"></span>
            </div>
            <div class="flex flex-wrap items-center gap-2 mt-2">
                <button type="button" class="button bg-theme-2 text-white shadow-md rf-im-unir"
                        data-id="<?= $persona_id; ?>"
                        data-label="<?= htmlspecialchars(persona_label($persona["nombre"], $persona["cod_interno"]), ENT_QUOTES); ?>"
                        data-cod="<?= htmlspecialchars((string)$persona["cod_interno"], ENT_QUOTES); ?>"
                        data-thumb="<?= htmlspecialchars($imagen_perfil, ENT_QUOTES); ?>"
                        title="Unir esta persona con otra que sea la misma (fusiona galería, fotos y evidencia)">Unir con otra persona…</button>
            </div>
        </div>

        <div class="rf-persona-hero__metrics">
            <div class="rf-persona-hero__metric"><b><?= $num_presencias; ?></b><span>Presencias</span></div>
            <div class="rf-persona-hero__metric"><b><?= $num_camaras_vistas; ?></b><span>Cámaras</span></div>
            <?php if ($videos_habilitados): ?>
            <div class="rf-persona-hero__metric"><b><?= $num_videos; ?></b><span>Vídeos</span></div>
            <?php endif; ?>
            <div class="rf-persona-hero__metric"><b><?= $num_cruces; ?></b><span>Cruces</span></div>
        </div>
    </div>

    <div class="nav-tabs flex flex-col sm:flex-row justify-center lg:justify-start">
        <a href="?page=accesos&persona_id=<?= $persona_id; ?>" class="py-4 sm:mr-8 flex items-center active">Ver <?= rf_term_html("nav-accesos"); ?></a>
        <a href="?page=rutas&persona_id=<?= $persona_id; ?>" class="py-4 sm:mr-8 flex items-center">Ver <?= rf_term_html("caminos"); ?></a>
        <?php if ($videos_habilitados): ?>
        <a href="#videos" class="py-4 sm:mr-8 flex items-center">Ver Vídeos (<?= count($videos_persona); ?>)</a>
        <?php endif; ?>
        <a href="?page=lineas&persona_id=<?= $persona_id; ?>" class="py-4 sm:mr-8 flex items-center">Ver Cruces (<?= $num_cruces; ?>)</a>
    </div>
</div>

<div class="tab-content mt-5">
    <div class="tab-content__pane active" id="profile">
        <div class="grid grid-cols-12 gap-6">
            <div class="intro-y box col-span-12">
                <div class="flex items-center px-5 py-3 border-b border-gray-200 dark:border-dark-5">
                    <h2 class="font-medium text-base mr-auto">Listado Fotos</h2>
                </div>
                <div class="p-3 sm:p-5">
                    <div class="flex flex-wrap items-center gap-2 mb-3 p-2 rounded bg-gray-100 dark:bg-dark-5">
                        <span class="text-sm font-medium">Mover fotos seleccionadas:</span>
                        <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="RFIMMoverSeleccionadas(<?= $persona_id; ?>)">Elegir destino…</button>
                        <span class="text-xs text-gray-600 dark:text-gray-300" id="rf_sel_count"></span>
                    </div>
                    <?php if (!$galeria): ?>
                    <div class="empty-state">
                        <div class="empty-state__title">Sin fotos todavía</div>
                        <div class="empty-state__hint">Este usuario aún no tiene fotos asociadas a ninguna estancia.</div>
                    </div>
                    <?php endif; ?>
                    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-4">
                    <?php
                    foreach ($galeria as $g) {
                        $foto = $g["foto"];
                        // $fecha es el instante real de captura de ESTA foto
                        $fid = (int)$foto["id"];
                        $fecha = $g["fecha"];
                            $img = foto_url((int)$fid);
                            $original_img = foto_original_url((int)$fid);
                            if ($img === "") { continue; } // fila sin fichero (foto no publicada)
                            $resaltada = ($foto_resaltada > 0 && $foto_resaltada === $fid);
                    ?>
                        <div class="box p-2 rf-photo-card<?= $resaltada ? " rf-photo-card--resaltada" : ""; ?>" id="foto-<?= (int)$fid; ?>">
                            <label class="flex items-center gap-1 text-xs mb-1 cursor-pointer">
                                <input type="checkbox" class="rf-foto-check" data-fid="<?= (int)$fid; ?>" onchange="rfActualizarConteo()"> seleccionar
                            </label>
                             <div class="text-xs text-center text-gray-600 dark:text-gray-300 mb-1">
                                 <span class="truncate block"><?= htmlspecialchars($fecha); ?></span>
                                 <span class="rf-photo-card__cam" title="Cámara de origen">📷 <?= htmlspecialchars($g["camara"]); ?></span>
                             </div>
                             <div class="rf-face-thumb">
                                 <img src="<?= htmlspecialchars($img); ?>" alt="Retrato <?= $fid; ?> de <?= htmlspecialchars($fecha); ?>"
                                      onclick="verFoto('<?= $js_quote($img); ?>','<?= $js_quote($fecha . ' · cara'); ?>')">
                                 <div class="rf-face-actions">
                                     <button type="button" onclick="event.stopPropagation();verFoto('<?= $js_quote($img); ?>','<?= $js_quote($fecha . ' · cara'); ?>')">Cara</button>
                                     <?php if ($original_img !== ""): ?>
                                     <button type="button" onclick="event.stopPropagation();verFoto('<?= $js_quote($original_img); ?>','<?= $js_quote($fecha . ' · foto completa'); ?>')">Foto completa</button>
                                     <?php else: ?>
                                     <span class="rf-face-actions__off" title="El frame completo de esta foto no está disponible">Sin foto completa</span>
                                     <?php endif; ?>
                                 </div>
                             </div>
                             <?php if ($foto["quality_label"] !== null): ?>
                                 <div class="text-xs mt-1 text-gray-600 dark:text-gray-300">
                                     Calidad: <b><?= htmlspecialchars((string)$foto["quality_label"]); ?></b>
                                     · <?= (int)$foto["original_width"] ?>×<?= (int)$foto["original_height"] ?>
                                     <?php if ((int)$foto["display_upscaled"] === 1): ?> · ampliado<?php endif; ?>
                                 </div>
                             <?php endif; ?>
                            <?php if (isset($audit_by_foto[(int)$fid]) || isset($audit_events_by_foto[(int)$fid])): ?>
                                <details class="rf-photo-audit text-xs mt-1 text-gray-600 dark:text-gray-300">
                                    <summary>Auditoría técnica</summary>
                                    <?php foreach (($audit_by_foto[(int)$fid] ?? []) as $audit): ?>
                                        <div>Clasificación <?= $audit["classification_phase"] === "post_move" ? "post-move" : "original"; ?>: <b><?= htmlspecialchars($audit["classification"]); ?></b></div>
                                        <?php $attrs = json_decode((string)$audit["attributes_json"], true); ?>
                                        <?php if (is_array($attrs) && is_array($attrs["attributes"] ?? null)): ?>
                                            <div class="mt-1">Apariencia: <?= htmlspecialchars(json_encode($attrs["attributes"], JSON_UNESCAPED_UNICODE)); ?></div>
                                        <?php endif; ?>
                                    <?php endforeach; ?>
                                    <?php foreach (($audit_events_by_foto[(int)$fid] ?? []) as $event): ?>
                                        <div>Movimiento: <b><?= htmlspecialchars($event["event_type"]); ?></b>
                                            · <?= htmlspecialchars((string)$event["event_at"]); ?>
                                            · <?= htmlspecialchars((string)$event["from_person_code"]); ?> → <?= htmlspecialchars((string)$event["to_person_code"]); ?></div>
                                    <?php endforeach; ?>
                                </details>
                            <?php endif; ?>
                            <details class="rf-photo-move mt-1">
                                <summary class="text-xs text-gray-500 cursor-pointer">Mover imagen</summary>
                                <button type="button" class="button button--sm text-white bg-theme-1 shadow-md w-full mt-1"
                                        onclick="RFIMMoverFoto(<?= (int)$fid; ?>, <?= $persona_id; ?>)">Mover a otra persona…</button>
                            </details>
                        </div>
                    <?php
                    }
                    ?>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Rutas recientes: sesiones de actividad de la persona (rutas_sesiones).
         «Reproducir en 3D» abre el reproductor con deep-link ?page=rutas&ruta_id=<id>. -->
    <div class="grid grid-cols-12 gap-6 mt-5" id="rutas-recientes">
        <div class="intro-y box col-span-12">
            <div class="flex items-center px-5 py-3 border-b border-gray-200 dark:border-dark-5">
                <h2 class="font-medium text-base mr-auto">Rutas recientes (<?= count($rutas_recientes); ?>)</h2>
                <a href="?page=rutas&persona_id=<?= (int)$persona_id; ?>" class="text-theme-1 font-medium text-sm hover:underline">Ver todas</a>
            </div>
            <div class="p-3 sm:p-5">
                <?php if (!$rutas_recientes): ?>
                <div class="empty-state">
                    <div class="empty-state__title">Sin rutas registradas todavía</div>
                    <div class="empty-state__hint">Las rutas de actividad de esta persona aparecerán aquí cuando tenga estancias o cruces identificados.</div>
                </div>
                <?php else: ?>
                <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
                    <?php foreach ($rutas_recientes as $rr): ?>
                        <?php
                        $rr_ini_ts = strtotime((string)$rr["fecha_ini"]);
                        $rr_fin_ts = strtotime((string)$rr["fecha_fin_evidencia"]);
                        $rr_ini = $rr_ini_ts ? date("d/m/Y H:i", $rr_ini_ts) : (string)$rr["fecha_ini"];
                        $rr_fin = ((string)$rr["estado"] === "en_curso")
                            ? "En curso"
                            : ($rr_fin_ts ? date("d/m/Y H:i", $rr_fin_ts) : (string)$rr["fecha_fin_evidencia"]);
                        ?>
                        <div class="box p-3">
                            <div class="text-xs text-gray-600 dark:text-gray-300 mb-2">
                                <div><b><?= htmlspecialchars($rr_ini); ?></b></div>
                                <div>→ <?= htmlspecialchars($rr_fin); ?></div>
                            </div>
                            <div class="flex flex-wrap gap-x-2 gap-y-1 text-xs text-gray-600 dark:text-gray-300 mb-3">
                                <span><?= htmlspecialchars(formato_duracion((int)$rr["duracion_s"])); ?></span>
                                <span>· <?= (int)$rr["num_estancias"]; ?> estancia(s)</span>
                                <span>· <?= (int)$rr["num_cruces"]; ?> cruce(s)</span>
                                <span>· <?= (int)$rr["num_camaras"]; ?> cámara(s)</span>
                            </div>
                            <div class="flex flex-wrap items-center gap-2">
                                <?php if ((string)$rr["estado"] === "en_curso"): ?>
                                    <span class="rf-badge rf-badge--open">En curso</span>
                                <?php endif; ?>
                                <a class="button button--sm text-white bg-theme-1 shadow-md" href="?page=rutas&ruta_id=<?= (int)$rr["id"]; ?>">Reproducir en 3D</a>
                            </div>
                        </div>
                    <?php endforeach; ?>
                </div>
                <?php endif; ?>
            </div>
        </div>
    </div>

    <?php if ($videos_habilitados): ?>
    <div class="grid grid-cols-12 gap-6 mt-5" id="videos">
        <div class="intro-y box col-span-12">
            <div class="flex items-center px-5 py-3 border-b border-gray-200 dark:border-dark-5">
                <h2 class="font-medium text-base mr-auto">Vídeos de movimiento (<?= count($videos_persona); ?>)</h2>
                <a href="?page=accesos&persona_id=<?= $persona_id; ?>" class="text-theme-1 font-medium text-sm hover:underline">Ver en <?= rf_term_html("nav-accesos"); ?></a>
            </div>
            <div class="p-3 sm:p-5">
                <?php if (!$videos_persona): ?>
                <div class="empty-state">
                    <div class="empty-state__title">Sin vídeos vinculados</div>
                    <div class="empty-state__hint">Los vídeos de movimiento de esta persona aparecerán aquí cuando <?= rf_term_html("vinculador"); ?> los enlace (misma cámara y fecha).</div>
                </div>
                <?php else: ?>
                <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-4">
                    <?php foreach ($videos_persona as $v): ?>
                        <?php $ts_v = strtotime($v["fecha_ini"]); ?>
                        <?php $fecha_v = $ts_v ? date("d/m/Y H:i", $ts_v) : $v["fecha_ini"]; ?>
                        <div class="box p-3">
                            <div class="text-xs text-center text-gray-600 dark:text-gray-300 truncate mb-2"><?= htmlspecialchars($fecha_v); ?> · <?= htmlspecialchars(camara_label($v["camara_nombre"] ?? "")); ?></div>
                            <a href="javascript:;" title="Ver el vídeo del movimiento"
                               onclick="rfVideoModal(<?= (int)$v["id"]; ?>,'../video.php?id=<?= (int)$v["id"]; ?>','<?= $js_quote("../video.php?id=" . (int)$v["id"] . "&poster=1"); ?>','<?= $js_quote($nombre_pers . " · " . ($v["camara_nombre"] ?? "")); ?>',<?= $persona_id; ?>,'<?= $js_quote($nombre_pers); ?>')">
                                <img src="<?= htmlspecialchars("../video.php?id=" . (int)$v["id"] . "&poster=1"); ?>"
                                     alt="Vídeo del <?= htmlspecialchars($fecha_v); ?>"
                                     onerror="this.onerror=null;this.outerHTML='<div class=\'w-full flex items-center justify-center h-24 rounded bg-gray-800 dark:bg-gray-900 text-theme-1 font-medium text-xs\'>▶ Ver vídeo</div>';"
                                     class="w-full object-cover rounded cursor-pointer" style="aspect-ratio:16/9">
                            </a>
                        </div>
                    <?php endforeach; ?>
                </div>
                <?php endif; ?>
            </div>
        </div>
    </div>
    <?php endif; ?>

    <div class="grid grid-cols-12 gap-6 mt-5">
        <div class="intro-y box col-span-12">
            <div class="flex items-center px-5 py-3 border-b border-gray-200 dark:border-dark-5">
                <h2 class="font-medium text-base mr-auto">Cruces de línea (<?= $num_cruces; ?>)</h2>
                <a href="?page=lineas&persona_id=<?= $persona_id; ?>" class="text-theme-1 font-medium text-sm hover:underline">Ver en <?= rf_term_html("nav-lineas"); ?></a>
            </div>
            <div class="p-3 sm:p-5">
                <?php if ($num_cruces === 0): ?>
                <div class="empty-state">
                    <div class="empty-state__title">Sin cruces atribuidos</div>
                    <div class="empty-state__hint">Los cruces de línea de esta persona aparecerán aquí cuando conozcan su pista corporal o una coincidencia espacial inequívoca. Si no se puede identificar con certeza, el cruce aparece como «No identificada».</div>
                </div>
                <?php else: ?>
                <p class="text-sm text-gray-600 dark:text-gray-300 mb-2">
                    Esta persona tiene <b><?= $num_cruces; ?></b> cruce(s) de línea atribuido(s).
                    <a class="text-theme-1 font-medium hover:underline" href="?page=lineas&persona_id=<?= $persona_id; ?>">Ver el listado completo</a>.
                </p>
                <ul class="text-xs text-gray-600 dark:text-gray-300 space-y-1">
                    <?php foreach ($cruces_recientes as $cr): ?>
                    <li>
                        <?= htmlspecialchars((string)$cr["fecha"]); ?> ·
                        <?= htmlspecialchars(camara_label((string)($cr["camara"] ?? ""))); ?> ·
                        <b><?= htmlspecialchars((string)($cr["linea_nombre"] ?? "")); ?></b> ·
                        <?= ((int)$cr["direccion"] === 1) ? "← derecha a izquierda" : "→ izquierda a derecha"; ?>
                    </li>
                    <?php endforeach; ?>
                </ul>
                <?php endif; ?>
            </div>
        </div>
    </div>
</div>

<?php if ($foto_resaltada > 0): ?>
<!-- Ancla por foto (#foto-N, desde el panel del reproductor): resalta y hace scroll. -->
<style>
.rf-photo-card--resaltada { outline: 3px solid var(--mordor-oro, #d4a017); outline-offset: 2px; }
</style>
<script>
(function () {
    var el = document.getElementById("foto-<?= (int)$foto_resaltada; ?>");
    if (!el) { return; }
    el.classList.add("rf-photo-card--resaltada");
    if (el.scrollIntoView) { el.scrollIntoView({ behavior: "smooth", block: "center" }); }
})();
</script>
<?php endif; ?>
