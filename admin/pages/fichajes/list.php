<?php

/* 
 * Listado de fichajes (v2): lee la tabla `fichajes` generada por el daemon
 * conciliador.php (rf-conciliador) según el horario del local.
 * Muestra por trabajador y día hasta 2 bloques (jornada partida) con estado
 * provisional (día en curso) o conciliado (día cerrado).
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/fechas.php";
require_once __DIR__ . "/../../../libs/fotos.php";
require_once __DIR__ . "/../../../libs/accesos.php";
require_once __DIR__ . "/../../../libs/face_thumb.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";

$local_id = (int)$_SESSION["local_id"];
$persona_filtro = (isset($_GET["persona_id"]) && $_GET["persona_id"] !== "" && $_GET["persona_id"] !== "-") ? (int)$_GET["persona_id"] : 0;

$desde_sql = rango_a_sql($_GET["desde"] ?? "", date("Y-m-d 00:00:00"));
$hasta_sql = rango_a_sql($_GET["hasta"] ?? "", date("Y-m-d 23:59:59"));
$desde_fecha = substr($desde_sql, 0, 10);
$hasta_fecha = substr($hasta_sql, 0, 10);
$desde = $_GET["desde"] ?? (date("n/d") . " 12:01 AM");
$hasta = $_GET["hasta"] ?? (date("n/d") . " 12:59 PM");

$trabajadores = DB::select(
    "SELECT p.id, p.cod_interno, p.nombre FROM personas p
     WHERE p.trabajador = 1 AND p.local_id = ?
     ORDER BY p.nombre ASC, p.cod_interno ASC",
    [$local_id]
);
?>

<div class="intro-y flex flex-col sm:flex-row items-center mt-8">
    <h2 class="text-lg font-medium mr-auto">Listado Fichajes</h2>
    <div class="filter-bar mt-4 sm:mt-0">
        <div class="filter-item">
            <label for="persona_id">Trabajador</label>
            <select class="input border" id="persona_id" data-advance="1">
                <option value="-" <?php if (!$persona_filtro) { echo "selected='selected'"; } ?>>Todos</option>
                <?php foreach ($trabajadores as $t): ?>
                    <option value="<?= $t["id"]; ?>" <?php if ($persona_filtro === (int)$t["id"]) { echo "selected='selected'"; } ?>><?= htmlspecialchars(persona_label($t["nombre"], $t["cod_interno"])); ?></option>
                <?php endforeach; ?>
            </select>
        </div>
        <div class="filter-item">
            <label for="desde">Desde</label>
            <input data-timepicker="true" class="datepicker input border w-32" id="desde" data-advance="1" value="<?= $desde; ?>">
        </div>
        <div class="filter-item">
            <label for="hasta">Hasta</label>
            <input data-timepicker="true" class="datepicker input border w-32" id="hasta" data-advance="1" value="<?= $hasta; ?>">
        </div>
        <button class="button text-white bg-theme-1 shadow-md" onclick="buscar()">Buscar</button>
    </div>
</div>

<div class="intro-y datatable-wrapper box p-5 mt-5 table-wrap">
    <p class="text-xs text-gray-500 dark:text-gray-500 mb-3">
        Generados automáticamente por <?= rf_term_html("conciliador"); ?> según el horario del local (entrada = primer evento de
        entrada del día; salida = último evento de salida, según las puertas configuradas del local). <strong>Provisional</strong> = día en
        curso (la salida aún puede cambiar); <strong>Conciliado</strong> = día cerrado con salida definitiva.
    </p>
        <table class="table table-report table-report--bordered display datatable w-full" data-datatable-source="fichajes" data-filters="persona_id,desde,hasta">
        <thead>
            <tr>
                <th class="border-b-2 text-center">TRABAJADOR</th>
                <th class="border-b-2 text-center">DÍA</th>
                <th class="border-b-2 text-center">BLOQUE</th>
                <th class="border-b-2 text-center">ENTRADA</th>
                <th class="border-b-2 text-center">CÁMARA</th>
                <th class="border-b-2 text-center">FOTO</th>
                <th class="border-b-2 text-center">SALIDA</th>
                <th class="border-b-2 text-center">CÁMARA</th>
                <th class="border-b-2 text-center">FOTO</th>
                <th class="border-b-2 text-center">DURACIÓN</th>
                <th class="border-b-2 text-center">ESTADO</th>
            </tr>
        </thead>
        <tbody></tbody>
        <?php if (false) {
        $where = ["f.local_id = ?", "f.fecha >= ?", "f.fecha <= ?"];
        $params = [$local_id, $desde_fecha, $hasta_fecha];
        if ($persona_filtro) { $where[] = "f.persona_id = ?"; $params[] = $persona_filtro; }

        $rows = DB::select(
            "SELECT f.id AS fid, f.persona_id, f.fecha, f.bloque, f.estado,
                    f.entrada_hora, f.entrada_camara_id, f.entrada_estancia_id, f.entrada_cruce_id,
                    f.salida_hora, f.salida_camara_id, f.salida_estancia_id, f.salida_cruce_id,
                    p.cod_interno, p.nombre,
                    ce.descripcion AS cam_entrada, cs.descripcion AS cam_salida
             FROM fichajes f
             JOIN personas p ON p.id = f.persona_id
             LEFT JOIN camaras ce ON ce.id = f.entrada_camara_id
             LEFT JOIN camaras cs ON cs.id = f.salida_camara_id
             WHERE " . implode(" AND ", $where) . "
             ORDER BY f.fecha DESC, p.nombre ASC, f.bloque ASC",
            $params
        );

        $js_quote = function ($s) {
            return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], (string)$s), ENT_QUOTES);
        };
        $par = "odd";
        foreach ($rows as $r) {
            $nombre = persona_label($r["nombre"], $r["cod_interno"]);

            $entrada_fmt = $r["entrada_hora"] ? date("d/m/Y H:i", strtotime($r["entrada_hora"])) : "—";
            $salida_fmt  = $r["salida_hora"] ? date("d/m/Y H:i", strtotime($r["salida_hora"])) : "—";

            $duracion = "—";
            if ($r["entrada_hora"] && $r["salida_hora"]) {
                $duracion = formato_duracion(strtotime($r["salida_hora"]) - strtotime($r["entrada_hora"]));
            }

            $estado_html = ($r["estado"] === "conciliado")
                ? '<span class="px-2 py-1 rounded text-xs bg-green-100 text-green-800 dark:bg-green-800 dark:text-green-100">Conciliado</span>'
                : '<span class="px-2 py-1 rounded text-xs bg-amber-100 text-amber-800 dark:bg-amber-800 dark:text-amber-100">Provisional</span>';
        ?>
            <tr class="<?= $par; ?>">
                <td class="text-center border-b"><?= persona_link((int)$r["persona_id"], $nombre); ?></td>
                <td class="text-center border-b"><?= htmlspecialchars(date("d/m/Y", strtotime($r["fecha"]))); ?></td>
                <td class="text-center border-b"><?= (int)$r["bloque"]; ?></td>
                <td class="text-center border-b"><?= htmlspecialchars($entrada_fmt); ?></td>
                <td class="text-center border-b"><?= (int)$r["entrada_camara_id"] > 0 ? camara_link((int)$r["entrada_camara_id"], $r["cam_entrada"] ?? "—") : "—"; ?></td>
                <td class="text-center border-b">
                    <?php $fid_e = $r["entrada_estancia_id"] ? foto_estancia_primera_id((int)$r["entrada_estancia_id"]) : ($r["entrada_cruce_id"] ? accesos_foto_cruce_id((int)$r["entrada_cruce_id"]) : 0); ?>
                    <?php echo $fid_e > 0 ? '<span class="inline-block">' . rf_face_thumb($fid_e, "Entrada", "Foto de entrada de " . $nombre, "rf-face-thumb--xs") . '</span>' : '<span class="text-gray-500 dark:text-gray-500">—</span>'; ?>
                </td>
                <td class="text-center border-b"><?= htmlspecialchars($salida_fmt); ?></td>
                <td class="text-center border-b"><?= (int)$r["salida_camara_id"] > 0 ? camara_link((int)$r["salida_camara_id"], $r["cam_salida"] ?? "—") : "—"; ?></td>
                <td class="text-center border-b">
                    <?php $fid_s = $r["salida_estancia_id"] ? foto_estancia_primera_id((int)$r["salida_estancia_id"], true) : ($r["salida_cruce_id"] ? accesos_foto_cruce_id((int)$r["salida_cruce_id"]) : 0); ?>
                    <?php echo $fid_s > 0 ? '<span class="inline-block">' . rf_face_thumb($fid_s, "Salida", "Foto de salida de " . $nombre, "rf-face-thumb--xs") . '</span>' : '<span class="text-gray-500 dark:text-gray-500">—</span>'; ?>
                </td>
                <td class="text-center border-b"><?= htmlspecialchars($duracion); ?></td>
                <td class="text-center border-b"><?= $estado_html; ?></td>
            </tr>
        <?php
            $par = ($par === "odd") ? "pair" : "odd";
        }
        if (!$rows) {
            echo '<tr class="odd"><td class="text-center border-b py-4 text-gray-500 dark:text-gray-500" colspan="11">Sin fichajes en el rango. ' . rf_term_html("daemon-conciliador") . ' los genera automáticamente (provisionales durante el día).</td></tr>';
        }
        } ?>
    </table>
</div>
