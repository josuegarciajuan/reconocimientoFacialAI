<?php

/* 
 * Cámaras en directo (REFACTOR Fase 4c + live MJPEG).
 * - Rejilla: snapshots `fotos_camara/<id>.jpg` (LIGEROS: 640px JPEG, dofoto.py)
 *   refrescados en segundo plano con caché de 15s. Antes eran PNG a resolución
 *   completa (varios MB) y se re-descargaban enteros cada 15s -> la rejilla
 *   tardaba muchísimo. Ahora el cliente solo pide la imagen cuando cambia su
 *   mtime (estado_ajax.php), así que entre refrescos no viaja ni un byte.
 * - Escritura atómica en dofoto.py + flock por cámara (evita duplicar procesos).
 * - Vista (clic en tarjeta): modal Midone con streaming local RTSP->MJPEG
 *   vía live/mjpeg-stream.js y proxy Apache /reconocimientoFacial/live,
 *   en lugar del iframe de ipcamlive.com (alias sin configurar -> no cargaba).
 * - Enlaces antiguos (?page=camaras&id=X): abren automáticamente el modal.
 */

require_once __DIR__ . "/../../../libs/db.php";
require_once __DIR__ . "/../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../libs/camara_perfil.php";
require_once __DIR__ . "/../../../libs/snapshots.php";

$local_id = (int)($_SESSION["local_id"] ?? 0);
$camaras = DB::select("SELECT * FROM camaras WHERE local_id = ? AND sistema = 0 AND encendida = 1 ORDER BY orden ASC, descripcion ASC", [$local_id]);

/**
 * Token HMAC de corta validez para el stream MJPEG de una cámara
 * (valida el servicio rf-live). Misma fórmula, secreto y ventana de
 * 5 minutos que el token original; la única diferencia es que ahora se
 * firma por cámara, para que el modal de cada tarjeta pueda autenticar
 * su propio stream aunque la página se cargue sin ?id=.
 */
function token_live_camara(int $camara_id): string
{
    $secret = getenv("RF_LIVE_TOKEN");
    if ($secret === false || $secret === "") {
        return "";
    }
    $ventana = (int)floor(time() / 300);
    return hash_hmac("sha256", "live:" . $camara_id . ":" . $ventana, $secret);
}

/* Token para el auto-apertura del modal por enlaces antiguos (?id=X). */
$live_token = token_live_camara((int)($_GET["id"] ?? 0));

/**
 * Estado del bridge `camaraip` para una cámara concreta (opcional).
 *
 * Solo se activa si RF_CAMERA_STATUS_URL está definido (instancia `ojos`).
 * Las cámaras RTSP de laboral no tienen ese endpoint y conservan el badge
 * "EN VIVO" de siempre. Devuelve null si no se puede consultar.
 */
function camara_bridge_estado(string $url_conexion): ?array
{
    $base = getenv("RF_CAMERA_STATUS_URL");
    if ($base === false || $base === "") {
        return null;
    }
    $query = parse_url($url_conexion, PHP_URL_QUERY);
    if (!is_string($query) || $query === "") {
        return null;
    }
    parse_str($query, $params);
    $camara = (string)($params["camera"] ?? "");
    if ($camara === "") {
        return null;
    }
    $ctx = stream_context_create(["http" => ["timeout" => 0.8]]);
    $raw = @file_get_contents(rtrim($base, "?&") . "?camera=" . urlencode($camara), false, $ctx);
    if ($raw === false) {
        return null;
    }
    $data = json_decode($raw, true);
    return is_array($data) ? $data : null;
}

/**
 * Normaliza a UTF-8 el texto que viene de la BD (la conexión PDO usa
 * latin1): sin esto, json_encode() falla con bytes latin1 y el onclick
 * del modal saldría vacío. ASCII puro pasa intacto.
 */
function rf_utf8_normalizar(string $s): string
{
    if (mb_check_encoding($s, "UTF-8")) {
        return $s;
    }
    return mb_convert_encoding($s, "UTF-8", "ISO-8859-1");
}

/* Placeholder SVG oscuro (proporción 16:10) para snapshots aún no generados. */
$ph_uri = "data:image/svg+xml;base64," . base64_encode(
    "<svg xmlns='http://www.w3.org/2000/svg' width='640' height='400'>"
    . "<rect width='640' height='400' fill='#161219'/>"
    . "</svg>"
);
?>

<div class="intro-y flex flex-col sm:flex-row items-center mt-8">
    <h2 class="text-lg font-medium mr-auto"><?= rf_term_html("nav-camaras"); ?></h2>
    <div class="w-full sm:w-auto flex mt-4 sm:mt-0"></div>
</div>

<?php if (empty($camaras)): ?>
    <div class="empty-state box mt-5">
        <span class="empty-state__icon" aria-hidden="true">
            <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M16 16v1a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h2m5.66 0H14a2 2 0 0 1 2 2v3.34l1 1L23 7v10"></path>
                <line x1="1" y1="1" x2="23" y2="23"></line>
            </svg>
        </span>
        <span class="empty-state__title">Ninguna cámara en directo</span>
        <span class="empty-state__hint">Activa y enciende una cámara desde la configuración: sus snapshots aparecerán aquí automáticamente.</span>
    </div>
<?php else: ?>
<div class="cam-grid mt-5" id="cam-grid">
    <?php foreach ($camaras as $c):
        $camara_id = (int)$c["id"];
        $descripcion = camara_label(rf_utf8_normalizar((string)($c["descripcion"] ?? "Cámara " . $camara_id)));
        $url_conexion = (string)($c["url_conexion"] ?? "");
        $estado_bridge = camara_bridge_estado($url_conexion);
        $perfil_cam = rf_camara_perfil_resumen($url_conexion);

        snapshot_refrescar($camara_id, $url_conexion);
        $snap = snapshot_info($camara_id);
        $existe = $snap["existe"];
        $ts = $snap["mtime"];

        $snapshot_base = $snap["url"];
        $snapshot_uri = $snapshot_base . "?v=" . $ts;

        $stream_url = "../live?id=" . $camara_id;
        $token = token_live_camara($camara_id);
        if ($token !== "") {
            $stream_url .= "&token=" . urlencode($token);
        }

        /* Argumentos JS del modal: [id, stream, snapshot, título] */
        $js_args = json_encode(
            [$camara_id, $stream_url, $snapshot_uri, $descripcion],
            JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT
        );
        $alt = "Snapshot de " . $descripcion;
    ?>
    <button type="button" class="cam-card box text-left w-full"
            draggable="true"
            data-camara-id="<?= $camara_id; ?>"
            aria-label="Cámara en directo: <?= htmlspecialchars($descripcion, ENT_QUOTES); ?>"
            onclick="rfCamModal(...<?= htmlspecialchars($js_args, ENT_QUOTES); ?>)">
        <span class="cam-card__media block" data-snap-existe="<?= $existe ? "1" : "0"; ?>">
            <?php if (!$existe): ?>
            <span class="cam-card__placeholder absolute inset-0 flex items-center justify-center empty-state__hint">Cargando…</span>
            <?php endif; ?>
            <img class="cam-card__img" data-snapshot="<?= $snapshot_base; ?>"
                 data-v="<?= $ts; ?>"
                 src="<?= $existe ? $snapshot_uri : $ph_uri; ?>"
                 data-ph-uri="<?= $ph_uri; ?>"
                 draggable="false" decoding="async"
                 alt="<?= htmlspecialchars($alt, ENT_QUOTES); ?>">
            <?php
                $offline = is_array($estado_bridge) && array_key_exists("device_online", $estado_bridge)
                    && !$estado_bridge["device_online"];
            ?>
            <span class="cam-card__status<?= $offline ? " cam-card__status--offline" : ""; ?>"><span class="live-dot" aria-hidden="true"></span> <?= $offline ? "OFFLINE" : "EN VIVO"; ?></span>
        </span>
        <span class="cam-card__body">
            <span class="cam-card__grip" aria-hidden="true" title="Arrastra para reordenar">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="9" cy="6" r="1"></circle><circle cx="15" cy="6" r="1"></circle>
                    <circle cx="9" cy="12" r="1"></circle><circle cx="15" cy="12" r="1"></circle>
                    <circle cx="9" cy="18" r="1"></circle><circle cx="15" cy="18" r="1"></circle>
                </svg>
            </span>
            <span class="cam-card__name"><?= htmlspecialchars($descripcion, ENT_QUOTES); ?></span>
            <?php if (is_array($perfil_cam)): ?>
            <?php
                $perfil_fps_txt = (int)$perfil_cam["fps"] . " fps obj.";
                if ($perfil_cam["measured_fps"] !== null && (float)$perfil_cam["measured_fps"] > 0) {
                    $perfil_fps_txt .= " · "
                        . number_format((float)$perfil_cam["measured_fps"], 1) . " med.";
                }
                if (!empty($perfil_cam["rotation"])) {
                    $perfil_fps_txt .= " · rot " . (int)$perfil_cam["rotation"] . "°";
                }
            ?>
            <span class="cam-card__profile text-xs text-gray-500 dark:text-gray-600">
                <?= htmlspecialchars(
                    trim(($perfil_cam["model"] !== "" ? $perfil_cam["model"] : "camaraESP")
                        . " · " . $perfil_cam["width"] . "x" . $perfil_cam["height"]
                        . " · " . $perfil_fps_txt),
                    ENT_QUOTES
                ); ?>
            </span>
            <?php endif; ?>
            <span class="cam-card__cta">Ver
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M5 12h14"></path><path d="m12 5 7 7-7 7"></path>
                </svg>
            </span>
        </span>
    </button>
    <?php endforeach; ?>
</div>

<script>
    /* Placeholder "Cargando…": visible mientras el snapshot aún no existe.
       Se oculta cuando llega la imagen real. Si tras varios intentos el
       snapshot sigue sin aparecer, el estado deja de ser "Cargando…" y pasa a
       "Sin señal" para no dejar tarjetas con fondo negro indefinidamente. */
    $(function () {
        function marcarSinSenal(media, ph) {
            if (!media || media.getAttribute("data-snap-existe") === "1") { return; }
            if (ph) {
                ph.style.display = "flex";
                ph.textContent = "Sin señal";
                ph.classList.add("cam-card__placeholder--error");
            }
            var status = media.querySelector(".cam-card__status");
            if (status) {
                status.classList.add("cam-card__status--offline");
                status.innerHTML = '<span class="live-dot" aria-hidden="true"></span> SIN SEÑAL';
            }
        }

        document.querySelectorAll(".cam-card__media .cam-card__img[data-snapshot]").forEach(function (img) {
            var media = img.closest(".cam-card__media");
            var ph = media ? media.querySelector(".cam-card__placeholder") : null;
            var phUri = img.getAttribute("data-ph-uri") || "";
            if (!ph && !phUri) {
                return;
            }
            img.addEventListener("load", function () {
                if (ph && img.src !== phUri) {
                    ph.style.display = "none";
                }
            });
            img.addEventListener("error", function () {
                if (phUri) {
                    img.src = phUri;
                }
                if (ph) {
                    ph.style.display = "flex";
                }
            });
        });

        /* Si a los ~20s la tarjeta sigue sin snapshot real, mostrar "Sin señal". */
        setTimeout(function () {
            document.querySelectorAll(".cam-card__media[data-snap-existe='0']").forEach(function (media) {
                if (media.getAttribute("data-snap-existe") !== "0") { return; }
                var ph = media.querySelector(".cam-card__placeholder");
                if (ph && ph.style.display !== "none") {
                    marcarSinSenal(media, ph);
                }
            });
        }, 20000);
    });
</script>

<script>
    /* Reordenar la rejilla arrastrando y soltando (HTML5 drag & drop).
       Al soltar, se persiste el orden en camaras.orden vía orden_ajax.php.
       Un clic simple sigue abriendo el modal (el click no se dispara tras un drag real). */
    $(function () {
        var grid = document.getElementById("cam-grid");
        if (!grid) {
            return;
        }
        var arrastrada = null;

        function tarjetas() {
            return Array.prototype.slice.call(grid.querySelectorAll(".cam-card[data-camara-id]"));
        }

        /* Devuelve la tarjeta ANTES de la cual hay que insertar la arrastrada,
           según la posición vertical del cursor; null = insertar al final. */
        function tarjetaInsertar(y) {
            var objetivo = null;
            var mejor = Number.NEGATIVE_INFINITY;
            tarjetas().forEach(function (card) {
                if (card === arrastrada) {
                    return;
                }
                var box = card.getBoundingClientRect();
                var off = y - box.top - box.height / 2;
                if (off < 0 && off > mejor) {
                    mejor = off;
                    objetivo = card;
                }
            });
            return objetivo;
        }

        function marcarInsercion(y) {
            tarjetas().forEach(function (c) { c.classList.remove("is-drop-before"); });
            grid.classList.remove("is-drop-end");
            var objetivo = tarjetaInsertar(y);
            if (objetivo) {
                objetivo.classList.add("is-drop-before");
            } else {
                grid.classList.add("is-drop-end");
            }
        }

        function limpiarIndicadores() {
            tarjetas().forEach(function (c) { c.classList.remove("is-drop-before"); });
            grid.classList.remove("is-drop-end");
        }

        function persistir() {
            var ids = tarjetas().map(function (c) { return c.getAttribute("data-camara-id"); });
            $.post("pages/camaras/orden_ajax.php", { ids: ids.join(",") }, "json")
                .done(function (r) {
                    if (r && r.ok && typeof window.rfToast === "function") {
                        window.rfToast("Orden de cámaras guardado", "ok");
                    }
                })
                .fail(function () {
                    if (typeof window.rfToast === "function") {
                        window.rfToast("No se pudo guardar el orden", "error");
                    }
                });
        }

        grid.addEventListener("dragstart", function (e) {
            var card = e.target && e.target.closest ? e.target.closest(".cam-card[data-camara-id]") : null;
            if (!card) {
                return;
            }
            arrastrada = card;
            e.dataTransfer.effectAllowed = "move";
            try { e.dataTransfer.setData("text/plain", card.getAttribute("data-camara-id")); } catch (_) {}
            window.setTimeout(function () { card.classList.add("is-dragging"); }, 0);
        });

        grid.addEventListener("dragend", function () {
            if (arrastrada) {
                arrastrada.classList.remove("is-dragging");
            }
            arrastrada = null;
            limpiarIndicadores();
        });

        grid.addEventListener("dragover", function (e) {
            if (!arrastrada) {
                return;
            }
            e.preventDefault();
            e.dataTransfer.dropEffect = "move";
            marcarInsercion(e.clientY);
        });

        grid.addEventListener("dragleave", function (e) {
            if (!arrastrada) {
                return;
            }
            /* dragleave burbujea desde los hijos: solo limpia al salir de la rejilla */
            if (e.relatedTarget && grid.contains(e.relatedTarget)) {
                return;
            }
            limpiarIndicadores();
        });

        grid.addEventListener("drop", function (e) {
            if (!arrastrada) {
                return;
            }
            e.preventDefault();
            var objetivo = tarjetaInsertar(e.clientY);
            if (objetivo) {
                grid.insertBefore(arrastrada, objetivo);
            } else {
                grid.appendChild(arrastrada);
            }
            arrastrada.classList.remove("is-dragging");
            arrastrada = null;
            limpiarIndicadores();
            persistir();
        });
    });
</script>
<?php endif; ?>

<?php if (isset($_GET["id"]) && $_GET["id"] !== ""): ?>
<?php
$detalle = DB::selectOne("SELECT * FROM camaras WHERE id = ?", [(int)$_GET["id"]]);
if ($detalle):
    $det_id = (int)$detalle["id"];
    $det_stream = "../live?id=" . $det_id;
    if ($live_token !== "") {
        $det_stream .= "&token=" . urlencode($live_token);
    }
    $det_snap = "fotos_camara/" . $det_id . ".jpg";
    $det_foto = RUTA_PROYECTO . "admin/fotos_camara/" . $det_id . ".jpg";
    if (is_file($det_foto)) {
        $det_snap .= "?v=" . (int)filemtime($det_foto);
    }
    $det_titulo = camara_label(rf_utf8_normalizar((string)($detalle["descripcion"] ?? "Cámara")));
    $det_args = json_encode(
        [$det_id, $det_stream, $det_snap, $det_titulo],
        JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT
    );
?>
<script>
    /* Enlaces antiguos (?page=camaras&id=X): abrir el modal al cargar. */
    $(function () {
        if (typeof window.rfCamModal === "function") {
            window.rfCamModal(...<?= $det_args; ?>);
        }
    });
</script>
<?php endif; ?>
<?php endif; ?>
