<?php
/* La Forja · Tab Plano (El Yunque): pantalla central de disposición.
 *  - Vista central: maqueta 3D (si existe) o lienzo 2D para colocar cámaras.
 *  - Izquierda: subir imagen / dibujar croquis / elegir activo + generar 3D.
 *  - Derecha: cámaras fuera del plano (arrastrables) + líneas de la cámara.
 * Variables disponibles: $plano_act_cfg, $plano_subida_cfg, $plano_dibujo_cfg.
 *
 * Fase 2026-12-07: plano 3D. Si existe `plano3d_<local>.json` la pestaña abre
 * directamente la maqueta; el croquis original se abre en una pestaña nueva.
 */

require_once __DIR__ . "/../../../../libs/planos.php";
require_once __DIR__ . "/../../../../libs/plano3d.php";

$plano_activo_rel = plano_url($local_id_cfg);
$plano_activo_abs = $plano_activo_rel !== "" ? plano_dir() . basename($plano_activo_rel) : "";
$plano_activo_mtime = ($plano_activo_abs !== "" && is_file($plano_activo_abs)) ? (int)filemtime($plano_activo_abs) : 0;
$plano_activo_dim = ($plano_activo_abs !== "" && is_file($plano_activo_abs)) ? @getimagesize($plano_activo_abs) : null;

$p3d_existe = plano3d_existe($local_id_cfg);
$p3d_texto = plano3d_texto_leer($local_id_cfg);
$p3d_estado = plano3d_estado_leer($local_id_cfg);
$vista_def = (isset($_GET["vista"]) && $_GET["vista"] === "2d") ? "2d" : ($p3d_existe ? "3d" : "2d");
?>

<?php if (isset($_GET["ok"])): ?>
<div class="box p-3 mb-3 text-sm" style="border-color:rgba(46,158,68,.5)">Plano actualizado correctamente.</div>
<?php elseif (isset($_GET["err"])): ?>
<div class="box p-3 mb-3 text-sm" style="border-color:rgba(224,86,60,.6)">
    No se pudo guardar el plano (<?= htmlspecialchars((string)$_GET["err"]); ?>). Se conserva el anterior.
</div>
<?php endif; ?>

<div class="grid grid-cols-12 gap-6 items-start">

    <!-- ================= Columna izquierda: plano + senderos ================= -->
    <div class="col-span-12 xl:col-span-3 min-w-0 space-y-4">

        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">🗺️</span>
                Plano del local
            </div>

            <div class="rf-tabs" role="tablist" aria-label="Plano en uso">
                <a role="tab" aria-selected="<?= $plano_act_cfg === "subida" ? "true" : "false"; ?>"
                   class="rf-tab<?= $plano_act_cfg === "subida" ? " is-active" : ""; ?><?= !$plano_subida_cfg ? " is-empty" : ""; ?>"
                   href="?page=config&tab=plano&accion=plano_activo&tipo=subida">Imagen subida</a>
                <a role="tab" aria-selected="<?= $plano_act_cfg === "dibujo" ? "true" : "false"; ?>"
                   class="rf-tab<?= $plano_act_cfg === "dibujo" ? " is-active" : ""; ?><?= !$plano_dibujo_cfg ? " is-empty" : ""; ?>"
                   href="?page=config&tab=plano&accion=plano_activo&tipo=dibujo">Croquis dibujado</a>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1 mb-3">
                El plano marcado es el fondo del lienzo. La pestaña sin archivo todavía no puede activarse.
            </p>

            <p class="text-xs text-gray-500 dark:text-gray-600 mb-2">
                Plano activo:
                <b><?= $plano_activo_rel !== "" ? htmlspecialchars(basename($plano_activo_rel)) : "ninguno"; ?></b>
                <?php if ($plano_activo_mtime > 0): ?> · <?= date("d/m/Y H:i", $plano_activo_mtime); ?><?php endif; ?>
                <?php if (is_array($plano_activo_dim)): ?> · <?= (int)$plano_activo_dim[0]; ?>×<?= (int)$plano_activo_dim[1]; ?><?php endif; ?>
            </p>
            <?php if ($plano_activo_rel !== ""): ?>
            <a href="<?= htmlspecialchars($plano_activo_rel . "?v=" . $plano_activo_mtime); ?>" target="_blank" rel="noopener"
               class="block mb-3 rounded overflow-hidden border" style="border-color:rgba(201,162,39,.25)">
                <img src="<?= htmlspecialchars($plano_activo_rel . "?v=" . $plano_activo_mtime); ?>"
                     alt="Vista previa del plano activo" loading="lazy" style="display:block;width:100%;max-height:200px;object-fit:contain;background:#000">
            </a>
            <?php endif; ?>

            <form action="?page=config&tab=plano&accion=plano" method="POST" enctype="multipart/form-data" name="formplano" id="formplano">
                <label for="plano" class="field-label">Imagen del plano</label>
                <div class="flex flex-col sm:flex-row gap-2 items-stretch sm:items-center">
                    <input type="file" name="plano" id="plano" class="input border w-full">
                    <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="cargarplano()">Cargar</button>
                </div>
            </form>

            <div class="flex flex-col sm:flex-row gap-2 mt-3">
                <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="abrirDibujo()">
                    <?= $plano_dibujo_cfg ? "✏️ Editar croquis" : "✏️ Dibujar croquis"; ?>
                </button>
                <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="abrirPlano3dModal()">
                    🧊 Generar plano 3D
                </button>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1">
                El croquis se dibuja a mano alzada en un editor tipo Paint. «Generar plano 3D» crea la
                maqueta del local a partir de una descripción escrita, del croquis y de lo que ven las cámaras.
                <?= $plano_dibujo_cfg ? " Ya tienes un croquis: se cargará para retocarlo." : ""; ?>
            </p>

            <?php if ($plano_activo_rel !== ""): ?>
            <p class="text-xs mt-2">
                <a class="link" href="<?= htmlspecialchars($plano_activo_rel . "?v=" . $plano_activo_mtime); ?>"
                   target="_blank" rel="noopener">Abrir el croquis original en una pestaña nueva ↗</a>
            </p>
            <?php endif; ?>

            <?php if ($p3d_existe): ?>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-3">
                Maqueta 3D disponible:
                <b><?= htmlspecialchars(date("d/m/Y H:i", (int)(@filemtime(plano3d_path($local_id_cfg)) ?: time()))); ?></b>
                · <a class="link" href="?page=config&tab=plano&vista=2d">ver lienzo 2D</a>
            </p>
            <?php endif; ?>
        </div>

        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">🛤️</span>
                <?= rf_term_html("senderos"); ?>
            </div>
            <label class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 cursor-pointer" data-lore="senderos" data-lore-pro="pro-senderos">
                <input type="checkbox" id="yunqueModoSenderos" style="accent-color:var(--mordor-oro)"> <?= rf_term_html("modo-senderos"); ?>
            </label>
            <div class="mt-3">
                <label for="yunqueEstilo" class="field-label">Estilo de trazado</label>
                <select id="yunqueEstilo" class="input border w-full">
                    <option value="recto">Recto</option>
                    <option value="ortogonal">Ángulos rectos</option>
                    <option value="curvo">Curvo</option>
                </select>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-2">
                Con el <?= rf_term_html("modo-senderos-lc"); ?> activo, haz clic sobre dos nodos para unirlos. Los nodos son cámaras
                <strong>sin</strong> líneas o las <strong>líneas</strong> de cámaras con líneas. Arrastra los puntos
                intermedios para personalizar el trazado (pasillos); Shift+clic sobre un punto lo elimina.
            </p>
        </div>

        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">🛤️</span>
                Trayectos (3D)
            </div>
            <div class="flex flex-wrap gap-2">
                <button type="button" class="button button--sm text-white bg-theme-2 shadow-md" onclick="Plano3DUI.toggleTrayectos()">🛤️ Ver trayectos</button>
                <button type="button" class="button button--sm text-white bg-theme-1 shadow-md" onclick="Plano3DUI.editarTrayectos()">✏️ Dibujar trayecto</button>
                <button type="button" class="button button--sm text-white bg-theme-6 shadow-md hidden" id="plano3dTraySalir"
                        onclick="Plano3DUI.salirEdicionTrayectos()">Salir</button>
            </div>
            <label class="field-label mt-2" for="plano3dTrayPlanta">Planta para dibujar</label>
            <select id="plano3dTrayPlanta" class="input border w-full"></select>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1">
                Haz clic en dos nodos (cámaras o líneas) para unirlos con un trayecto. Con «✏️» sobre un
                trayecto de la lista puedes arrastrar sus puntos intermedios.
            </p>
            <p id="plano3dTrayEstado" class="text-xs text-gray-500 dark:text-gray-600 mt-1"></p>
            <div id="plano3dTrayLista" class="text-xs text-gray-600 dark:text-gray-500 mt-2 space-y-1"></div>
            <div class="mt-3 border-t pt-2" style="border-color:rgba(148,163,184,.3)">
                <p class="text-xs text-gray-500 dark:text-gray-600">Migración desde el plano 2D (no destructiva)</p>
                <div class="flex flex-wrap gap-2 mt-1">
                    <button type="button" class="button button--sm text-white bg-theme-2 shadow-md" onclick="Plano3DUI.migrarPreview()">👁 Previsualizar</button>
                    <button type="button" class="button button--sm text-white bg-theme-1 shadow-md" onclick="Plano3DUI.migrarAplicar()">⬇ Aplicar</button>
                    <button type="button" class="button button--sm text-white bg-theme-6 shadow-md" onclick="Plano3DUI.migrarBorrar()">🗑 Borrar migrados</button>
                </div>
                <p id="plano3dMigrarMsg" class="text-xs text-gray-500 dark:text-gray-600 mt-1"></p>
            </div>
            <p id="plano3dCobertura" class="text-xs text-gray-500 dark:text-gray-600 mt-2"></p>
        </div>
    </div>

    <!-- ================= Columna central: maqueta 3D / lienzo 2D ================= -->
    <div class="col-span-12 xl:col-span-6 min-w-0">
        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">⚒️</span>
                <span data-lore="el-yunque"><?= rf_term_html("yunque"); ?></span>
                <span id="yunqueEstado" class="yunque-estado yunque-estado--pend ml-auto"></span>
            </div>

            <?php if ($p3d_existe): ?>
            <div class="rf-tabs mb-2" role="tablist" aria-label="Vista del plano">
                <a role="tab" class="rf-tab<?= $vista_def === "3d" ? " is-active" : ""; ?>"
                   aria-selected="<?= $vista_def === "3d" ? "true" : "false"; ?>"
                   href="?page=config&tab=plano" data-vista-plano="3d">🧊 Plano 3D</a>
                <a role="tab" class="rf-tab<?= $vista_def === "2d" ? " is-active" : ""; ?>"
                   aria-selected="<?= $vista_def === "2d" ? "true" : "false"; ?>"
                   href="?page=config&tab=plano&vista=2d" data-vista-plano="2d">🗺️ Colocar cámaras (2D)</a>
            </div>
            <?php endif; ?>

            <!-- ---------------- Maqueta 3D ---------------- -->
            <div id="plano3dPanel" class="<?= ($p3d_existe && $vista_def === "3d") ? "" : "hidden"; ?>">
                <div class="p3d-barra">
                    <div class="p3d-barra__pisos" id="plano3dPisos"></div>
                    <div class="p3d-barra__acciones">
                        <button type="button" id="plano3dLineasBtn" class="button button--sm text-white bg-theme-2 shadow-md"
                                aria-pressed="false" onclick="Plano3DUI.toggleLineas()">📏 Ver líneas</button>
                        <button type="button" class="button button--sm text-white bg-theme-2 shadow-md"
                                onclick="Plano3DUI.recalcularLineas()">♻ Recalcular</button>
                        <button type="button" class="button button--sm text-white bg-theme-2 shadow-md"
                                onclick="Plano3DUI.abrirCalibracion()">🎯 Calibrar cámara</button>
                        <button type="button" id="plano3dAutoBtn" class="button button--sm text-white bg-theme-3 shadow-md"
                                aria-expanded="false" aria-controls="plano3dAuto"
                                onclick="Plano3DUI.toggleAuto()">🧭 Autoubicar cámaras</button>
                        <button type="button" class="button button--sm text-white bg-theme-2 shadow-md" onclick="Plano3DUI.verTodas()">Todas</button>
                        <button type="button" id="plano3dTrayBarraBtn" class="button button--sm text-white bg-theme-2 shadow-md"
                                aria-pressed="false" onclick="Plano3DUI.toggleTrayectos()">🛤️ Trayectos</button>
                        <?php if ($plano_activo_rel !== ""): ?>
                        <a class="button button--sm text-white bg-theme-2 shadow-md"
                           href="<?= htmlspecialchars($plano_activo_rel . "?v=" . $plano_activo_mtime); ?>"
                           target="_blank" rel="noopener">Croquis ↗</a>
                        <?php endif; ?>
                    </div>
                </div>
                <p id="plano3dLineasResumen" class="text-xs text-gray-500 dark:text-gray-600 mb-1"></p>
                <div id="plano3dLineasAcciones" class="hidden mb-1 flex gap-2">
                    <button type="button" class="button button--sm text-white bg-theme-1 shadow-md" onclick="Plano3DUI.guardarEdicion()">Guardar posición</button>
                    <button type="button" class="button button--sm text-white bg-theme-6 shadow-md" onclick="Plano3DUI.cancelarEdicion()">Cancelar</button>
                </div>
                <div id="plano3dLineasLista" class="text-xs text-gray-500 dark:text-gray-600 mb-1 flex flex-wrap gap-2"></div>

                <!-- Autoubicación de cámaras (v3) -->
                <section id="plano3dAuto" class="p3d-auto hidden" aria-label="Autoubicación de cámaras">
                    <div class="p3d-auto__bar">
                        <label class="p3d-auto__modo">
                            <span>Aplicación</span>
                            <select id="plano3dAutoModo" onchange="Plano3DUI.autoCambiarModo(this.value)">
                                <option value="revisar">Revisar siempre</option>
                                <option value="auto">Aplicar si es fiable</option>
                                <option value="avisar">Solo avisar</option>
                            </select>
                        </label>
                        <button type="button" class="button button--sm text-white bg-theme-2 shadow-md"
                                onclick="Plano3DUI.autoLanzar()">Autoubicar todas</button>
                        <button type="button" id="plano3dAutoCancelar" class="button button--sm text-white bg-theme-6 shadow-md hidden"
                                onclick="Plano3DUI.autoCancelar()">Cancelar</button>
                        <span id="plano3dAutoEstado" class="p3d-auto__estado text-xs text-gray-600 dark:text-gray-500"
                              role="status" aria-live="polite"></span>
                    </div>
                    <div id="plano3dAutoLista" class="p3d-auto__lista"></div>
                </section>
                <div id="plano3dLienzo" class="p3d-lienzo" role="img" aria-label="Maqueta 3D del local">
                    <p class="p3d-cargando" id="plano3dCargando">Cargando la maqueta 3D…</p>
                </div>
                <div id="plano3dCam" class="p3d-cam hidden"></div>
                <p class="text-xs text-gray-500 dark:text-gray-600 mt-2">
                    Arrastra para girar, rueda para acercar y haz clic en una cámara (cono rosa) para ver su imagen en vivo.
                    Las plantas se apilan según su cota; usa los botones para aislarlas.
                </p>
            </div>

            <!-- ---------------- Lienzo 2D (El Yunque) ---------------- -->
            <div id="plano2dPanel" class="<?= ($p3d_existe && $vista_def === "3d") ? "hidden" : ""; ?>">
                <div class="yunque-leyenda text-xs text-gray-500 dark:text-gray-600 mb-2 flex flex-wrap gap-3">
                    <span><span class="yunque-dot" style="background:#2e9e44"></span> cámara completa</span>
                    <span><span class="yunque-dot" style="background:#e0563c"></span> cámara con líneas pendientes</span>
                    <span><span class="yunque-dot" style="background:#d22829"></span> nodo cámara</span>
                    <span><span class="yunque-dot" style="background:#2596be"></span> nodo línea</span>
                    <span><span class="yunque-dot" style="background:#ffed00"></span> línea en el plano</span>
                    <span><span class="yunque-dot" style="background:#9a6bff"></span> <?= rf_term_html("sendero"); ?></span>
                </div>

                <div class="plan-wrap">
                    <canvas id="canvasID" width="<?= CANVAS_WIDTH; ?>" height="<?= CANVAS_HEIGHT; ?>"
                            style="border-style:solid;border-width:1px;border-color:var(--mordor-humo);"
                            class="yunque-canvas"></canvas>
                </div>
                <p class="text-xs text-gray-500 dark:text-gray-600 mt-2">
                    Arrastra las cámaras desde la derecha al plano (se autoguardan al soltar). Clic en una cámara para
                    ver y arrastrar sus líneas. Con «<?= rf_term_html("modo-senderos-lc"); ?>», clic sobre dos nodos para unirlos.
                </p>
            </div>
        </div>
    </div>

    <!-- ================= Columna derecha: cámaras + líneas ================= -->
    <div class="col-span-12 xl:col-span-3 min-w-0 space-y-4">
        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">📷</span>
                Cámaras fuera del plano
            </div>
            <div id="yunqueCamsFuera" class="yunque-cams-fuera"></div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-2">
                Arrastra una cámara al plano para colocarla.
            </p>
        </div>

        <div class="form-section">
            <div class="form-section__title">
                <span class="form-section__emoji" aria-hidden="true">📏</span>
                <span id="yunqueLineasTitulo">Líneas de la cámara</span>
            </div>
            <div id="yunqueLineasPanel" class="yunque-lineas-panel">
                <p class="text-xs text-gray-500 dark:text-gray-600">Haz clic en una cámara del plano para ver sus líneas.</p>
            </div>
        </div>
    </div>
</div>

<!-- ============ Modal: generar el plano 3D ============ -->
<div id="plano3dModal" class="modal" role="dialog" aria-modal="true" aria-labelledby="plano3dTitulo">
    <div class="modal__content box p-5" style="max-width:760px">
        <div class="flex items-center mb-4">
            <h3 id="plano3dTitulo" class="media-modal__title mr-auto truncate">🧊 Generar plano 3D del local</h3>
            <a href="javascript:;" data-dismiss="modal" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>
        </div>

        <ol class="p3d-pasos text-xs text-gray-500 dark:text-gray-600 mb-3">
            <li>Describe el plano con todo el detalle que puedas (salas, muebles, cámaras, escaleras).</li>
            <li>El generador lee el croquis y el último fotograma de cada cámara.</li>
            <li>Con todo eso compone la maqueta 3D, que luego puedes revisar aquí y en el JSON.</li>
        </ol>

        <label for="plano3dTexto" class="field-label">Descripción del plano (texto libre)</label>
        <textarea id="plano3dTexto" class="input border w-full" rows="12"
                  placeholder="Arriba a la izquierda, 2 salas: SA Archivo, SC Cocina. Los rectángulos con un punto negro son mesas con su silla…"><?= htmlspecialchars($p3d_texto); ?></textarea>

        <label class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 mt-2 cursor-pointer">
            <input type="checkbox" id="plano3dSnapshots"> Leer también lo que ve cada cámara
            <span class="text-xs text-gray-500 dark:text-gray-600">(más lento: varios minutos por cámara)</span>
        </label>

        <div class="mt-4 flex flex-wrap gap-2 items-center">
            <button type="button" class="button text-white bg-theme-1 shadow-md" id="plano3dBoton" onclick="Plano3DUI.generar()">
                Generar maqueta
            </button>
            <button type="button" class="button text-white bg-theme-6 shadow-md hidden" id="plano3dCancelar" onclick="Plano3DUI.cancelar()">
                Cancelar
            </button>
            <a href="javascript:;" data-dismiss="modal" class="button text-white bg-theme-2 shadow-md">Cerrar</a>
            <span id="plano3dEstadoTxt" class="text-xs text-gray-500 dark:text-gray-600"></span>
        </div>

        <p class="text-xs text-gray-500 dark:text-gray-600 mt-2">
            La generación se ejecuta en segundo plano: puedes cerrar esta ventana y seguir trabajando.
            En este servidor (CPU, sin GPU) puede tardar bastante; mientras tanto puedes verla en el
            visor 3D o retocar el JSON de abajo.
        </p>

        <div id="plano3dProgresoWrap" class="p3d-progreso mt-3 hidden">
            <div class="p3d-progreso__barra"><span id="plano3dProgreso" style="width:0%"></span></div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1" id="plano3dPaso">Preparando…</p>
        </div>

        <details class="mt-4">
            <summary class="text-xs cursor-pointer text-gray-500 dark:text-gray-600">Ver / editar el JSON de la maqueta</summary>
            <textarea id="plano3dJson" class="input border w-full mt-2" rows="14" spellcheck="false"
                      placeholder="Aún no hay maqueta."></textarea>
            <button type="button" class="button button--sm text-white bg-theme-1 shadow-md mt-2" onclick="Plano3DUI.guardarJson()">
                Guardar JSON
            </button>
            <span id="plano3dJsonMsg" class="text-xs text-gray-500 dark:text-gray-600 ml-2"></span>
        </details>
    </div>
</div>

<!-- ============ Calibración manual cámara ↔ maqueta 3D (acoplada) ============ -->
<div id="plano3dCalib" class="p3d-cal-host"></div>

<link rel="stylesheet" href="./pages/config/plano3d/cam_visor.css">

<script type="importmap">
{
  "imports": {
    "three": "./files/three/three.module.js",
    "three/addons/": "./files/three/addons/"
  }
}
</script>
<script type="module">
import { crearVisor, aplicarTexturaPlano } from './pages/config/plano3d/viewer.js';
import { montarVisorCamara } from './pages/config/plano3d/cam_visor.js';
import { crearCalibrador } from './pages/config/plano3d/calibrar.js';

const AJAX = 'pages/config/acciones_ajax.php';
const PLANO_URL = <?= json_encode($plano_activo_rel ?: ""); ?>;
const VISTA_INICIAL = <?= json_encode($vista_def); ?>;
const LOCAL_ID = <?= (int)$local_id_cfg; ?>;

const UI = window.Plano3DUI = window.Plano3DUI || {};
let visor = null;
let maqueta = null;
let sondeo = null;

function esc(s) {
  return String(s === undefined || s === null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

async function pedirEstado() {
  const r = await fetch(AJAX + '?a=23', { cache: 'no-store' });
  return r.json();
}

function pintarCam(pos) {
  const cont = document.getElementById('plano3dCam');
  if (!cont) return;
  if (!pos || (!pos.estado && !pos.maqueta)) {
    cont.classList.add('hidden');
    return;
  }
  const m = pos.maqueta;
  let cam = null;
  (m && m.plantas || []).forEach((p) => (p.camaras || []).forEach((c) => {
    if (String(c.id) === String(pos.camara)) cam = c;
  }));
  if (!cam) {
    cont.innerHTML = '<p class="text-xs text-gray-500 dark:text-gray-600">Esta cámara aún no está en la maqueta.</p>';
    cont.classList.remove('hidden');
    return;
  }
  const url = 'fotos_camara/' + cam.id + '.jpg?t=' + Date.now();
  cont.innerHTML = '<div class="p3d-cam__cab">'
    + '<b>' + (cam.num ? cam.num + ' · ' : '') + esc(cam.nombre) + '</b>'
    + '<button type="button" class="button button--sm text-white bg-theme-6 ml-auto" onclick="document.getElementById(\'plano3dCam\').classList.add(\'hidden\')">×</button>'
    + '</div>'
    + '<img src="' + url + '" alt="Última imagen de la cámara ' + esc(cam.nombre) + '" loading="lazy">'
    + (cam.vista ? '<p class="text-xs text-gray-500 dark:text-gray-600 p-2">' + esc(cam.vista) + '</p>' : '');
  cont.classList.remove('hidden');
}

/* Clic en una cámara del plano 3D: stream EN DIRECTO en el visor propio de la
   pestaña (plano3d/cam_visor.js), sin depender del modal compartido de Midone
   (rfCamModal), que podía no abrirse en este contexto y fallar en silencio.
   El visor se abre al instante con «Cargando cámara…»; a=28 valida que la
   cámara sea del local de la sesión y firma un token fresco (5 min). Cualquier
   fallo (endpoint, red o MJPEG) se pinta en el propio visor con la última
   imagen como respaldo. */
const visorCamara = montarVisorCamara({
  /* Al cerrar el directo se restaura la vista 3D previa a la primera apertura y
     el panel lateral `plano3dCam` se queda con la última imagen de esa cámara:
     sigue siendo el modo «sin click» para ver el estado. */
  alCerrar: (id) => {
    restaurarVistaPlano();
    pintarCam({ camara: id, maqueta });
  },
});

/* Vista del visor 3D antes de abrir el primer directo: se conserva mientras el
   usuario salta de cámara en cámara y se repone al cerrar el visor, para que el
   plano 3D no se quede encuadrado en la última cámara pulsada. */
let vistaPlanoPrevia = null;

function restaurarVistaPlano() {
  if (visor && vistaPlanoPrevia) {
    try {
      visor.fijarVista(vistaPlanoPrevia);
    } catch (e) {
      console.warn('No se pudo restaurar la vista del plano 3D:', e);
    }
  }
  vistaPlanoPrevia = null;
}

async function cargarCamaraVivo(id) {
  const r = await fetch(AJAX + '?a=28&camara=' + encodeURIComponent(id), { cache: 'no-store', credentials: 'same-origin' });
  let j = null;
  try {
    j = await r.json();
  } catch (e) {
    throw new Error('respuesta no válida del servidor (' + r.status + ').');
  }
  if (!j || !j.ok) {
    throw new Error((j && j.error) || 'sin acceso a la cámara (' + r.status + ').');
  }
  return j;
}

function abrirCamaraVivo(id) {
  const lateral = document.getElementById('plano3dCam');
  if (lateral) lateral.classList.add('hidden');
  /* Guarda la vista 3D solo en la PRIMERA apertura: al cerrar se vuelve a la
     vista que había antes de pulsar la primera cámara, no a la de la última. */
  if (visor && vistaPlanoPrevia === null) {
    try {
      vistaPlanoPrevia = visor.vistaActual();
    } catch (e) {
      vistaPlanoPrevia = null;
    }
  }
  visorCamara.abrir(id, cargarCamaraVivo);
}

function montarPisos() {
  const cont = document.getElementById('plano3dPisos');
  if (!cont) return;
  const ps = (maqueta && maqueta.plantas) || [];
  cont.innerHTML = '';
  ps.forEach((p) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'p3d-piso';
    b.textContent = p.nombre || ('Planta ' + p.id);
    b.onclick = () => { if (visor) visor.verPlanta(p.id); };
    cont.appendChild(b);
  });
}

function montarVisor() {
  const cont = document.getElementById('plano3dLienzo');
  if (!cont) return;
  /* Un visor nuevo invalida cualquier vista guardada del anterior. */
  vistaPlanoPrevia = null;
  cont.innerHTML = '';
  if (!maqueta) {
    cont.innerHTML = '<p class="p3d-cargando">Todavía no hay maqueta 3D. Usa «Generar plano 3D».</p>';
    return;
  }
  try {
    visor = crearVisor(cont, maqueta, {
      onCamara: (id) => {
        abrirCamaraVivo(id);
        if (visor) visor.enfocarCamara(id);
      },
    });
    if (PLANO_URL) {
      const p2 = maqueta.plano2d || {};
      const escala = Number(maqueta.escala_px_m || 0);
      if (p2.ancho && p2.alto && escala) {
        // La textura del croquis solo cuadra si conocemos la escala y el origen.
        aplicarTexturaPlano(visor, maqueta, PLANO_URL);
      }
    }
    montarPisos();
  } catch (e) {
    cont.innerHTML = '<p class="p3d-cargando">No se pudo dibujar la maqueta: ' + esc(e.message) + '</p>';
    console.error(e);
  }
}

function mostrarVista(cual) {
  const p3 = document.getElementById('plano3dPanel');
  const p2 = document.getElementById('plano2dPanel');
  if (!p3 || !p2) return;
  const es3d = cual === '3d';
  p3.classList.toggle('hidden', !es3d);
  p2.classList.toggle('hidden', es3d);
  document.querySelectorAll('[data-vista-plano]').forEach((a) => {
    a.classList.toggle('is-active', a.dataset.vistaPlano === cual);
  });
  if (es3d && !visor) montarVisor();
  if (es3d && visor) visor.pintar();
}

UI.verTodas = function () { if (visor) visor.verTodas(); };

/* ================= Líneas de vigilancia en el 3D ================= */
const LINEAS_AJAX = 'pages/config/plano3d/lineas_ajax.php';
const Lineas3D = { activo: false, datos: null, verificando: false, cargado: false };

function l3dNum(v) { return typeof v === 'number' ? v : parseFloat(v); }

function lineasParaVisor(datos) {
  const out = [];
  (datos.lineas || []).forEach((l) => {
    const ax = l3dNum(l.ax), az = l3dNum(l.az), bx = l3dNum(l.bx), bz = l3dNum(l.bz);
    let puntos = null;
    if (l.puntos) {
      try {
        const p = typeof l.puntos === 'string' ? JSON.parse(l.puntos) : l.puntos;
        if (Array.isArray(p) && p.length >= 2) puntos = p;
      } catch (e) { /* ignore */ }
    }
    const hayPuntos = puntos && puntos.length >= 2;
    if (!hayPuntos && ![ax, az, bx, bz].every(Number.isFinite)) return;
    out.push({
      linea_id: l.linea_id,
      linea_nombre: l.linea_nombre || '',
      camara_id: l.camara_id,
      estado: l.pl3_estado || 'pendiente',
      ax, az, bx, bz, puntos,
      planta_id: l3dNum(l.planta_id),
      cota: l3dNum(l.cota) || 0,
      alto: l3dNum(l.pl3_alto) || 2,
      origen: l.pl3_origen || '',
      algoritmo_version: l3dNum(l.pl3_algoritmo_version) || 0,
    });
  });
  return out;
}

function pintarResumenLineas(datos) {
  const el = document.getElementById('plano3dLineasResumen');
  if (!el) return;
  const r = datos.resumen || {};
  if (!r.total) { el.textContent = 'Este local no tiene líneas de cámara.'; return; }
  el.textContent = r.total + ' líneas · ' + (r.verificadas || 0) + ' verificadas · '
    + (r.sin_verificar || 0) + ' sin verificar · ' + (r.pendientes || 0) + ' pendientes'
    + (r.deriva ? ' · ' + r.deriva + ' con deriva' : '');
}

function aplicarDatosLineas(datos) {
  Lineas3D.datos = datos;
  if (!visor) return;
  visor.fijarLineas(lineasParaVisor(datos));
  visor.mostrarLineas(Lineas3D.activo);
  pintarResumenLineas(datos);
  pintarListaCorregibles(datos);
}

/** Lista de líneas que necesitan revisión, con acceso directo a la corrección. */
function pintarListaCorregibles(datos) {
  const cont = document.getElementById('plano3dLineasLista');
  if (!cont) return;
  cont.innerHTML = '';
  const revisar = (datos.lineas || []).filter((l) => {
    const e = l.pl3_estado || '';
    return e === 'pendiente' || e === 'deriva' || e === '';
  });
  revisar.forEach((l) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'button button--sm text-white bg-theme-2 shadow-md';
    const est = l.pl3_estado === 'deriva' ? 'deriva' : 'revisar';
    b.textContent = '✎ ' + (l.linea_nombre || ('Línea ' + l.linea_id)) + ' (' + est + ')';
    b.onclick = () => UI.corregirLinea(l.linea_id);
    cont.appendChild(b);
  });
}

async function cargarLineas3D(accion) {
  const r = await fetch(LINEAS_AJAX + '?a=' + encodeURIComponent(accion), { cache: 'no-store', credentials: 'same-origin' });
  return r.json();
}

UI.toggleLineas = async function () {
  if (!visor) { montarVisor(); if (!visor) return; }
  const btn = document.getElementById('plano3dLineasBtn');
  if (Lineas3D.activo) {
    Lineas3D.activo = false;
    visor.mostrarLineas(false);
    if (btn) { btn.textContent = '📏 Ver líneas'; btn.setAttribute('aria-pressed', 'false'); }
    return;
  }
  Lineas3D.activo = true;
  if (btn) { btn.textContent = '📏 Ocultar líneas'; btn.setAttribute('aria-pressed', 'true'); }
  // Mostrar = reutilizar lo que ya hay. Solo la PRIMERA vez carga y calcula.
  if (Lineas3D.cargado && Lineas3D.datos) {
    visor.fijarLineas(lineasParaVisor(Lineas3D.datos));
    visor.mostrarLineas(true);
    return;
  }
  try {
    aplicarDatosLineas(await cargarLineas3D('listar'));
    const prep = await cargarLineas3D('preparar');
    if (prep && prep.ok) aplicarDatosLineas(prep);
    Lineas3D.cargado = true;
    verificarCamarasLineas();
  } catch (e) {
    console.error('Líneas 3D:', e);
    const el = document.getElementById('plano3dLineasResumen');
    if (el) el.textContent = 'No se pudieron cargar las líneas: ' + e.message;
  }
};

/** Recalcula explícitamente la geometría (botón «Recalcular»). */
UI.recalcularLineas = async function () {
  if (!visor) montarVisor();
  try {
    const prep = await cargarLineas3D('preparar');
    if (prep && prep.ok) {
      aplicarDatosLineas(prep);
      Lineas3D.cargado = true;
      Lineas3D.activo = true;
      const btn = document.getElementById('plano3dLineasBtn');
      if (btn) { btn.textContent = '📏 Ocultar líneas'; btn.setAttribute('aria-pressed', 'true'); }
      visor.mostrarLineas(true);
      verificarCamarasLineas();
    }
  } catch (e) {
    console.error('Recalcular líneas:', e);
  }
};

async function verificarCamarasLineas() {
  if (Lineas3D.verificando) return;
  const datos = Lineas3D.datos;
  if (!datos) return;
  Lineas3D.verificando = true;
  const cams = Object.keys(datos.camaras || {});
  for (const cid of cams) {
    try {
      const r = await fetch(LINEAS_AJAX + '?a=verificar&camara=' + encodeURIComponent(cid),
        { cache: 'no-store', credentials: 'same-origin' });
      const res = await r.json();
      if (res && res.ok && Array.isArray(res.lineas)) {
        res.lineas.forEach((l) => {
          if (visor) visor.actualizarEstadoLinea(l.linea_id, l.estado, l.confianza);
          const dato = (datos.lineas || []).find((x) => String(x.linea_id) === String(l.linea_id));
          if (dato) { dato.pl3_estado = l.estado; dato.pl3_confianza = l.confianza; }
        });
        pintarResumenLineas({ lineas: datos.lineas, resumen: resumenDesde(datos.lineas) });
      }
    } catch (e) {
      console.warn('No se pudo verificar la cámara ' + cid, e);
    }
  }
  Lineas3D.verificando = false;
}

function resumenDesde(lineas) {
  const r = { total: 0, verificadas: 0, sin_verificar: 0, pendientes: 0, deriva: 0 };
  (lineas || []).forEach((l) => {
    r.total++;
    const e = l.pl3_estado;
    if (e === 'verificada') r.verificadas++;
    else if (e === 'sin_verificar') r.sin_verificar++;
    else if (e === 'deriva') r.deriva++;
    else r.pendientes++;
  });
  return r;
}

/** Al hacer clic en una etiqueta de línea, entra en edición cenital. */
UI.corregirLinea = function (id) {
  if (!visor || !visor.editarLinea(id)) return;
  const acc = document.getElementById('plano3dLineasAcciones');
  if (acc) acc.classList.remove('hidden');
};

UI.guardarEdicion = async function () {
  if (!visor) return;
  const coords = visor.lineaEnEdicion();
  if (!coords) return;
  const r = await fetch(LINEAS_AJAX + '?a=guardar', {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(coords),
  });
  const d = await r.json();
  if (d && d.ok) {
    visor.finalizarEdicion();
    const acc = document.getElementById('plano3dLineasAcciones');
    if (acc) acc.classList.add('hidden');
    aplicarDatosLineas(await cargarLineas3D('listar'));
  } else {
    alert('No se pudo guardar: ' + ((d && d.error) || 'error'));
  }
};

UI.cancelarEdicion = function () {
  if (visor) visor.finalizarEdicion();
  const acc = document.getElementById('plano3dLineasAcciones');
  if (acc) acc.classList.add('hidden');
};

/* ================= Calibración manual contra la maqueta 3D ================= */
let calibrador = null;

function calibradorDe() {
  if (calibrador) return calibrador;
  calibrador = crearCalibrador({
    contenedor: document.getElementById('plano3dCalib'),
    ajax: LINEAS_AJAX,
    getVisor: () => visor,
    getMaqueta: () => maqueta,
    getCamaras: () => {
      // Todas las cámaras colocadas en la maqueta (tengan líneas o no),
      // completando el nombre con el que ya trae el endpoint.
      const mapa = (Lineas3D.datos && Lineas3D.datos.camaras) || {};
      const out = new Map();
      Object.values(mapa).forEach((c) => out.set(String(c.id), { id: c.id, nombre: c.nombre }));
      ((maqueta && maqueta.plantas) || []).forEach((pl) => {
        (pl.camaras || []).forEach((c) => {
          if (!out.has(String(c.id))) {
            out.set(String(c.id), { id: c.id, nombre: c.nombre || ('Cámara ' + c.id) });
          }
        });
      });
      return [...out.values()];
    },
    getCalib: () => (Lineas3D.datos && Lineas3D.datos.calib) || {},
    tolerancia: 0.30,
    onGuardado: (d) => {
      aplicarDatosLineas(d);
      if (visor) { visor.fijarLineas(lineasParaVisor(d)); visor.mostrarLineas(true); }
      Lineas3D.cargado = true;
      Lineas3D.activo = true;
    },
  });
  return calibrador;
}

/** Abre la calibración (opcionalmente de una cámara concreta). */
UI.abrirCalibracion = async function (camaraId) {
  if (!visor) montarVisor();
  if (!Lineas3D.datos) {
    try { aplicarDatosLineas(await cargarLineas3D('listar')); } catch (e) { /* noop */ }
  }
  const cams = Object.values((Lineas3D.datos && Lineas3D.datos.camaras) || {});
  if (!cams.length) { alert('Este local no tiene cámaras con líneas.'); return; }
  await calibradorDe().abrir(camaraId || cams[0].id);
};

UI.cerrarCalibracion = function () {
  if (calibrador) calibrador.cerrar();
};

UI.abrirPanel = function () {
  if (VISTA_INICIAL === '3d' || maqueta) mostrarVista('3d');
};

UI.generar = async function () {
  const texto = document.getElementById('plano3dTexto').value.trim();
  const sin_snap = !document.getElementById('plano3dSnapshots').checked;
  if (texto.length < 40) {
    document.getElementById('plano3dEstadoTxt').textContent = 'Describe el plano con más detalle (al menos un par de frases).';
    return;
  }
  const boton = document.getElementById('plano3dBoton');
  boton.disabled = true;
  document.getElementById('plano3dCancelar').classList.remove('hidden');
  document.getElementById('plano3dProgresoWrap').classList.remove('hidden');
  document.getElementById('plano3dEstadoTxt').textContent = 'Lanzando el generador…';
  try {
    const r = await fetch(AJAX + '?a=24', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ texto, sin_snapshots: sin_snap }),
    });
    const d = await r.json();
    if (!d.ok) {
      document.getElementById('plano3dEstadoTxt').textContent = d.error || 'No se pudo lanzar la generación.';
      boton.disabled = false;
      return;
    }
    sondear();
  } catch (e) {
    document.getElementById('plano3dEstadoTxt').textContent = 'Error de red: ' + e.message;
    boton.disabled = false;
  }
};

UI.cancelar = async function () {
  await fetch(AJAX + '?a=27', { method: 'POST' });
  location.reload();
};

UI.guardarJson = async function () {
  const txt = document.getElementById('plano3dJson').value;
  const msg = document.getElementById('plano3dJsonMsg');
  let data;
  try { data = JSON.parse(txt); } catch (e) {
    msg.textContent = 'JSON inválido: ' + e.message;
    return;
  }
  const r = await fetch(AJAX + '?a=26', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ maqueta: data }),
  });
  const d = await r.json();
  if (d.ok) {
    msg.textContent = 'Guardado.';
    maqueta = d.maqueta;
    if (visor) visor.dispose();
    visor = null;
    montarVisor();
    mostrarVista('3d');
  } else {
    msg.textContent = 'Error: ' + (d.errores || []).join(' ');
  }
};

function sondear() {
  if (sondeo) return;
  sondeo = setInterval(async () => {
    let d;
    try { d = await pedirEstado(); } catch (e) { return; }
    const st = d.estado || {};
    document.getElementById('plano3dProgreso').style.width = (st.progreso || 0) + '%';
    document.getElementById('plano3dPaso').textContent = st.mensaje || st.paso || '';
    document.getElementById('plano3dEstadoTxt').textContent = st.estado || '';
    if (st.estado === 'listo' || st.estado === 'error') {
      clearInterval(sondeo);
      sondeo = null;
      document.getElementById('plano3dBoton').disabled = false;
      document.getElementById('plano3dCancelar').classList.add('hidden');
      if (st.estado === 'listo') {
        maqueta = d.maqueta;
        document.getElementById('plano3dJson').value = JSON.stringify(d.maqueta, null, 2);
        if (visor) visor.dispose();
        visor = null;
        montarVisor();
        mostrarVista('3d');
        document.getElementById('plano3dEstadoTxt').textContent = 'Maqueta lista.';
      } else {
        document.getElementById('plano3dEstadoTxt').textContent = st.mensaje || 'Error al generar.';
      }
    }
  }, 2000);
}

window.abrirPlano3dModal = function () {
  const m = document.getElementById('plano3dModal');
  if (!m) return;
  m.classList.add('show');
  m.style.marginTop = '0';
  m.style.marginLeft = '0';
  m.style.zIndex = '99999';
  if (m.parentNode !== document.body) document.body.appendChild(m);
  document.body.classList.add('overflow-y-hidden');
  const t = document.getElementById('plano3dTexto');
  if (t && !t.value && maqueta && maqueta.fuente) t.value = maqueta.fuente.texto || '';
};


/* ================= Autoubicación de cámaras contra el directo ================= */
const Auto = { abierto: false, timer: 0, datos: null, sondeo: 0 };

function autoEl(id) { return document.getElementById(id); }

function autoModoTexto(m) {
  return m === 'auto' ? 'aplicar si es fiable' : (m === 'avisar' ? 'solo avisar' : 'revisar siempre');
}

function autoSemanaforo(c) {
  const r = parseFloat(c.residuo_px || 0);
  const cob = parseFloat(c.cobertura || 0);
  const amb = parseFloat(c.ambiguedad || 0);
  if (!r && !cob) return ['gris', 'sin datos'];
  if (r <= 6 && cob >= 0.55 && amb <= 0.12) return ['ok', 'encaje bueno'];
  if (r <= 12 && cob >= 0.35) return ['medio', 'encaje aceptable'];
  return ['malo', 'encaje dudoso'];
}

function autoImagenUrl(bid, tipo) {
  return LINEAS_AJAX + '?a=autocalib_img&id=' + encodeURIComponent(bid)
    + '&tipo=' + encodeURIComponent(tipo) + '&t=' + Date.now();
}

function autoTarjeta(b) {
  const card = document.createElement('article');
  card.className = 'p3d-auto__card';
  card.dataset.borrador = b.id;

  const [nivel, etiqueta] = autoSemanaforo(b);
  const cab = document.createElement('header');
  cab.className = 'p3d-auto__cab';
  const h = document.createElement('h3');
  h.className = 'p3d-auto__titulo';
  h.textContent = 'Cámara ' + (b.camara_id || '?') + ' · borrador #' + b.id;
  const chip = document.createElement('span');
  chip.className = 'p3d-auto__chip p3d-auto__chip--' + nivel;
  chip.textContent = etiqueta;
  cab.appendChild(h);
  cab.appendChild(chip);
  card.appendChild(cab);

  if (b.imagenes && b.imagenes.actual && b.imagenes.propuesta) {
    const cmp = document.createElement('div');
    cmp.className = 'p3d-auto__cmp';
    const imgA = document.createElement('img');
    imgA.src = autoImagenUrl(b.id, 'actual');
    imgA.alt = 'Alambre de la maqueta con la pose actual de la cámara';
    imgA.loading = 'lazy';
    const imgP = document.createElement('img');
    imgP.className = 'p3d-auto__cmp-top';
    imgP.src = autoImagenUrl(b.id, 'propuesta');
    imgP.alt = 'Alambre de la maqueta con la pose propuesta';
    imgP.loading = 'lazy';
    imgP.style.clipPath = 'inset(0 50% 0 0)';
    const rango = document.createElement('input');
    rango.type = 'range';
    rango.min = '0'; rango.max = '100'; rango.value = '50';
    rango.className = 'p3d-auto__slider';
    rango.setAttribute('aria-label', 'Comparar la pose actual (izquierda) con la propuesta (derecha)');
    const leyenda = document.createElement('p');
    leyenda.className = 'p3d-auto__leyenda text-xs';
    leyenda.textContent = 'Izquierda: pose actual (rojo). Derecha: pose propuesta (verde). Desliza para comparar.';
    rango.addEventListener('input', () => {
      imgP.style.clipPath = 'inset(0 ' + (100 - parseInt(rango.value, 10)) + '% 0 0)';
    });
    cmp.appendChild(imgA);
    cmp.appendChild(imgP);
    cmp.appendChild(rango);
    card.appendChild(cmp);
    card.appendChild(leyenda);
  }

  const met = document.createElement('dl');
  met.className = 'p3d-auto__met';
  const datos = [
    ['Residuo', (parseFloat(b.residuo_px || 0).toFixed(1)) + ' px'],
    ['Cobertura', Math.round(100 * parseFloat(b.cobertura || 0)) + ' %'],
    ['Ambigüedad', (parseFloat(b.ambiguedad || 0)).toFixed(2)],
    ['Confianza', Math.round(100 * parseFloat(b.confianza || 0)) + ' %'],
    ['Lente', b.lente || 'rectilinea'],
  ];
  if (b.pose) {
    datos.push(['Pose propuesta', 'x ' + b.pose.x + ' · z ' + b.pose.z
      + ' · rumbo ' + b.pose.rumbo + '° · pitch ' + b.pose.pitch + '°']);
  }
  datos.forEach(([k, v]) => {
    const dt = document.createElement('dt');
    dt.textContent = k;
    const dd = document.createElement('dd');
    dd.textContent = v;
    met.appendChild(dt);
    met.appendChild(dd);
  });
  card.appendChild(met);

  if (b.mensaje) {
    const p = document.createElement('p');
    p.className = 'p3d-auto__motivo text-xs';
    p.textContent = b.mensaje;
    card.appendChild(p);
  }

  const acc = document.createElement('div');
  acc.className = 'p3d-auto__acciones';
  const bAplicar = document.createElement('button');
  bAplicar.type = 'button';
  bAplicar.className = 'button button--sm text-white bg-theme-1 shadow-md';
  bAplicar.textContent = 'Aplicar';
  bAplicar.onclick = () => UI.autoAplicar(b.id);
  const bMan = document.createElement('button');
  bMan.type = 'button';
  bMan.className = 'button button--sm text-white bg-theme-2 shadow-md';
  bMan.textContent = 'Ajustar a mano';
  bMan.onclick = () => UI.abrirCalibracion(b.camara_id);
  const bDesc = document.createElement('button');
  bDesc.type = 'button';
  bDesc.className = 'button button--sm text-white bg-theme-6 shadow-md';
  bDesc.textContent = 'Descartar';
  bDesc.onclick = () => UI.autoDescartar(b.id);
  acc.appendChild(bAplicar);
  acc.appendChild(bMan);
  acc.appendChild(bDesc);
  card.appendChild(acc);
  return card;
}

function autoPintar(d) {
  Auto.datos = d;
  const lista = autoEl('plano3dAutoLista');
  const estado = autoEl('plano3dAutoEstado');
  const cancelar = autoEl('plano3dAutoCancelar');
  const modo = autoEl('plano3dAutoModo');
  if (modo && d.ajustes && d.ajustes.modo && document.activeElement !== modo) {
    modo.value = d.ajustes.modo;
  }
  if (cancelar) cancelar.classList.toggle('hidden', !d.vivo);
  if (estado) {
    if (!d.disponible) {
      estado.textContent = 'Falta aplicar la migración 2026-12-10-plano3d-autocalib.sql.';
    } else if (d.vivo) {
      estado.textContent = (d.mensaje || 'Analizando…') + ' Modo: ' + autoModoTexto((d.ajustes || {}).modo) + '.';
    } else {
      const nb = (d.borradores || []).length;
      estado.textContent = nb
        ? nb + ' cámara(s) con propuesta pendiente. Modo: ' + autoModoTexto((d.ajustes || {}).modo) + '.'
        : 'Sin propuestas pendientes. Modo: ' + autoModoTexto((d.ajustes || {}).modo) + '.';
    }
  }
  if (!lista) return;
  lista.innerHTML = '';
  const cams = d.camaras || [];
  if (d.vivo && cams.length) {
    const prog = document.createElement('ul');
    prog.className = 'p3d-auto__progreso';
    cams.forEach((c) => {
      const li = document.createElement('li');
      li.textContent = 'Cámara ' + c.id + ': ' + (c.paso || '') + (c.mensaje ? ' — ' + c.mensaje : '');
      prog.appendChild(li);
    });
    lista.appendChild(prog);
  }
  (d.borradores || []).forEach((b) => lista.appendChild(autoTarjeta(b)));
  (d.aplicadas || []).slice(0, 4).forEach((b) => {
    const card = document.createElement('article');
    card.className = 'p3d-auto__card p3d-auto__card--aplicada';
    const h = document.createElement('h3');
    h.className = 'p3d-auto__titulo';
    h.textContent = 'Cámara ' + b.camara_id + ' · aplicada (' + b.estado + ')';
    const p = document.createElement('p');
    p.className = 'text-xs';
    p.textContent = 'Residuo ' + parseFloat(b.residuo_px || 0).toFixed(1) + ' px · confianza '
      + Math.round(100 * parseFloat(b.confianza || 0)) + '%';
    const bRev = document.createElement('button');
    bRev.type = 'button';
    bRev.className = 'button button--sm text-white bg-theme-6 shadow-md';
    bRev.textContent = 'Revertir';
    bRev.onclick = () => UI.autoRevertir(b.camara_id);
    card.appendChild(h);
    card.appendChild(p);
    card.appendChild(bRev);
    lista.appendChild(card);
  });
}

async function autoPedir() {
  const r = await fetch(LINEAS_AJAX + '?a=autocalib_estado', { cache: 'no-store', credentials: 'same-origin' });
  return r.json();
}

async function autoRefrescar() {
  try {
    const d = await autoPedir();
    if (d && d.ok) {
      autoPintar(d);
      if (Auto.abierto && d.vivo) autoProgramar();
      if (!d.vivo && Auto.sondeo) { Auto.sondeo = 0; }
    }
  } catch (e) {
    const estado = autoEl('plano3dAutoEstado');
    if (estado) estado.textContent = 'No se pudo consultar el estado: ' + e.message;
  }
}

function autoProgramar() {
  clearTimeout(Auto.timer);
  Auto.timer = setTimeout(autoRefrescar, 2500);
}

UI.toggleAuto = async function () {
  const panel = autoEl('plano3dAuto');
  const btn = autoEl('plano3dAutoBtn');
  Auto.abierto = !Auto.abierto;
  if (panel) panel.classList.toggle('hidden', !Auto.abierto);
  if (btn) btn.setAttribute('aria-expanded', Auto.abierto ? 'true' : 'false');
  if (Auto.abierto) await autoRefrescar();
};

UI.autoLanzar = async function () {
  const btn = autoEl('plano3dAutoBtn');
  const estado = autoEl('plano3dAutoEstado');
  if (estado) estado.textContent = 'Lanzando la autoubicación…';
  try {
    const r = await fetch(LINEAS_AJAX + '?a=autocalib_lanzar', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ camaras: [] }),
    });
    const d = await r.json();
    if (!d.ok) {
      if (estado) estado.textContent = d.error || 'No se pudo lanzar.';
      return;
    }
    if (estado) estado.textContent = 'Autoubicando ' + (d.camaras || []).length + ' cámara(s)…';
    autoProgramar();
  } catch (e) {
    if (estado) estado.textContent = 'Error de red: ' + e.message;
  }
};

UI.autoCancelar = async function () {
  try {
    await fetch(LINEAS_AJAX + '?a=autocalib_cancelar', { method: 'POST', credentials: 'same-origin' });
    const estado = autoEl('plano3dAutoEstado');
    if (estado) estado.textContent = 'Cancelación solicitada…';
  } catch (e) { /* noop */ }
};

UI.autoAplicar = async function (bid) {
  const estado = autoEl('plano3dAutoEstado');
  if (estado) estado.textContent = 'Aplicando el borrador #' + bid + '…';
  try {
    const r = await fetch(LINEAS_AJAX + '?a=autocalib_aplicar', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ borrador_id: bid }),
    });
    const d = await r.json();
    if (d && d.ok) {
      aplicarDatosLineas(d);
      Lineas3D.cargado = true;
      if (visor) { visor.fijarLineas(lineasParaVisor(d)); visor.mostrarLineas(true); }
      if (estado) estado.textContent = 'Aplicado. ' + (d.recalculadas || 0) + ' línea(s) recalculadas.';
      await autoRefrescar();
    } else if (estado) {
      estado.textContent = (d && d.error) || 'No se pudo aplicar.';
    }
  } catch (e) {
    if (estado) estado.textContent = 'Error de red: ' + e.message;
  }
};

UI.autoDescartar = async function (bid) {
  try {
    const r = await fetch(LINEAS_AJAX + '?a=autocalib_descartar', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ borrador_id: bid }),
    });
    const d = await r.json();
    if (d && d.ok) {
      const datos = Object.assign({}, Auto.datos || {}, { borradores: d.borradores || [] });
      autoPintar(datos);
    }
  } catch (e) { /* noop */ }
};

UI.autoRevertir = async function (cid) {
  if (!confirm('¿Volver a la calibración anterior de la cámara ' + cid + '?')) return;
  try {
    const r = await fetch(LINEAS_AJAX + '?a=autocalib_revertir', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ camara: cid }),
    });
    const d = await r.json();
    if (d && d.ok) {
      aplicarDatosLineas(d);
      if (visor) { visor.fijarLineas(lineasParaVisor(d)); visor.mostrarLineas(true); }
      await autoRefrescar();
    } else {
      alert((d && d.error) || 'No se pudo revertir.');
    }
  } catch (e) {
    alert('Error de red: ' + e.message);
  }
};

UI.autoCambiarModo = async function (modo) {
  try {
    const r = await fetch(LINEAS_AJAX + '?a=autocalib_ajustes', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ modo: modo }),
    });
    const d = await r.json();
    const estado = autoEl('plano3dAutoEstado');
    if (estado && d && d.ok) estado.textContent = 'Modo de aplicación: ' + autoModoTexto(modo) + '.';
  } catch (e) { /* noop */ }
};

// Arranque.
document.addEventListener('DOMContentLoaded', async () => {
  document.querySelectorAll('[data-vista-plano]').forEach((a) => {
    a.addEventListener('click', (e) => {
      e.preventDefault();
      mostrarVista(a.dataset.vistaPlano);
      const url = new URL(location.href);
      if (a.dataset.vistaPlano === '2d') url.searchParams.set('vista', '2d');
      else url.searchParams.delete('vista');
      history.replaceState(null, '', url.toString());
    });
  });
  try {
    const d = await pedirEstado();
    maqueta = d.maqueta || null;
    if (maqueta) {
      document.getElementById('plano3dJson').value = JSON.stringify(maqueta, null, 2);
      traPoblarPlantas();
    }
    if (VISTA_INICIAL === '3d') {
      mostrarVista('3d');
    }
    if (d.estado && d.estado.estado === 'generando') {
      document.getElementById('plano3dProgresoWrap').classList.remove('hidden');
      sondear();
    }
  } catch (e) {
    console.error(e);
  }
});

/* ================= Trayectos (senderos en metros) ================= */
const TRAYECTOS_AJAX = 'pages/config/plano3d/trayectos_ajax.php';
const Tra = { cargado: false, activo: false, datos: null, editando: false };

function traFetch(accion, body) {
  const opts = { cache: 'no-store', credentials: 'same-origin' };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  return fetch(TRAYECTOS_AJAX + '?a=' + encodeURIComponent(accion), opts).then((r) => r.json());
}

function traPoblarPlantas() {
  const sel = document.getElementById('plano3dTrayPlanta');
  if (!sel) return;
  const actual = sel.value;
  sel.innerHTML = '';
  ((maqueta && maqueta.plantas) || []).forEach((p) => {
    const o = document.createElement('option');
    o.value = String(p.id);
    o.textContent = (p.nombre || ('Planta ' + p.id)) + ' (cota ' + p.cota + ')';
    sel.appendChild(o);
  });
  if (actual) sel.value = actual;
}

function traPlantaSel() {
  const sel = document.getElementById('plano3dTrayPlanta');
  if (!sel || sel.value === '') return null;
  return Number(sel.value);
}

function traCargar() {
  return traFetch('listar').then((d) => {
    if (!d || !d.ok) throw new Error((d && d.error) || 'no se pudo listar');
    Tra.datos = d;
    Tra.cargado = true;
    traPoblarPlantas();
    if (visor) {
      visor.fijarTrayectos(d.senderos || [], d.nodos || []);
      visor.mostrarTrayectos(Tra.activo || Tra.editando);
    }
    traPintarLista();
    traCobertura();
    return d;
  });
}

function traPintarLista() {
  const cont = document.getElementById('plano3dTrayLista');
  if (!cont) return;
  cont.innerHTML = '';
  const d = Tra.datos;
  if (!d || !d.ok) { cont.textContent = 'Sin datos de trayectos.'; return; }
  if (!d.tiene_maqueta) {
    const p = document.createElement('p');
    p.className = 'text-gray-500 dark:text-gray-600';
    p.textContent = 'Este local no tiene maqueta 3D: los trayectos solo se pueden ver/editar en 2D.';
    cont.appendChild(p);
    return;
  }
  if (!(d.senderos || []).length) {
    const p = document.createElement('p');
    p.className = 'text-gray-500 dark:text-gray-600';
    p.textContent = 'No hay trayectos dibujados. Usa «✏️ Dibujar trayecto».';
    cont.appendChild(p);
    return;
  }
  (d.senderos || []).forEach((s) => {
    const row = document.createElement('div');
    row.className = 'flex items-center gap-1 flex-wrap border-b py-1';
    row.style.borderColor = 'rgba(148,163,184,.2)';
    const nom = document.createElement('span');
    nom.className = 'mr-auto';
    const long = (s.puntos_m || []).length;
    nom.textContent = '#' + s.id + ' ' + (s.nombre || (s.nodo_a + ' → ' + s.nodo_b))
      + ' · ' + long + ' pts';
    row.appendChild(nom);
    const bPts = document.createElement('button');
    bPts.type = 'button';
    bPts.className = 'button button--sm text-white bg-theme-1';
    bPts.textContent = '✏️';
    bPts.title = 'Editar puntos intermedios';
    bPts.onclick = () => UI.editarPuntoSendero(s.id);
    const bAdd = document.createElement('button');
    bAdd.type = 'button';
    bAdd.className = 'button button--sm text-white bg-theme-2';
    bAdd.textContent = '＋';
    bAdd.title = 'Insertar un punto intermedio';
    bAdd.onclick = () => UI.insertarPuntoSendero(s.id);
    const bInv = document.createElement('button');
    bInv.type = 'button';
    bInv.className = 'button button--sm text-white bg-theme-2';
    bInv.textContent = '⇄';
    bInv.title = 'Invertir el sentido';
    bInv.onclick = () => traFetch('invertir', { id: s.id }).then(traCargar).catch(() => {});
    const bDel = document.createElement('button');
    bDel.type = 'button';
    bDel.className = 'button button--sm text-white bg-theme-6';
    bDel.textContent = '🗑';
    bDel.title = 'Borrar el trayecto';
    bDel.onclick = () => {
      if (!confirm('¿Borrar el trayecto #' + s.id + '?')) return;
      traFetch('borrar', { id: s.id }).then(traCargar).catch(() => {});
    };
    row.appendChild(bPts);
    row.appendChild(bAdd);
    row.appendChild(bInv);
    row.appendChild(bDel);
    cont.appendChild(row);
  });
}

function traCobertura() {
  const el = document.getElementById('plano3dCobertura');
  if (!el) return;
  traFetch('cobertura').then((d) => {
    if (!d || !d.ok) return;
    const sin = (d.sin_camino || []).length;
    const aisl = (d.aislados || []).length;
    el.textContent = (!sin && !aisl)
      ? 'Cobertura: todos los nodos están conectados.'
      : 'Cobertura: ' + sin + ' par(es) sin camino · ' + aisl + ' nodo(s) aislado(s).';
  }).catch(() => {});
}

function traEstado(msg) {
  const el = document.getElementById('plano3dTrayEstado');
  if (el) el.textContent = msg || '';
}

function traPayload(s, puntos) {
  return {
    id: s.id,
    origen_tipo: s.origen_tipo, origen_id: s.origen_id,
    destino_tipo: s.destino_tipo, destino_id: s.destino_id,
    estilo: s.estilo, nombre: s.nombre,
    puntos: (puntos || []).map((p) => ({
      x: p.x, z: p.z,
      planta_id: (p.planta_id !== undefined && p.planta_id !== null) ? p.planta_id : null,
    })),
  };
}

function traNodoDe(key) {
  return ((Tra.datos && Tra.datos.nodos) || []).find((n) => String(n.key) === String(key)) || null;
}

function traIniciarEditor(pid) {
  if (!visor) return;
  Tra.editando = true;
  visor.mostrarTrayectos(true);
  visor.iniciarEditorTrayectos(pid, {
    onNodo: (k) => { if (typeof rfToast === 'function') rfToast('Nodo: ' + k, 'ok'); },
    onCrear: (a, b) => {
      const [ta, ia] = String(a).split(':');
      const [tb, ib] = String(b).split(':');
      traFetch('guardar', {
        origen_tipo: ta, origen_id: Number(ia),
        destino_tipo: tb, destino_id: Number(ib),
        estilo: 'recto', nombre: '', puntos: [],
      }).then((d) => {
        if (d && d.ok) {
          if (typeof rfToast === 'function') rfToast('Trayecto creado', 'ok');
          traCargar().then(() => traIniciarEditor(pid));
        } else if (typeof rfToast === 'function') {
          rfToast((d && d.error) || 'No se pudo crear', 'err');
        }
      }).catch(() => {});
    },
  });
  const btn = document.getElementById('plano3dTraySalir');
  if (btn) btn.classList.remove('hidden');
}

UI.toggleTrayectos = async function () {
  if (typeof mostrarVista === 'function') mostrarVista('3d');
  if (!visor) { if (typeof montarVisor === 'function') montarVisor(); }
  if (!visor) { traEstado('Este local no tiene maqueta 3D; los trayectos solo se ven en 2D.'); return; }
  Tra.activo = !Tra.activo;
  const btn = document.getElementById('plano3dTrayBarraBtn');
  if (btn) {
    btn.textContent = Tra.activo ? '🛤️ Ocultar' : '🛤️ Trayectos';
    btn.setAttribute('aria-pressed', Tra.activo ? 'true' : 'false');
  }
  if (Tra.activo && !Tra.cargado) {
    try { await traCargar(); } catch (e) { traEstado('No se pudieron cargar los trayectos: ' + e.message); }
  }
  if (visor) visor.mostrarTrayectos(Tra.activo || Tra.editando);
  if (Tra.activo) {
    const n = ((Tra.datos && Tra.datos.senderos) || []).length;
    const nodos = ((Tra.datos && Tra.datos.nodos) || []).length;
    traEstado(n
      ? (n + ' trayecto(s) · ' + nodos + ' nodo(s).')
      : ('0 trayectos dibujados · ' + nodos + ' nodo(s) visibles. Pulsa «✏️ Dibujar trayecto» y haz clic en dos nodos.'));
  } else {
    traEstado('');
    UI.salirEdicionTrayectos();
  }
};

UI.editarTrayectos = function () {
  if (typeof mostrarVista === 'function') mostrarVista('3d');
  if (!visor) { if (typeof montarVisor === 'function') montarVisor(); }
  if (!visor) { traEstado('Este local no tiene maqueta 3D; no se pueden dibujar trayectos.'); return; }
  const pid = traPlantaSel() !== null ? traPlantaSel() : (((maqueta && maqueta.plantas) || [])[0] || {}).id;
  if (pid === undefined || pid === null) { alert('Este local no tiene maqueta 3D.'); return; }
  Tra.activo = true;
  const iniciar = () => {
    traIniciarEditor(pid);
    traEstado('Modo dibujo: haz clic en un nodo y luego en otro para crear el trayecto.');
    const b = document.getElementById('plano3dTrayBarraBtn');
    if (b) { b.textContent = '🛤️ Ocultar'; b.setAttribute('aria-pressed', 'true'); }
  };
  if (!Tra.cargado) {
    traCargar().then(iniciar).catch((e) => traEstado('No se pudieron cargar los trayectos: ' + e.message));
  } else {
    iniciar();
  }
};

UI.salirEdicionTrayectos = function () {
  Tra.editando = false;
  if (visor) { visor.finalizarEditorTrayectos(); visor.finalizarPuntosTrayecto(); }
  const btn = document.getElementById('plano3dTraySalir');
  if (btn) btn.classList.add('hidden');
};

UI.editarPuntoSendero = function (id) {
  if (!Tra.cargado) { traCargar().then(() => UI.editarPuntoSendero(id)); return; }
  const s = ((Tra.datos && Tra.datos.senderos) || []).find((x) => String(x.id) === String(id));
  if (!s || !visor) return;
  Tra.editando = true;
  visor.mostrarTrayectos(true);
  visor.editarPuntosTrayecto(id, {
    onMover: (sid, idx, x, z) => {
      const ss = ((Tra.datos && Tra.datos.senderos) || []).find((y) => String(y.id) === String(sid));
      if (!ss) return;
      const pts = (ss.puntos_m || []).map((p) => ({ ...p }));
      if (!pts[idx]) return;
      pts[idx].x = +x.toFixed(3);
      pts[idx].z = +z.toFixed(3);
      traFetch('guardar', traPayload(ss, pts)).then(() => traCargar()).catch(() => {});
    },
    onBorrarPunto: (sid, idx) => {
      const ss = ((Tra.datos && Tra.datos.senderos) || []).find((y) => String(y.id) === String(sid));
      if (!ss) return;
      const pts = (ss.puntos_m || []).filter((_, i) => i !== idx);
      traFetch('guardar', traPayload(ss, pts)).then(() => { UI.editarPuntoSendero(sid); }).catch(() => {});
    },
  });
};

UI.insertarPuntoSendero = function (id) {
  if (!Tra.cargado) { traCargar().then(() => UI.insertarPuntoSendero(id)); return; }
  const s = ((Tra.datos && Tra.datos.senderos) || []).find((x) => String(x.id) === String(id));
  if (!s) return;
  const a = traNodoDe(s.nodo_a);
  const pts = (s.puntos_m || []).map((p) => ({ ...p }));
  const ref = pts[0] || (a ? { x: a.x, z: a.z, planta_id: a.planta_id } : null);
  const destino = traNodoDe(s.nodo_b);
  if (!ref) return;
  const otro = pts[0] ? (pts[1] || (destino ? { x: destino.x, z: destino.z, planta_id: destino.planta_id } : pts[0])) : (destino || ref);
  const nuevo = {
    x: +(((a ? a.x : ref.x) + (otro.x)) / 2).toFixed(3),
    z: +(((a ? a.z : ref.z) + (otro.z)) / 2).toFixed(3),
    planta_id: ref.planta_id !== undefined ? ref.planta_id : null,
  };
  pts.unshift(nuevo);
  traFetch('guardar', traPayload(s, pts)).then(() => traCargar()).catch(() => {});
};

UI.migrarPreview = async function () {
  const el = document.getElementById('plano3dMigrarMsg');
  try {
    const d = await traFetch('migrar_preview');
    if (!d.ok) { if (el) el.textContent = d.error || 'No se pudo previsualizar.'; return; }
    let txt = d.total + ' senderos · ' + d.migrables + ' migrables';
    if ((d.avisos || []).length) txt += ' · ' + d.avisos.length + ' aviso(s): ' + d.avisos.slice(0, 3).join(' / ');
    if (el) el.textContent = txt;
  } catch (e) { if (el) el.textContent = 'Error: ' + e.message; }
};

UI.migrarAplicar = async function () {
  const el = document.getElementById('plano3dMigrarMsg');
  try {
    const d = await traFetch('migrar_aplicar', {});
    if (el) el.textContent = d.ok ? ('Migrados ' + d.senderos + ' senderos (' + d.puntos + ' puntos).') : (d.error || 'Error');
    if (d.ok) { await traCargar(); }
  } catch (e) { if (el) el.textContent = 'Error: ' + e.message; }
};

UI.migrarBorrar = async function () {
  const el = document.getElementById('plano3dMigrarMsg');
  if (!confirm('¿Deshacer la migración de los trayectos migrados? El dibujo 2D NO se pierde.')) return;
  try {
    const d = await traFetch('migrar_borrar', {});
    if (el) el.textContent = d.ok ? ('Deshechos ' + d.senderos + ' senderos migrados.') : (d.error || 'Error');
    if (d.ok) await traCargar();
  } catch (e) { if (el) el.textContent = 'Error: ' + e.message; }
};
</script>
