<?php

/* 
 * Listado de visitantes (REFACTOR Fase 4b): PDO (B9), fechas correctas (B13), fix alias c.id (B14).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";

$local_id = (int)$_SESSION["local_id"];

// Rango por defecto: el día de hoy completo (00:00 → 23:59). Así el listado arranca
// mostrando solo los visitantes de hoy, incluidos los que ya vinieron otros días.
$ahora = time();
$inicio_hoy = strtotime(date("Y-m-d 00:00:00", $ahora));
$fin_hoy = strtotime(date("Y-m-d 23:59:59", $ahora));
$desde = trim((string)($_GET["desde"] ?? ""));
if ($desde === "") { $desde = date("n/d h:i A", $inicio_hoy); }
$hasta = trim((string)($_GET["hasta"] ?? ""));
if ($hasta === "") { $hasta = date("n/d h:i A", $fin_hoy); }
$desde_sql = rango_a_sql($desde, date("Y-m-d H:i:s", $inicio_hoy));
$hasta_sql = rango_a_sql($hasta, date("Y-m-d H:i:s", $fin_hoy));

$camara_filtro = (isset($_GET["camara"]) && $_GET["camara"] !== "" && $_GET["camara"] !== "-") ? (int)$_GET["camara"] : 0;
$trabajador_filtro = (isset($_GET["trabajador"]) && $_GET["trabajador"] == 1);
$sin_rostro_filtro = (isset($_GET["sin_rostro"]) && (string)$_GET["sin_rostro"] === "1");
$buscador = trim($_GET["buscador"] ?? "");

// cámaras del local (para el select y para el contador "todas")
$camaras = DB::select("SELECT id, descripcion FROM camaras WHERE local_id = ?", [$local_id]);
$camaras_ids = array_column($camaras, "id");
$camaras_por_id = [];
foreach ($camaras as $camara) {
    $camaras_por_id[(int)$camara["id"]] = (string)$camara["descripcion"];
}

// escapado para atributos onclick (patrón ui-common: verFoto('url','titulo'))
$js_quote = function ($s) {
    return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
};
?>

<div class="intro-y flex flex-col sm:flex-row items-center mt-8">
    <h2 class="text-lg font-medium mr-auto"><?= rf_term_html("nav-visitantes"); ?></h2>
    <div class="filter-bar mt-4 sm:mt-0">

        <span class="filter-item rf-sin-rostro-filter" title="Muestra las presencias captadas sin rostro identificable (evidencia para revisión/reproceso)">
            <label for="sin_rostro" class="font-semibold">Incluir presencias sin rostro</label>
            <input type="checkbox" name="sin_rostro" id="sin_rostro" value="1" <?php if ($sin_rostro_filtro) { echo "checked='checked'"; } ?>>
        </span>

        <span class="filter-item">
            <label for="trabajador">Trabajadores</label>
            <input type="checkbox" name="trabajador" id="trabajador" value="1" <?php if ($trabajador_filtro) { echo "checked='checked'"; } ?>>
        </span>

        <span class="filter-item">
            <label for="camara">Cámara</label>
            <select class="input border" id="camara">
                <option value="-" <?php if (!$camara_filtro) { echo "selected='selected'"; } ?>>Todas</option>
                <?php foreach ($camaras as $c): ?>
                    <option value="<?= $c["id"]; ?>" <?php if ($camara_filtro === (int)$c["id"]) { echo "selected='selected'"; } ?>><?= htmlspecialchars(camara_label($c["descripcion"])); ?></option>
                <?php endforeach; ?>
            </select>
        </span>

        <span class="filter-item">
            <label for="desde">Desde</label>
            <input data-timepicker="true" class="datepicker input w-56 border" id="desde" data-advance="1" value="<?= $desde; ?>">
        </span>

        <span class="filter-item">
            <label for="hasta">Hasta</label>
            <input data-timepicker="true" class="datepicker input w-56 border" id="hasta" data-advance="1" value="<?= $hasta; ?>">
        </span>

        <span class="filter-item">
            <button class="button text-white bg-theme-1 shadow-md" onclick="buscar1()">Buscar</button>
            <button class="button text-white bg-theme-1 shadow-md" onclick="location.href='?page=visitantes&mode=registrar'">Registrar</button>
        </span>

    </div>
</div>

<div class="intro-y datatable-wrapper box p-5 mt-5">
    <div id="rf-im-barra" class="rf-im-barra mb-4" hidden>
        <span class="rf-im-barra__txt" id="rf-im-barra-txt">Marca exactamente 2 personas para unirlas.</span>
        <button type="button" class="button text-white bg-theme-1 shadow-md" id="rf-im-barra-btn" onclick="RFIMUnirSeleccionadas()" disabled>Unir seleccionadas</button>
    </div>
    <div class="table-wrap">
    <table class="table table-report table-report--bordered display datatable w-full" data-datatable-source="visitantes" data-empty-filters="desde,hasta" data-filters="camara,desde,hasta,buscador">
        <thead>
            <tr>
                <th class="border-b-2 text-center">IMAGEN</th>
                <th class="border-b-2 text-center">PERSONA</th>
                <th class="border-b-2 text-center">ÚLTIMA VISTA</th>
                <th class="border-b-2 text-center">ESTANCIAS</th>
                <th class="border-b-2 text-center rf-col-acciones">ACCIONES</th>
            </tr>
        </thead>
        <tbody></tbody>
        <?php /* Las filas se sirven por AJAX (admin/datatables.php); no se precargan registros. */ ?>
    </table>
    </div>
</div>
