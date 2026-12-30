<?php

/* 
 * Listado de visitantes (REFACTOR Fase 4b): PDO (B9), fechas correctas (B13), fix alias c.id (B14).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/face_thumb.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";

$local_id = (int)$_SESSION["local_id"];

// Rango por defecto: el día de hoy completo (00:00 → 23:59). Así el listado arranca
// mostrando solo los visitantes de hoy, incluidos los que ya vinieron otros días.
$ahora = time();
$inicio_hoy = strtotime(date("Y-m-d 00:00:00", $ahora));
$fin_hoy = strtotime(date("Y-m-d 23:59:59", $ahora));
$desde = trim((string)($_GET["desde"] ?? ""));
if ($desde === "") { $desde = date("n/d/Y h:i A", $inicio_hoy); }
$hasta = trim((string)($_GET["hasta"] ?? ""));
if ($hasta === "") { $hasta = date("n/d/Y h:i A", $fin_hoy); }
[$desde_sql, $hasta_sql] = rango_fechas_a_sql(
    trim((string)($_GET["desde"] ?? "")),
    trim((string)($_GET["hasta"] ?? "")),
    date("Y-m-d H:i:s", $inicio_hoy),
    date("Y-m-d H:i:s", $fin_hoy)
);

$camara_filtro = (isset($_GET["camara"]) && $_GET["camara"] !== "" && $_GET["camara"] !== "-") ? (int)$_GET["camara"] : 0;
$trabajador_filtro = (isset($_GET["trabajador"]) && $_GET["trabajador"] == 1);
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

<?php
// P3: caras reales detectadas SIN identificar. Un `sin_rostro` con n_caras>0 es
// una cara que existe pero no se pudo asignar/crear persona.
// Se excluyen las presencias sin cara (`evt:` = solo cuerpo/ROI, n_caras=0) y
// las caras diminutas (< 24 px), que no son algo que se pueda reconocer.
$si_where = ["a.local_id = ?", "a.estado = 'sin_rostro'", "a.ts_ini >= ?",
             "a.ts_ini <= ?", "a.n_caras > 0", "a.clave NOT LIKE '%:evt:%'",
             "a.mejor_lado_px >= ?"];
$si_params = [$local_id, $desde_sql, $hasta_sql, 24];
if ($camara_filtro > 0) {
    $si_where[] = "a.camara_id = ?";
    $si_params[] = (string)$camara_filtro;
}
$si_filtro = " FROM avistamientos a WHERE " . implode(" AND ", $si_where);
$si_total = (int)(DB::selectOne("SELECT COUNT(*) AS n" . $si_filtro, $si_params)["n"] ?? 0);
$si_rows = DB::select(
    "SELECT a.id, a.ts_ini, a.camara_id, a.metodo, ROUND(a.mejor_lado_px) AS lado, "
    . "(SELECT f.id FROM fotos f WHERE f.avistamiento_id = a.id "
    . " ORDER BY f.es_portada DESC, f.id ASC LIMIT 1) AS foto_id"
    . $si_filtro
    . " ORDER BY a.ts_ini DESC LIMIT 60", $si_params);
if ($si_total > 0): ?>
<div class="intro-y box p-5 mt-5">
    <h3 class="text-base font-medium">Caras sin identificar <span class="text-sm text-gray-600">(<?= (int)$si_total ?>)</span></h3>
    <p class="text-xs text-gray-600 dark:text-gray-500 mt-1">
        Caras detectadas de 24 px o más que todavía no tienen persona (aplazadas o descartadas por calidad).
        Las presencias sin cara no salen aquí: usa Presencias › «Solo sin identificar».
        <?php if ($si_total > count($si_rows)): ?>
            Mostrando las <?= count($si_rows) ?> más recientes.
        <?php endif; ?>
    </p>
    <div class="overflow-x-auto mt-3">
    <table class="table table-report">
        <thead><tr>
            <th class="text-center">IMAGEN</th><th>HORA</th><th>CÁMARA</th>
            <th class="text-center">LADO (PX)</th><th>MOTIVO</th>
        </tr></thead>
        <tbody>
        <?php foreach ($si_rows as $si): ?>
            <tr>
                <td class="text-center"><?= $si['foto_id'] ? rf_face_thumb((int)$si['foto_id'], '', 'Cara sin identificar', 'rf-face-thumb--xs') : '<span class="text-xs text-gray-500">—</span>'; ?></td>
                <td><?= htmlspecialchars((string)$si['ts_ini']); ?></td>
                <td><?= htmlspecialchars($camaras_por_id[(int)$si['camara_id']] ?? ('cam ' . (int)$si['camara_id'])); ?></td>
                <td class="text-center"><?= $si['lado'] !== null ? (int)$si['lado'] : '—'; ?></td>
                <td><?= htmlspecialchars((string)($si['metodo'] ?: '—')); ?></td>
            </tr>
        <?php endforeach; ?>
        </tbody>
    </table>
    </div>
</div>
<?php endif; ?>
