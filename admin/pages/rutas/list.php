<?php
/*
 * Caminos — listado + reproductor de RUTAS (sesiones de actividad).
 * Cada fila es una ruta de una persona en el local (libs/rutas_sesiones.php):
 * empieza en la primera evidencia fiable (estancia o cruce) y se cierra cuando
 * pasan más de N minutos sin evidencias (N por local).
 * La tabla es server-side (admin/datatables.php, table=rutas); aquí solo se
 * pintan los filtros y el modal del reproductor. El JS del reproductor vive en
 * javascript.php y expone abrirRuta(id).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/trayectoria.php";
require_once __DIR__ . "/../../../libs/planos.php";
require_once __DIR__ . "/../../../libs/lineas_plano.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../libs/plano3d.php";

$local_id = (int)($_SESSION["local_id"] ?? 0);

// --- filtros (se conservan en la URL al pulsar Buscar) ---
$persona_sel = trim((string)($_GET["persona_id"] ?? ""));
if ($persona_sel === "-") {
    $persona_sel = "";
}
$camara_sel = trim((string)($_GET["camara_id"] ?? ""));
if ($camara_sel === "-") {
    $camara_sel = "";
}
$estado_sel = trim((string)($_GET["estado"] ?? ""));
if (!in_array($estado_sel, ["en_curso", "cerrada"], true)) {
    $estado_sel = "";
}
$duracion_min = max(0, (int)($_GET["duracion_min"] ?? 0));
$con_cruces = isset($_GET["con_cruces"]) && (string)$_GET["con_cruces"] === "1";

[$rutas_desde_sql, $rutas_hasta_sql] = rango_fechas_a_sql(
    trim((string)($_GET["desde"] ?? "")),
    trim((string)($_GET["hasta"] ?? "")),
    date("Y-m-d 00:00:00"),
    date("Y-m-d 23:59:59")
);
$desde = rango_a_datepicker($rutas_desde_sql);
$hasta = rango_a_datepicker($rutas_hasta_sql);

// --- plano de fondo (para el reproductor 2D) ---
$plano_url = plano_url($local_id);

// --- cámaras para pintar y para el filtro ---
$camaras_data = DB::select("SELECT id, descripcion, x, y FROM camaras WHERE local_id = ? ORDER BY id ASC", [$local_id]);
$camaras_json = json_encode($camaras_data, JSON_UNESCAPED_UNICODE);

// --- líneas del plano (con su línea de cámara vinculada) para el mapa ---
$lineas_plano_json = json_encode(lineas_plano_del_local($local_id), JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);

// --- personas para el filtro ---
$personas_opciones = DB::select(
    "SELECT p.id, p.cod_interno, p.nombre FROM personas p
     WHERE p.id IN (SELECT persona_id FROM estancias WHERE camara_id IN (SELECT id FROM camaras WHERE local_id = ?))
     ORDER BY p.nombre ASC, p.cod_interno ASC",
    [$local_id]
);
// Si la URL trae una persona que no está en la lista (p. ej. desde su ficha),
// se añade igualmente para no perder el filtro al recargar.
if ($persona_sel !== "" && ctype_digit($persona_sel)) {
    $encontrada = false;
    foreach ($personas_opciones as $p) {
        if ((int)$p["id"] === (int)$persona_sel) {
            $encontrada = true;
            break;
        }
    }
    if (!$encontrada) {
        $extra = DB::selectOne("SELECT id, cod_interno, nombre FROM personas WHERE id = ?", [(int)$persona_sel]);
        if ($extra) {
            array_unshift($personas_opciones, $extra);
        }
    }
}

// --- aviso si el local no tiene maqueta 3D (el reproductor cae a 2D) ---
$sin_maqueta = !plano3d_existe($local_id);
?>

<style>
/* El reproductor tiene visor + panel lateral de cronología: sin límite de
   ancho de modal (app.css limita .modal__content--xl a 900px). */
#basic-modal-preview .modal__content { width: min(1500px, 96vw); max-width: 96vw; }
</style>

<div class="intro-y flex flex-col sm:flex-row items-center mt-8">
    <h2 class="text-lg font-medium mr-auto"><?= rf_term_html("caminos"); ?></h2>
    <div class="filter-bar mt-4 sm:mt-0">
        <div class="filter-item">
            <label for="persona_id">Persona</label>
            <select class="input border" id="persona_id">
                <option value="" <?php if ($persona_sel === "") { echo "selected='selected'"; } ?>>Todos</option>
                <?php foreach ($personas_opciones as $p): ?>
                    <option value="<?= (int)$p["id"]; ?>" <?php if ($persona_sel !== "" && (int)$persona_sel === (int)$p["id"]) { echo "selected='selected'"; } ?>>
                        <?= htmlspecialchars(persona_label($p["nombre"], $p["cod_interno"])); ?>
                    </option>
                <?php endforeach; ?>
            </select>
        </div>
        <div class="filter-item">
            <label for="camara_id">Cámara</label>
            <select class="input border" id="camara_id" data-advance="1">
                <option value="" <?php if ($camara_sel === "") { echo "selected='selected'"; } ?>>Todas</option>
                <?php foreach ($camaras_data as $c): ?>
                    <option value="<?= (int)$c["id"]; ?>" <?php if ($camara_sel !== "" && (int)$camara_sel === (int)$c["id"]) { echo "selected='selected'"; } ?>>
                        <?= htmlspecialchars(camara_label((string)$c["descripcion"], (int)$c["id"])); ?>
                    </option>
                <?php endforeach; ?>
            </select>
        </div>
        <div class="filter-item">
            <label for="estado">Estado</label>
            <select class="input border" id="estado" data-advance="1">
                <option value="" <?php if ($estado_sel === "") { echo "selected='selected'"; } ?>>Todas</option>
                <option value="en_curso" <?php if ($estado_sel === "en_curso") { echo "selected='selected'"; } ?>>En curso</option>
                <option value="cerrada" <?php if ($estado_sel === "cerrada") { echo "selected='selected'"; } ?>>Cerrada</option>
            </select>
        </div>
        <div class="filter-item">
            <label for="duracion_min">Duración mín. (min)</label>
            <input type="number" class="input border w-24" id="duracion_min" min="0" step="1" data-advance="1" value="<?= $duracion_min > 0 ? (int)$duracion_min : ""; ?>">
        </div>
        <div class="filter-item">
            <label for="con_cruces">Cruces</label>
            <label class="flex items-center gap-2 text-xs text-gray-600 dark:text-gray-300 cursor-pointer">
                <input type="checkbox" id="con_cruces" data-advance="1"
                       value="<?= $con_cruces ? "1" : ""; ?>"
                       <?php if ($con_cruces) { echo "checked='checked'"; } ?>
                       onchange="this.value=this.checked?'1':''"> Solo con cruces
            </label>
        </div>
        <div class="filter-item">
            <label for="desde">Desde</label>
            <input data-timepicker="true" class="datepicker input border w-48" id="desde" value="<?= htmlspecialchars($desde, ENT_QUOTES); ?>">
        </div>
        <div class="filter-item">
            <label for="hasta">Hasta</label>
            <input data-timepicker="true" class="datepicker input border w-48" id="hasta" value="<?= htmlspecialchars($hasta, ENT_QUOTES); ?>">
        </div>
        <button class="button text-white bg-theme-1 shadow-md" onclick="buscar()">Buscar</button>
    </div>
</div>

<?php if ($sin_maqueta): ?>
<div class="intro-y box p-3 mt-5 text-sm text-gray-600 dark:text-gray-300">
    Este local no tiene maqueta 3D: el reproductor de rutas usará el plano 2D.
</div>
<?php endif; ?>

<div class="intro-y datatable-wrapper box p-5 mt-5 table-wrap">
    <table class="table table-report table-report--bordered display datatable w-full" data-datatable-source="rutas" data-filters="persona_id,camara_id,estado,duracion_min,con_cruces,desde,hasta">
        <thead>
            <tr>
                <th class="border-b-2 text-center">PRIMER PASE</th>
                <th class="border-b-2 text-center">ÚLTIMO PASE</th>
                <th class="border-b-2 text-center">PERSONA</th>
                <th class="border-b-2 text-center">ESTADO</th>
                <th class="border-b-2 text-center">ESTANCIAS</th>
                <th class="border-b-2 text-center">CRUCES</th>
                <th class="border-b-2 text-center">CÁMARAS</th>
                <th class="border-b-2 text-center">DURACIÓN</th>
                <th class="border-b-2 text-center rf-col-acciones">ACCIONES</th>
            </tr>
        </thead>
        <tbody></tbody>
    </table>
</div>

<div class="modal" id="basic-modal-preview">
    <div class="modal__content box p-5">
        <div class="flex items-center mb-2">
            <h3 id="caminoTitulo" class="media-modal__title mr-auto truncate"><?= rf_term_html("camino-persona"); ?></h3>
            <a href="javascript:;" data-dismiss="modal" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>
        </div>
        <!-- Cabecera de la ruta: estado, inicio–fin, duración, estancias, cruces y cámaras -->
        <div id="caminoMeta" class="camino-meta mb-4"></div>

        <div class="grid grid-cols-12 gap-4">
            <!-- Visor (2D/3D) y barra temporal -->
            <div class="col-span-12 lg:col-span-8">
                <div class="flex flex-wrap items-center gap-2 mb-2">
                    <button type="button" id="caminoVista2d" class="button button--sm text-white bg-theme-1" onclick="PlayerVista('2d')">🗺️ 2D</button>
                    <button type="button" id="caminoVista3d" class="button button--sm text-white bg-theme-2" onclick="PlayerVista('3d')">🧊 3D</button>
                    <span id="camino3dMsg" class="text-xs text-gray-500 dark:text-gray-600 ml-2"></span>
                </div>

                <div class="plan-wrap" id="camino2dWrap">
                    <canvas id="canvasID" width="<?= CANVAS_WIDTH; ?>" height="<?= CANVAS_HEIGHT; ?>" style="border-style:solid;border-width:1px;border-color:var(--mordor-humo);"></canvas>
                </div>
                <div id="camino3dWrap" class="hidden" aria-label="Maqueta 3D de la ruta"></div>

                <div class="mt-3 flex items-center gap-3">
                    <span id="caminoHora" class="text-xs text-gray-500 dark:text-gray-600 whitespace-nowrap">—</span>
                    <div id="caminoTimeline" class="camino-timeline">
                        <div id="caminoTicks" class="camino-ticks" aria-hidden="true"></div>
                        <input type="range" id="caminoScrub" class="w-full" min="0" max="1000" value="0" oninput="PlayerScrub(this.value)">
                    </div>
                </div>

                <div id="caminoPasos" class="mt-3 flex flex-wrap gap-2"></div>
            </div>

            <!-- Panel lateral de cronología/evidencias de la ruta -->
            <aside id="caminoPanel" class="col-span-12 lg:col-span-4" style="max-height:70vh;overflow:auto;">
                <!-- Lo rellena el reproductor con la cronología de estancias y cruces. -->
            </aside>
        </div>

        <!-- ============ Controles del player ============ -->
        <div class="mt-4 flex flex-wrap items-center gap-3">
            <button type="button" id="caminoPlay" class="button text-white bg-theme-1 shadow-md" onclick="PlayerToggle()" aria-pressed="false">▶ Play</button>
            <button type="button" id="caminoReiniciar" class="button button--sm text-white bg-theme-2 shadow-md camino-btn" onclick="PlayerReiniciar()">Reiniciar</button>
            <button type="button" id="caminoPrev" class="button button--sm text-white bg-theme-2 shadow-md camino-btn" onclick="PlayerEventoAnterior()" title="Evento anterior" aria-label="Evento anterior">‹ Anterior</button>
            <button type="button" id="caminoNext" class="button button--sm text-white bg-theme-2 shadow-md camino-btn" onclick="PlayerEventoSiguiente()" title="Siguiente evento" aria-label="Siguiente evento">Siguiente ›</button>

            <div class="filter-item">
                <label for="caminoVelocidad">Velocidad</label>
                <select class="input border" id="caminoVelocidad" onchange="PlayerVelocidad(this.value)">
                    <?php foreach (trayectoria_velocidades() as $v): ?>
                        <option value="<?= $v; ?>" <?= $v === 10 ? "selected" : ""; ?>>×<?= $v; ?></option>
                    <?php endforeach; ?>
                </select>
            </div>

            <div class="filter-item">
                <label for="caminoObjetivo">Ver jornada en</label>
                <select class="input border" id="caminoObjetivo" onchange="PlayerObjetivo(this.value)">
                    <option value="60">1 minuto</option>
                    <option value="120" selected>2 minutos</option>
                    <option value="300">5 minutos</option>
                    <option value="0">Velocidad manual</option>
                </select>
            </div>

            <button type="button" id="caminoAvatar" class="button text-white bg-theme-2 shadow-md" onclick="PlayerRegenerarAvatar()" style="display:none">↻ Avatar</button>
        </div>
    </div>
</div>
