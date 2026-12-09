<?php
/* La Forja · Tab Líneas (sabor: Trazos): gestión directa de las líneas de vigilancia.
 *
 * 2026-12-09 (rediseño de gestión):
 *  - Se elimina el submenú Trazar/Corregir y la rejilla de miniaturas.
 *  - Se muestra un listado vertical de TODAS las cámaras del local. Cada tarjeta
 *    enseña su snapshot (capturado al cargar la página) con las líneas ya pintadas
 *    encima mediante un <svg> superpuesto.
 *  - Al clicar la imagen se abre el editor modal unificado: dibujar líneas nuevas,
 *    arrastrar extremos o la línea completa, renombrar, eliminar y guardar.
 *
 * Variables disponibles: $camaras, $lineas_edit.
 */
require_once __DIR__ . "/../../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../../libs/snapshots.php";

$rx_ph = "data:image/svg+xml;base64," . base64_encode(
    "<svg xmlns='http://www.w3.org/2000/svg' width='750' height='562'><rect width='750' height='562' fill='#161219'/><text x='375' y='290' fill='#6b6470' font-family='sans-serif' font-size='22' text-anchor='middle'>Sin imagen</text></svg>"
);

/* Líneas agrupadas por cámara para pintar el overlay y contar. */
$lineas_por_cam = [];
foreach (($lineas_edit ?? []) as $l) {
    $lineas_por_cam[(int)$l["camara_id"]][] = $l;
}

$canvas_w = (int)CANVAS_WIDTH;
$canvas_h = (int)CANVAS_HEIGHT;
?>

<!-- ---------- Listado vertical de cámaras con sus líneas ---------- -->
<div class="form-section" data-panel-forge="lineas">
    <div class="form-section__title">
        <span class="form-section__emoji" aria-hidden="true">📏</span>
        Líneas de vigilancia
    </div>

    <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">
        Cada cámara muestra su imagen al abrir esta página. Pulsa sobre la imagen para dibujar líneas nuevas,
        arrastrar sus extremos (o la línea completa), renombrarlas o eliminarlas.
    </p>

    <div class="lineas-cam-list" id="lineasCamList">
        <?php foreach ($camaras as $c): ?>
            <?php
                $cid = (int)$c["id"];
                $snap = snapshot_info($cid);
                $mis_lineas = $lineas_por_cam[$cid] ?? [];
                $num_lineas = count($mis_lineas);
                $desc_raw = (string)$c["descripcion"];
                if ($desc_raw !== "" && function_exists("mb_check_encoding") && !mb_check_encoding($desc_raw, "UTF-8")) {
                    $desc_raw = mb_convert_encoding($desc_raw, "UTF-8", "latin1");
                }
                $nombre_cam = camara_label($desc_raw);
                if ($nombre_cam === "") { $nombre_cam = "Cámara " . $cid; }
                $snapshot_uri = $snap["existe"]
                    ? "fotos_camara/" . $cid . ".jpg?v=" . (int)$snap["mtime"]
                    : $rx_ph;
            ?>
            <article class="lineas-cam" data-cam-id="<?= $cid; ?>"
                     data-canvas-w="<?= $canvas_w; ?>" data-canvas-h="<?= $canvas_h; ?>">
                <header class="lineas-cam__head">
                    <span class="lineas-cam__name"><?= htmlspecialchars($nombre_cam, ENT_QUOTES); ?></span>
                    <span class="lineas-cam__meta">
                        <span class="lineas-cam__count" data-lineas-count><?= $num_lineas; ?></span>
                        <span data-lineas-count-label><?= $num_lineas === 1 ? "línea" : "líneas"; ?></span>
                        <span class="lineas-cam__status" data-lineas-status
                              data-has-snap="<?= $snap["existe"] ? "1" : "0"; ?>">
                            <?= $snap["existe"] ? "imagen al cargar" : "sin imagen"; ?>
                        </span>
                    </span>
                </header>

                <button type="button" class="lineas-cam__media"
                        aria-label="Editar las líneas de <?= htmlspecialchars($nombre_cam, ENT_QUOTES); ?>"
                        onclick="TrazadorAbrir(<?= $cid; ?>)">
                    <img class="lineas-cam__img"
                         data-snap="fotos_camara/<?= $cid; ?>.jpg"
                         data-mtime="<?= (int)$snap["mtime"]; ?>"
                         data-ph-uri="<?= $rx_ph; ?>"
                         src="<?= $snapshot_uri; ?>"
                         onerror="rfForgeThumbRetry(this)"
                         alt="Imagen de <?= htmlspecialchars($nombre_cam, ENT_QUOTES); ?>"
                         loading="lazy" decoding="async">
                    <svg class="lineas-cam__overlay" data-lineas-overlay="<?= $cid; ?>"
                         viewBox="0 0 <?= $canvas_w; ?> <?= $canvas_h; ?>"
                         preserveAspectRatio="none" aria-hidden="true"></svg>
                    <span class="lineas-cam__empty" data-lineas-empty<?= $num_lineas > 0 ? " hidden" : ""; ?>>
                        Sin líneas · clic para dibujar
                    </span>
                </button>
            </article>
        <?php endforeach; ?>

        <?php if (!$camaras): ?>
            <p class="text-xs text-gray-500 dark:text-gray-600">No hay cámaras dadas de alta todavía.</p>
        <?php endif; ?>
    </div>
</div>

<!-- ============ Modal: editor de líneas sobre el snapshot de la cámara ============ -->
<div id="lineaModal" class="modal" role="dialog" aria-modal="true" aria-labelledby="lineaTitulo">
    <div class="modal__content box p-5 modal__content--xl">
        <div class="flex items-center mb-4">
            <h3 id="lineaTitulo" class="media-modal__title mr-auto truncate">Editar líneas</h3>
            <span class="text-xs text-gray-500 dark:text-gray-600 mr-3" id="lineaSub">—</span>
            <a href="javascript:;" data-dismiss="modal" onclick="TrazadorCerrar()" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>
        </div>

        <p class="trazador-hint text-xs text-gray-500 dark:text-gray-600 mb-2" id="lineaHint">
            Dos clics en zona vacía crean una línea. Arrastra un extremo para ajustarla, o pulsa una línea
            para seleccionarla y editarla. <kbd>Supr</kbd> borra la seleccionada.
        </p>

        <div class="trazador-wrap">
            <div class="plan-wrap trazador-canvas-wrap">
                <canvas id="canvasLineas" width="<?= $canvas_w; ?>" height="<?= $canvas_h; ?>"></canvas>
            </div>

            <aside class="trazador-panel">
                <div class="trazador-panel__sel">
                    <span class="field-label">Línea seleccionada</span>
                    <div id="lineaSelInfo" class="trazador-panel__sel-info">Ninguna</div>
                    <button type="button" id="lineaEliminarBtn" class="button button--sm text-white bg-theme-6 shadow-md w-full mt-2" disabled
                            onclick="TrazadorEliminarSeleccionada()">Eliminar seleccionada</button>
                    <button type="button" class="button button--sm text-white bg-theme-2 shadow-md w-full mt-2"
                            onclick="TrazadorDescartar()">Deshacer cambios</button>
                </div>

                <span class="field-label mt-4">Líneas de esta cámara</span>
                <div id="lineas_lista" class="trazador-panel__lista"></div>
            </aside>
        </div>

        <div class="mt-4 flex flex-wrap gap-2 items-center">
            <button type="button" class="button text-white bg-theme-1 shadow-md" id="lineaGuardarBtn"
                    onclick="TrazadorGuardar()">Guardar líneas</button>
            <a href="javascript:;" data-dismiss="modal" onclick="TrazadorCerrar()" class="button text-white bg-theme-6 shadow-md">Cancelar</a>
            <span class="text-xs text-gray-500 dark:text-gray-600 ml-auto" id="lineaEstado"></span>
        </div>
    </div>
</div>
