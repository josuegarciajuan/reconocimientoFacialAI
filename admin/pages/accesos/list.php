<?php

/* 
 * Listado de movimientos/accesos (REFACTOR Fase 4b): PDO (B9) + fechas correctas (B13).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";

$videos_habilitados = function_exists("videos_habilitados") && videos_habilitados();
$local_id = (int)$_SESSION["local_id"];
$camara_filtro = (isset($_GET["camara"]) && $_GET["camara"] !== "" && $_GET["camara"] !== "-") ? (int)$_GET["camara"] : 0;
$persona_filtro = (isset($_GET["persona_id"]) && $_GET["persona_id"] !== "" && $_GET["persona_id"] !== "-") ? (int)$_GET["persona_id"] : 0;
// Filtro de presencias: "" = solo identificadas (defecto), "todos", "1" = solo sin identificar.
$sin_rostro_filtro = (string)($_GET["sin_rostro"] ?? "");
if (!in_array($sin_rostro_filtro, ["1", "todos"], true)) { $sin_rostro_filtro = ""; }

// Rango por defecto: últimas 24h (desde hace 24h hasta ahora) para que el listado nunca arranque vacío.
$ahora = time();
[$desde_sql, $hasta_sql] = rango_fechas_a_sql(
    $_GET["desde"] ?? "",
    $_GET["hasta"] ?? "",
    date("Y-m-d H:i:s", $ahora - 86400),
    date("Y-m-d H:i:s", $ahora)
);
// Campos = fecha ya resuelta y CON año (el datepicker la reescribe al iniciarse).
$desde = rango_a_datepicker($desde_sql);
$hasta = rango_a_datepicker($hasta_sql);

$camaras = DB::select("SELECT id, descripcion FROM camaras WHERE local_id = ?", [$local_id]);
$personas = DB::select(
    "SELECT p.id, p.cod_interno, p.nombre FROM personas p
     WHERE p.id IN (SELECT persona_id FROM estancias WHERE camara_id IN (SELECT id FROM camaras WHERE local_id = ?))
     ORDER BY p.nombre ASC, p.cod_interno ASC",
    [$local_id]
);

// Los vídeos se resolverán únicamente para la página solicitada por el endpoint AJAX.
$videos_por_cam = [];

// Spec 50: resumen de calidad de captura del motor para este local (contadores
// de las fases: HQ, prefiltro/redetección, p_fiable, rescate y apariencia).
$rf_calidad = null;
try {
    $rf_status_file = ((int)$local_id === 3)
        ? RUTA_PROYECTO . "/motor/logs/stream_status_viavalentia.json"
        : RUTA_PROYECTO . "/motor/logs/stream_status.json";
    if (is_file($rf_status_file)) {
        $rf_raw = @file_get_contents($rf_status_file);
        $rf_st = is_string($rf_raw) ? json_decode($rf_raw, true) : null;
        if (is_array($rf_st)) {
            $rf_inf = is_array($rf_st["inference"] ?? null) ? $rf_st["inference"] : [];
            $rf_hq = is_array($rf_st["hq"] ?? null) ? $rf_st["hq"] : [];
            $rf_calidad = [
                "hq_ok" => (int)($rf_hq["candidates"]["accepted"] ?? 0),
                "hq_started" => (int)($rf_hq["manager"]["stats"]["started"] ?? 0),
                "hq_faces" => (int)($rf_inf["hq_faces"] ?? 0),
                "body_redet" => (int)($rf_inf["body_redetected"] ?? 0),
                "p_fiable" => (int)($rf_inf["calidad_fiable_accepts"] ?? 0),
                "rescue_queued" => (int)($rf_inf["rescue"]["queued"] ?? 0),
                "rescue_matched" => (int)($rf_inf["rescue"]["matched"] ?? 0),
                "apariencia" => (int)($rf_inf["apariencia_hits"] ?? 0),
            ];
        }
    }
} catch (Throwable $e) {
    $rf_calidad = null;
}
?>

<div class="intro-y flex flex-col sm:flex-row items-center mt-8">
    <h2 class="text-lg font-medium mr-auto"><?= rf_term_html("movimientos"); ?></h2>
    <div class="filter-bar mt-4 sm:mt-0">
        <div class="filter-item rf-sin-rostro-filter" title="Elige si el listado muestra solo presencias identificadas, todas o solo las que no se pudieron identificar">
            <label for="sin_rostro" class="font-semibold">Presencias</label>
            <select class="input border" id="sin_rostro" data-advance="1">
                <option value="" <?php if ($sin_rostro_filtro === "") { echo "selected='selected'"; } ?>>Identificadas</option>
                <option value="todos" <?php if ($sin_rostro_filtro === "todos") { echo "selected='selected'"; } ?>>Todas</option>
                <option value="1" <?php if ($sin_rostro_filtro === "1") { echo "selected='selected'"; } ?>>Solo sin identificar</option>
            </select>
        </div>
        <div class="filter-item">
            <label for="camara">Cámara</label>
            <select class="input border" id="camara">
                <option value="-" <?php if (!$camara_filtro) { echo "selected='selected'"; } ?>>Todas</option>
                <?php foreach ($camaras as $c): ?>
                    <option value="<?= $c["id"]; ?>" <?php if ($camara_filtro === (int)$c["id"]) { echo "selected='selected'"; } ?>><?= htmlspecialchars(camara_label($c["descripcion"])); ?></option>
                <?php endforeach; ?>
            </select>
        </div>
        <div class="filter-item">
            <label for="persona_id">Persona</label>
            <select class="input border" id="persona_id" data-advance="1">
                <option value="-" <?php if (!$persona_filtro) { echo "selected='selected'"; } ?>>Todos</option>
                <?php foreach ($personas as $p): ?>
                    <option value="<?= $p["id"]; ?>" <?php if ($persona_filtro === (int)$p["id"]) { echo "selected='selected'"; } ?>><?= htmlspecialchars(persona_label($p["nombre"], $p["cod_interno"])); ?></option>
                <?php endforeach; ?>
            </select>
        </div>
        <div class="filter-item">
            <label for="desde">Desde</label>
            <input data-timepicker="true" class="datepicker input border w-48" id="desde" data-advance="1" value="<?= $desde; ?>">
        </div>
        <div class="filter-item">
            <label for="hasta">Hasta</label>
            <input data-timepicker="true" class="datepicker input border w-48" id="hasta" data-advance="1" value="<?= $hasta; ?>">
        </div>
        <button class="button text-white bg-theme-1 shadow-md" onclick="buscar()">Buscar</button>
        <button class="button text-white bg-theme-1 shadow-md" onclick="buscarHoy()">Hoy</button>
    </div>
</div>

<?php if ($rf_calidad !== null): ?>
<div class="intro-y box p-3 mt-3 text-xs text-gray-600 dark:text-gray-500" title="Contadores del motor desde el ultimo reinicio (spec 50)">
    <b>Calidad de captura:</b>
    HQ <?= (int)$rf_calidad["hq_started"] ?> sesiones / <?= (int)$rf_calidad["hq_ok"] ?> fotos / <?= (int)$rf_calidad["hq_faces"] ?> caras ·
    redetec. cuerpo <?= (int)$rf_calidad["body_redet"] ?> ·
    p_fiable <?= (int)$rf_calidad["p_fiable"] ?> ·
    rescate <?= (int)$rf_calidad["rescue_matched"] ?>/<?= (int)$rf_calidad["rescue_queued"] ?> ·
    apariencia <?= (int)$rf_calidad["apariencia"] ?>
</div>
<?php endif; ?>

<div class="intro-y datatable-wrapper box p-5 mt-5 table-wrap">
        <table class="table table-report table-report--bordered display datatable w-full rf-cards-mobile" data-datatable-source="accesos" data-filters="camara,persona_id,desde,hasta,sin_rostro">
        <thead>
            <tr>
                <th class="border-b-2 text-center">HORA</th>
                <th class="border-b-2 text-center">ÚLTIMA</th>
                <th class="border-b-2 text-center">PERSONA</th>
                <th class="border-b-2 text-center">CÁMARA</th>
                <th class="border-b-2 text-center">FOTOS</th>
                <?php if ($videos_habilitados): ?>
                <th class="border-b-2 text-center">VÍDEO</th>
                <?php endif; ?>
                <th class="border-b-2 text-center">TIEMPO</th>
                <th class="border-b-2 text-center rf-col-acciones">ACCIONES</th>
            </tr>
        </thead>
         <tbody></tbody>
         <?php if (false) {
        $where = ["e.fecha_ini >= ?", "e.fecha_ini <= ?"];
        $params = [$desde_sql, $hasta_sql];
        if ($camara_filtro) { $where[] = "e.camara_id = ?"; $params[] = $camara_filtro; }
        else { $where[] = "e.camara_id IN (SELECT id FROM camaras WHERE local_id = ?)"; $params[] = $local_id; }
        if ($persona_filtro) { $where[] = "e.persona_id = ?"; $params[] = $persona_filtro; }

        $rows = DB::select(
            "SELECT e.id, e.fecha_ini, e.fecha_fin, e.persona_id, e.camara_id, p.cod_interno, p.nombre, c.descripcion AS camara_nombre
             FROM estancias e
             JOIN personas p ON p.id = e.persona_id
             JOIN camaras c ON c.id = e.camara_id
             WHERE " . implode(" AND ", $where) . " ORDER BY e.fecha_ini DESC",
            $params
        );

        $js_quote = function ($s) {
            return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
        };
        $par = "odd";
        foreach ($rows as $r) {
            $nombre = ($r["nombre"] !== "") ? $r["nombre"] : $r["cod_interno"];
            $tiempo = max(1, strtotime($r["fecha_fin"]) - strtotime($r["fecha_ini"]));
            $fotos = DB::select("SELECT id FROM fotos WHERE estancia_id = ? ORDER BY id ASC", [(int)$r["id"]]);
            $imagen1 = isset($fotos[0]) ? "./caras_procesadas/" . $fotos[0]["id"] . ".jpg" : "";
            $imagen2 = isset($fotos[1]) ? "./caras_procesadas/" . $fotos[1]["id"] . ".jpg" : "";
            // vídeo de movimiento más cercano en el tiempo (misma cámara, margen configurable).
            // Distancia entre intervalos [fecha_ini,fecha_fin]: 0 si solapan (lo normal,
            // el vídeo cubre el movimiento), si no la separación entre intervalos.
            $video_id = 0;
            $ts_ini = strtotime($r["fecha_ini"]);
            $ts_fin = strtotime($r["fecha_fin"]) ?: $ts_ini;
            if ($ts_ini && isset($videos_por_cam[(int)$r["camara_id"]])) {
                $mejor = null;
                $mejor_d = PHP_INT_MAX;
                foreach ($videos_por_cam[(int)$r["camara_id"]] as $v) {
                    $v_ini = strtotime($v["fecha_ini"]);
                    $v_fin = strtotime((string)($v["fecha_fin"] ?? "")) ?: $v_ini;
                    if ($v_ini === false) { continue; }
                    if ($ts_fin < $v_ini) { $d = $v_ini - $ts_fin; }
                    elseif ($v_fin < $ts_ini) { $d = $ts_ini - $v_fin; }
                    else { $d = 0; }
                    if ($d < $mejor_d) { $mejor_d = $d; $mejor = $v; }
                }
                if ($mejor !== null && $mejor_d <= (int)CONFIG_VIDEO_MARGEN_ESTANCIA) {
                    $video_id = (int)$mejor["id"];
                }
            }
            $ts = strtotime($r["fecha_ini"]);
            $fecha_fmt = $ts ? date("d/m/Y H:i:s", $ts) : $r["fecha_ini"];
        ?>
            <tr class="<?= $par; ?>">
                <td class="text-center border-b"><?= htmlspecialchars($fecha_fmt); ?></td>
                <td class="text-center border-b">
                    <a class="text-theme-1 font-medium hover:underline" href="?page=visitantes&mode=editar&id=<?= (int)$r["persona_id"]; ?>" title="Ver la ficha de la persona"><?= htmlspecialchars($nombre); ?></a>
                </td>
                <td class="text-center border-b"><?= camara_link((int)$r["camara_id"], $r["camara_nombre"]); ?></td>
                <td class="text-center border-b">
                    <div class="flex sm:justify-center">
                        <?php if ($imagen1 !== ""): ?>
                        <img alt="Foto 1 de <?= htmlspecialchars($nombre); ?>" onclick="verFoto('<?= $js_quote($imagen1); ?>','<?= $js_quote($nombre); ?>')" onerror="this.style.display='none'" class="img-thumb cursor-pointer -mr-2" src="<?= htmlspecialchars($imagen1); ?>">
                        <?php endif; ?>
                        <?php if ($imagen2 !== ""): ?>
                        <img alt="Foto 2 de <?= htmlspecialchars($nombre); ?>" onclick="verFoto('<?= $js_quote($imagen2); ?>','<?= $js_quote($nombre); ?>')" onerror="this.style.display='none'" class="img-thumb cursor-pointer border border-gray-700 dark:border-gray-700" src="<?= htmlspecialchars($imagen2); ?>">
                        <?php endif; ?>
                    </div>
                </td>
                <?php if ($videos_habilitados): ?>
                <td class="text-center border-b">
                    <?php if ($video_id > 0): ?>
                    <a href="javascript:;" title="Ver el vídeo del movimiento"
                       onclick="rfVideoModal(<?= $video_id; ?>,'../video.php?id=<?= $video_id; ?>','<?= $js_quote("../video.php?id=" . $video_id . "&poster=1"); ?>','<?= $js_quote($nombre); ?> · <?= $js_quote(camara_label($r["camara_nombre"])); ?>',<?= (int)$r["persona_id"]; ?>,'<?= $js_quote($nombre); ?>')">
                        <img alt="Miniatura del vídeo de <?= htmlspecialchars($nombre); ?>"
                             src="../video.php?id=<?= $video_id; ?>&poster=1"
                             onerror="this.onerror=null;this.outerHTML='<span class=\'text-theme-1 font-medium text-xs underline cursor-pointer\'>▶ Ver</span>';"
                             class="video-thumb cursor-pointer">
                    </a>
                    <?php else: ?>
                    <span class="text-xs text-gray-500 dark:text-gray-600">—</span>
                    <?php endif; ?>
                </td>
                <?php endif; ?>
                <td class="text-center border-b"><?= formato_duracion($tiempo); ?></td>
            </tr>
        <?php
            $par = ($par === "odd") ? "pair" : "odd";
        }
         } ?>
    </table>
</div>
