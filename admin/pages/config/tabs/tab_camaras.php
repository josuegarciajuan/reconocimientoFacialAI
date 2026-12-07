<?php
/* La Forja · Tab Cámaras (sabor: Forjar).
 * Sub-acciones: Forjar (crear) / Editar (datos + parámetros de análisis) /
 * Templar (calibrador guiado) — resueltas en $sub.
 *
 * 2026-08-20:
 *  - Submenú de 3 pasos; "Templar" pasa a ser el calibrador guiado.
 *  - Form "Editar" reorganizado por dominios (movimiento/rendimiento/almacenamiento)
 *    con botón ↺ por campo (restaurar a fábrica) y badges de recomendación del probe.
 *  - Vista "Templar": calibrador con stream anotado en vivo + rituales + restaurar.
 *
 * Variables disponibles: $camaras, $camara_sel, $cfg, $puerta_sel, $salida_sel,
 * $encendida_sel y la función rf_cfg_select_rango() (edit.php).
 */
require_once __DIR__ . "/../../../../libs/etiquetas.php";
require_once __DIR__ . "/../../../../libs/calibracion.php";
require_once __DIR__ . "/../../../../libs/camara_perfil.php";

$calib_params = calib_parametros();
$reco_cam = $camara_sel ? calib_recomendaciones_camara((int) $camara_sel["id"]) : [];
$perfil_cam = $camara_sel ? rf_camara_perfil_resumen((string)($camara_sel["url_conexion"] ?? "")) : null;

/* Globales RF_* mostrados en "Configuración general" (fábrica = default del código). */
$globales_ui = [
    "RF_MOV_THRESHOLD"    => ["label" => "Umbral de movimiento", "factory" => "21", "desc" => "Diferencia de píxel para contar movimiento (absdiff)."],
    "RF_MOV_BLUR"         => ["label" => "Blur de movimiento", "factory" => "21", "desc" => "Kernel GaussianBlur aplicado antes del umbral."],
    "RF_MOV_DILATE"       => ["label" => "Dilate de movimiento", "factory" => "2", "desc" => "Iteraciones de dilate para unir el contorno."],
    "RF_DET_SIZE"         => ["label" => "Resolución de detección de cara", "factory" => "1280", "desc" => "det_size del detector RetinaFace sobre el frame completo."],
    "RF_MIN_SHARPNESS"    => ["label" => "Nitidez mínima de cara", "factory" => "55", "desc" => "Varianza de Laplaciano mínima para considerar la cara aprovechable."],
    "RF_SR_EMBED_MIN_FACE"=> ["label" => "Cara mínima para SR antes de embedding", "factory" => "96", "desc" => "Caras con lado mayor menor que esto se super-resuelven antes del embedding."],
    "RF_FACE_EVERY"       => ["label" => "Muestreo de caras en procesa_video", "factory" => "2", "desc" => "Analiza 1 de cada N frames en los vídeos archivados."],
    "RF_VIDEO_SEG_ANTES"  => ["label" => "Pre-roll de vídeo", "factory" => "2", "desc" => "Segundos previos al movimiento que se incluyen en el clip."],
    "RF_VIDEO_SEG_DESPUES"=> ["label" => "Post-roll de vídeo", "factory" => "2", "desc" => "Segundos posteriores al movimiento que se incluyen en el clip."],
    "RF_MATCH_THRESHOLD"  => ["label" => "Umbral de match (coseno)", "factory" => "0.30", "desc" => "Similitud mínima para considerar match (ritual E / eval TAR-FAR)."],
    "RF_MARGIN"           => ["label" => "Margen top1-top2", "factory" => "0.03", "desc" => "Separación frente al 2º candidato para no confundir identidades."],
    "RF_SECURE_THRESHOLD" => ["label" => "Umbral de match seguro", "factory" => "0.40", "desc" => "Por encima de esto el match es seguro sin margen."],
    "RF_CRUCE_AREA_MIN"   => ["label" => "Área mínima de cruce (px²)", "factory" => "800", "desc" => "Contorno mínimo (MOG2) para considerar un cruce de línea."],
    "RF_CRUCE_MIN_TRACK_FRAMES" => ["label" => "Persistencia mínima de cruce", "factory" => "3", "desc" => "Frames seguidos que debe verse el objeto antes de contar el cruce (anti-parpadeo)."],
    "RF_CRUCE_VAR_THRESHOLD" => ["label" => "Sensibilidad MOG2 de cruce", "factory" => "25", "desc" => "varThreshold del fondo: más bajo = más sensible a cambios."],
    "RF_CRUCE_SEGMENT_MARGIN" => ["label" => "Margen de los extremos de la línea (px)", "factory" => "10", "desc" => "Tolerancia en los extremos del segmento dibujado para aceptar un cruce (px del lienzo 750×562)."],
    "RF_CRUCE_STABLE_CONFIRM" => ["label" => "Lecturas para confirmar un cruce", "factory" => "2", "desc" => "Cambios de lado que deben repetirse en lecturas seguidas para contar como paso (anti-ruido)."],
    "RF_CRUCE_DEDUP_SECONDS" => ["label" => "Ventana de dedup de cruces (s)", "factory" => "2", "desc" => "Un cruce por línea dentro de esta ventana: fragmentos y reflejos del mismo paso cuentan una sola vez."],
    "RF_CRUCE_DEDUP_RADIUS" => ["label" => "Radio de dedup de cruces (px)", "factory" => "0", "desc" => "0 = sin límite de distancia (recomendado con pocos fps). Con valor, exige además cercanía entre los dos cruces."],
    "RF_CRUCE_TRACK_COOLDOWN" => ["label" => "Cooldown por track (s)", "factory" => "60", "desc" => "Tiempo mínimo para que un mismo objeto vuelva a cruzar la misma línea (evita oscilación de personas paradas)."],
];
$reco_glob = $camara_sel ? calib_recomendaciones((int) $camara_sel["id"]) : [];

/* Modo/cámara preseleccionados en Templar. */
$calib_modo = (($_GET["modo"] ?? "") === "general") ? "general" : "camara";
$calib_camara_sel = (int) ($_GET["camara"] ?? 0);

/* Estado de deriva por cámara (F3, vigilar_deriva.py 1x/día). */
$deriva_estado = calib_deriva_estado((int) ($_SESSION["local_id"] ?? 0));
$deriva_alertas_local = calib_deriva_alertas((int) ($_SESSION["local_id"] ?? 0));
?>

<!-- ---------- Submenú de la pestaña ---------- -->
<div class="forge-submenu" role="tablist" aria-label="Acciones de cámaras">
    <a role="tab" aria-selected="<?= $sub === "crear" ? "true" : "false"; ?>"
       class="forge-sub<?= $sub === "crear" ? " is-active" : ""; ?>"
       href="?page=config&tab=camaras&sub=crear" data-lore="forjar"><?= rf_term_html("forjar"); ?></a>
    <a role="tab" aria-selected="<?= $sub === "editar" ? "true" : "false"; ?>"
       class="forge-sub<?= $sub === "editar" ? " is-active" : ""; ?>"
       href="?page=config&tab=camaras&sub=editar" data-lore="editar">Editar</a>
    <a role="tab" aria-selected="<?= $sub === "calibrar" ? "true" : "false"; ?>"
       class="forge-sub<?= $sub === "calibrar" ? " is-active" : ""; ?>"
       href="?page=config&tab=camaras&sub=calibrar" data-lore="templar" data-lore-pro="pro-config-templar"><?= rf_term_html("templar"); ?></a>
</div>

<?php if ($sub === "editar"): ?>
<!-- ================= Templar · Editar cámara ================= -->
<div class="form-section" data-panel-forge="editar">
    <div class="form-section__title">
        <span class="form-section__emoji" aria-hidden="true">✏️</span>
        Editar cámara
    </div>

    <div class="form-grid">
        <div class="form-grid__full">
            <label for="camara" class="field-label">Cámara a editar</label>
            <select id="camara" name="camara" class="input border w-full" onchange="seleccionar_camara()">
                <option value="-" <?php if (!isset($_GET["camara"]) or $_GET["camara"] == "-") { echo "selected='selected'"; } ?>>Selecciona Cámara</option>
                <?php foreach ($camaras as $c): ?>
                    <option <?php if (isset($_GET["camara"]) && $_GET["camara"] == $c["id"]) { echo "selected='selected'"; } ?> value="<?= (int)$c["id"]; ?>"><?= htmlspecialchars(camara_label($c["descripcion"])); ?></option>
                <?php endforeach; ?>
            </select>
        </div>

        <?php if (is_array($perfil_cam)): ?>
        <div class="form-grid__full">
            <div class="box p-3" style="border-left:3px solid var(--mordor-oro)">
                <strong>Perfil camaraESP:</strong>
                <?= htmlspecialchars($perfil_cam["model"] ?: "cámara camaraip", ENT_QUOTES); ?>
                · <?= (int)$perfil_cam["width"]; ?>×<?= (int)$perfil_cam["height"]; ?>
                · <?= (int)$perfil_cam["fps"]; ?> fps
                · JPEG q<?= (int)$perfil_cam["jpeg_quality"]; ?>
                <?php if (!empty($perfil_cam["rotation"])): ?>
                    · rot <?= (int)$perfil_cam["rotation"]; ?>°
                <?php endif; ?>
                <?php if ($perfil_cam["measured_fps"] !== null): ?>
                    · medido <?= number_format((float)$perfil_cam["measured_fps"], 1); ?> fps
                <?php endif; ?>
                <div class="text-xs text-gray-500 dark:text-gray-600 mt-1">
                    El fps, la resolución del stream y los controles de sensor/UVC los
                    gobierna <code>camaraESP</code>. Aquí solo se editan los parámetros
                    de análisis de Ojos.
                </div>
            </div>
        </div>
        <?php endif; ?>

        <div>
            <label for="nombre" class="field-label">Descripción</label>
            <input type="text" name="nombre" id="nombre" class="input border w-full" placeholder="Descripción" value="<?= htmlspecialchars($camara_sel["descripcion"] ?? ""); ?>">
        </div>
        <div>
            <label for="url_conexion" class="field-label" data-lore="url-conexion" data-lore-pro="pro-config-url">URL de conexión</label>
            <input type="text" name="url_conexion" id="url_conexion" class="input border w-full" placeholder="url_conexion" value="<?= htmlspecialchars($camara_sel["url_conexion"] ?? ""); ?>">
        </div>
        <div>
            <label for="url_desdeserver" class="field-label">URL desde servidor</label>
            <input type="text" name="url_desdeserver" id="url_desdeserver" class="input border w-full" placeholder="url_desdeserver" value="<?= htmlspecialchars($camara_sel["url_desdeserver"] ?? ""); ?>">
        </div>

        <div>
            <span class="field-label">Tipo de acceso</span>
            <div class="flex flex-wrap gap-x-4 gap-y-2 items-center">
                <label for="entrada2" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="puerta-camara" data-lore-pro="pro-config-puerta">
                    <input type="checkbox" name="eos2_puerta" id="entrada2" value="1" style="accent-color:var(--mordor-oro)" <?= $puerta_sel === 1 ? "checked" : ""; ?>> Puerta
                </label>
                <label for="salida2" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="salida-camara" data-lore-pro="pro-config-salida">
                    <input type="checkbox" name="eos2_salida" id="salida2" value="1" style="accent-color:var(--mordor-oro)" <?= $salida_sel === 1 ? "checked" : ""; ?>> Salida
                </label>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1" data-lore="puerta-y-salida">
                Puedes marcar ambas: la cámara será de entrada y salida a la vez.
            </p>
        </div>

        <div>
            <span class="field-label">Estado</span>
            <label for="encendida" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="encendida" data-lore-pro="pro-config-encendida">
                <input type="checkbox" name="encendida" id="encendida" value="1" style="accent-color:var(--mordor-oro)" <?= $encendida_sel === 1 ? "checked" : ""; ?>> Encendida
            </label>
        </div>
    </div>

    <!-- ---------- Parámetros de análisis (agrupados por dominio) ---------- -->
    <div class="form-section__title mt-6">
        <span class="form-section__emoji" aria-hidden="true">⚙️</span>
        Parámetros de análisis
    </div>
    <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">
        Parámetros que aplica el motor a la cámara seleccionada. El «↺» restaura ese campo a su
        valor de fábrica. Los badges <span style="color:#2e9e44">recomendado</span> llegan del
        calibrador guiado (<a href="?page=config&tab=camaras&sub=calibrar&camara=<?= (int)($camara_sel["id"] ?? 0); ?>" class="underline"><?= rf_term_html("templar"); ?></a>).
    </p>

    <?php
    $dominios_ui = [
        "movimiento"   => ["🎯", "Movimiento", "Cómo decide " . rf_term("centinela") . " que hay movimiento (dispara la grabación)."],
        "rendimiento"  => ["⚡", "Rendimiento", "Cadencia y escala de análisis: más exigente = más CPU."],
        "almacenamiento" => ["💾", "Almacenamiento", "Cuánto ocupa cada clip de movimiento."],
    ];
    foreach ($dominios_ui as $dom => $d): ?>
        <div class="form-section__title mt-4" style="font-size:0.9rem">
            <span class="form-section__emoji" aria-hidden="true"><?= $d[0]; ?></span>
            <?= htmlspecialchars($d[1]); ?>
        </div>
        <p class="text-xs text-gray-500 dark:text-gray-600 mb-2"><?= htmlspecialchars($d[2]); ?></p>
        <div class="form-grid">
            <?php foreach ($calib_params as $k => $meta): if ($meta["dominio"] !== $dom) { continue; } ?>
                <?php
                $tiene_reco = isset($reco_cam[$k]);
                $forzar_fps = is_array($perfil_cam) && $k === "fps";
                ?>
                <div>
                    <label for="<?= $k; ?>" class="field-label">
                        <?= htmlspecialchars($meta["label"]); ?>
                        <?php if ($tiene_reco): ?>
                            <a href="?page=config&tab=camaras&sub=editar&accion=calibrar_aplicar&camara=<?= (int)$camara_sel["id"]; ?>&parametro=<?= $k; ?>"
                               class="rf-badge" style="color:#2e9e44;font-weight:600" title="Aplicar recomendación del calibrador">
                                recomendado: <?= (int)$reco_cam[$k]["recomendado"]; ?> ⚡
                            </a>
                        <?php endif; ?>
                    </label>
                    <div class="flex items-center gap-2">
                        <select name="<?= $k; ?>" id="<?= $k; ?>" class="input border w-full" data-default="<?= (int)$meta["factory"]; ?>" <?= $forzar_fps ? "disabled aria-disabled='true'" : ""; ?>>
                            <?= rf_cfg_select_rango((int)$meta["rango"][0], (int)$meta["rango"][1], $forzar_fps ? (int)$perfil_cam["fps"] : $cfg[$k]); ?>
                        </select>
                        <?php if ($forzar_fps): ?>
                            <input type="hidden" name="fps" value="<?= (int)$perfil_cam["fps"]; ?>">
                        <?php endif; ?>
                        <button type="button" class="button button--sm bg-gray-700 text-white"
                                onclick="RestaurarCampo('<?= $k; ?>')" title="Restaurar a fábrica (<?= (int)$meta["factory"]; ?>)">↺</button>
                    </div>
                    <p class="text-xs text-gray-500 dark:text-gray-600 mt-1"><?= htmlspecialchars($meta["lore"]); ?></p>
                    <?php if ($forzar_fps): ?>
                        <p class="text-xs mt-1" style="color:#2e9e44">Forzado por el perfil de camaraESP (<?= (int)$perfil_cam["fps"]; ?> fps reales).</p>
                    <?php endif; ?>
                    <?php if ($tiene_reco && !empty($reco_cam[$k]["motivo"])): ?>
                        <p class="text-xs mt-1" style="color:#2e9e44">💡 <?= htmlspecialchars($reco_cam[$k]["motivo"]); ?></p>
                    <?php endif; ?>
                </div>
            <?php endforeach; ?>
        </div>
    <?php endforeach; ?>

    <!-- ---------- Reconocimiento por cámara (depende de la instalación) ---------- -->
    <?php
    $reco_params = calib_parametros_reconocimiento();
    $reco_actual = $camara_sel ? calib_camara_overrides((int) $camara_sel["id"]) : [];
    $reco_dominios = [
        "tamaño"  => ["📏", "Tamaño de cara", "Distancia y óptica de ESTA cámara: cuántos píxeles mide una cara a la distancia de paso."],
        "pose"    => ["🧭", "Pose (pitch / yaw / roll)", "Altura e inclinación del montaje. Una cámara en el techo ve caras con pitch alto: el «frontal» no es 0°."],
        "calidad" => ["🔎", "Nitidez y confianza", "Enfoque, luz y compresión del sensor de ESTA cámara."],
        "pistas"  => ["🧵", "Pistas y sesiones", "Cadencia (fps) y densidad de gente de esa zona."],
    ];
    $reco_grupo_de = function (string $k): string {
        foreach (["face_min_side", "match_min_face_side", "identity_min_face_side",
                  "identity_match_min_side", "identity_gallery_min_side",
                  "identity_admit_min_side", "identity_birth_min_side",
                  "sr_embed_min_face", "face_restore_min_side"] as $p) {
            if ($k === $p) { return "tamaño"; }
        }
        foreach (["pitch_frontal", "identity_max_pitch", "pose_valid_pitch",
                  "pose_valid_yaw", "pose_valid_roll", "yaw_frontal", "yaw_45",
                  "yaw_90", "identity_birth_max_yaw", "identity_match_max_yaw"] as $p) {
            if ($k === $p) { return "pose"; }
        }
        if (strpos($k, "shar") !== false || strpos($k, "score") !== false) { return "calidad"; }
        return "pistas";
    };
    ?>
    <div class="form-section__title mt-8">
        <span class="form-section__emoji" aria-hidden="true">🧠</span>
        Reconocimiento (por cámara)
    </div>
    <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">
        Umbrales que dependen de la <strong>instalación física</strong> de esta cámara (altura,
        inclinación, distancia, óptica, fps). Vacío = usa el valor global del sistema.
        Ver <code>docs/specs/31-calibracion-por-local.md</code>.
    </p>
    <?php if (!$camara_sel): ?>
        <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">Selecciona una cámara para editar sus parámetros de reconocimiento.</p>
    <?php else: ?>
    <?php foreach ($reco_dominios as $g => $gd): ?>
        <div class="form-section__title mt-4" style="font-size:0.9rem">
            <span class="form-section__emoji" aria-hidden="true"><?= $gd[0]; ?></span>
            <?= htmlspecialchars($gd[1]); ?>
        </div>
        <p class="text-xs text-gray-500 dark:text-gray-600 mb-2"><?= htmlspecialchars($gd[2]); ?></p>
        <div class="form-grid">
            <?php foreach ($reco_params as $k => $meta): if ($reco_grupo_de($k) !== $g) { continue; } ?>
                <div>
                    <label for="calib_<?= $k; ?>" class="field-label">
                        <?= htmlspecialchars($meta["label"]); ?>
                        <span class="text-xs text-gray-400">(global: <?= htmlspecialchars((string)$meta["factory"]); ?><?= $meta["unidad"] !== "" ? " " . htmlspecialchars($meta["unidad"]) : ""; ?>)</span>
                    </label>
                    <input type="number" step="any" name="calib_<?= $k; ?>" id="calib_<?= $k; ?>"
                           class="input border w-full"
                           min="<?= (float)$meta["rango"][0]; ?>" max="<?= (float)$meta["rango"][1]; ?>"
                           placeholder="<?= htmlspecialchars((string)$meta["factory"]); ?>"
                           value="<?= array_key_exists($k, $reco_actual) ? htmlspecialchars((string)$reco_actual[$k], ENT_QUOTES) : ""; ?>">
                    <p class="text-xs text-gray-500 dark:text-gray-600 mt-1"><?= htmlspecialchars($meta["lore"]); ?></p>
                </div>
            <?php endforeach; ?>
        </div>
    <?php endforeach; ?>
    <?php if ($reco_actual): ?>
        <p class="mt-4">
            <a href="?page=config&tab=camaras&sub=editar&accion=calibrar_restaurar_reconocimiento&camara=<?= (int)$camara_sel["id"]; ?>"
               class="button button--sm bg-gray-700 text-white">↺ Volver todo al global</a>
        </p>
    <?php endif; ?>
    <?php endif; ?>

    <!-- ---------- Vigilancia (alarmas de inactividad) ---------- -->
    <div class="form-section__title mt-6">
        <span class="form-section__emoji" aria-hidden="true">🚨</span>
        Vigilancia (alarmas de inactividad)
    </div>
    <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">
        Fuera de este horario, el movimiento en esta cámara dispara una alarma en «<?= rf_term_html("almenara"); ?>».
        Por defecto hereda el horario del local; desmarca «Heredar» para definir uno propio.
    </p>

    <div class="form-grid">
        <div class="sm:col-span-2 flex flex-wrap gap-x-4 gap-y-2">
            <label for="alarma_heredar" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 cursor-pointer" data-lore="alarma-heredar">
                <input type="checkbox" name="alarma_heredar" id="alarma_heredar" value="1" style="accent-color:var(--mordor-oro)" <?= $alarma_heredar_sel === 1 ? "checked" : ""; ?>> Heredar horario del local
            </label>
            <label for="alarma_24h" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 cursor-pointer" data-lore="alarma-24h">
                <input type="checkbox" name="alarma_24h" id="alarma_24h" value="1" style="accent-color:var(--mordor-oro)" <?= $alarma_24h_sel === 1 ? "checked" : ""; ?>> Actividad 24h (esta cámara nunca alarma)
            </label>
        </div>
        <div>
            <label for="alarma_hora_inicio" class="field-label">Inicio inactividad (propio)</label>
            <input type="time" name="alarma_hora_inicio" id="alarma_hora_inicio" value="<?= htmlspecialchars($alarma_hora_inicio_sel, ENT_QUOTES); ?>" class="input border w-full">
        </div>
        <div>
            <label for="alarma_hora_fin" class="field-label">Fin inactividad (propio)</label>
            <input type="time" name="alarma_hora_fin" id="alarma_hora_fin" value="<?= htmlspecialchars($alarma_hora_fin_sel, ENT_QUOTES); ?>" class="input border w-full">
        </div>
    </div>

    <div class="mt-4 flex flex-wrap gap-x-4 gap-y-2 items-center">
        <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="guardar()">Guardar cámara</button>
        <button type="button" class="button text-white bg-theme-6 shadow-md" onclick="RestaurarFabrica()">Restaurar valores de fábrica</button>
        <?php if ($camara_sel): ?>
            <a href="?page=config&tab=camaras&sub=calibrar&camara=<?= (int)$camara_sel["id"]; ?>"
               class="button text-white bg-theme-2 shadow-md">Ir a <?= rf_term_html("templar"); ?> →</a>
        <?php endif; ?>
        <span class="text-xs text-gray-500 dark:text-gray-600" data-lore="posicion-yunque">
            La posición (X/Y) se ajusta arrastrando la cámara en «<?= rf_term_html("el-yunque-corto"); ?>».
        </span>
    </div>
</div>

<?php elseif ($sub === "calibrar"): ?>
<!-- ================= Templar · Calibrador guiado ================= -->
<div class="form-section" data-panel-forge="calibrar">
    <div class="form-section__title">
        <span class="form-section__emoji" aria-hidden="true">🔧</span>
        <?= rf_term_html("templar"); ?> · Calibrador guiado
    </div>
    <p class="text-xs text-gray-500 dark:text-gray-600 mb-4">
        Cada <?= rf_term_html("ritual"); ?> mide la cámara <b>en vivo</b> con el mismo código de producción y propone
        valores con su motivo. Nada se aplica sin tu confirmación: revisa la recomendación y pulsa
        «Aplicar» o descártala. También puedes ejecutar solo <?= rf_term_html("el-ritual"); ?> que te interese.
    </p>

    <div class="form-grid">
        <div>
            <span class="field-label">Modo</span>
            <div class="flex flex-wrap gap-x-4 gap-y-2 items-center">
                <label class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
                    <input type="radio" name="calib_modo" value="camara" style="accent-color:var(--mordor-oro)"
                           <?= $calib_modo === "camara" ? "checked" : ""; ?> onchange="TemplarModo()"> Esta cámara
                </label>
                <label class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
                    <input type="radio" name="calib_modo" value="general" style="accent-color:var(--mordor-oro)"
                           <?= $calib_modo === "general" ? "checked" : ""; ?> onchange="TemplarModo()"> Configuración general
                </label>
            </div>
        </div>
        <div id="calibCamaraWrap">
            <label for="calib_camara" class="field-label">Cámara</label>
            <select id="calib_camara" name="calib_camara" class="input border w-full">
                <?php foreach ($camaras as $c): ?>
                    <option value="<?= (int)$c["id"]; ?>" <?= ($calib_camara_sel === (int)$c["id"]) ? "selected" : ""; ?>><?= htmlspecialchars(camara_label($c["descripcion"])); ?></option>
                <?php endforeach; ?>
            </select>
        </div>
        <div id="calibSegundosWrap">
            <label for="calib_segundos" class="field-label"><?= rf_term_html("duracion-ritual"); ?></label>
            <input type="number" id="calib_segundos" name="calib_segundos" value="20" min="5" max="60" class="input border w-full">
        </div>
    </div>

    <!-- ---- Modo "Esta cámara" ---- -->
    <div id="calibPanelCamara" <?= $calib_modo === "general" ? 'style="display:none"' : ""; ?>>
        <div class="form-section__title mt-6">
            <span class="form-section__emoji" aria-hidden="true">📹</span>
            Vista del probe (en vivo)
        </div>
        <div class="flex flex-wrap gap-4 mt-2">
            <div class="calib-live" style="position:relative;flex:1 1 420px;min-width:320px">
                <img id="calibImg" src="" alt="Vista del calibrador"
                     style="width:100%;border-radius:8px;border:1px solid #333;background:#000">
                <div id="calibEstadoRitual" class="text-xs mt-2" style="color:#9a9a9a">
                    <?= rf_term_html("elige-ritual"); ?>
                </div>
            </div>
            <div style="flex:1 1 280px;min-width:240px">
                <div class="form-section__title" style="font-size:0.9rem">
                    <span class="form-section__emoji" aria-hidden="true">📊</span> Métricas en vivo
                </div>
                <div id="calibMetrics" class="text-xs mt-2" style="line-height:1.7">
                    — sin datos todavía —
                </div>
            </div>
        </div>

        <div class="form-section__title mt-6">
            <span class="form-section__emoji" aria-hidden="true">🧪</span> <?= rf_term_html("rituales"); ?>
        </div>
        <div class="flex flex-wrap gap-2 mt-2">
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="A"
                    title="Mide a qué distancias/tamaños se detecta la cara">A · <?= rf_term_html("ritual-alcance"); ?></button>
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="B"
                    title="Pasa rápido delante de la cámara: comprueba que el movimiento/captura no se pierde">B · Paso veloz</button>
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="C"
                    title="C1: camina despacio (debe disparar). C2: agita la mano lejos (no debe disparar)">C · Disparo</button>
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="D"
                    title="Cruza la línea N veces: comprueba que el detector de cruces los cuenta">D · Cruce de línea</button>
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="E"
                    title="Offline: TAR/FAR sobre el set etiquetado motor/eval/data">E · Identidad</button>
            <button type="button" class="button text-white bg-theme-2 shadow-md calib-ritual" data-ritual="F"
                    title="Sostén la cara a la distancia máxima de reconocimiento">F · <?= rf_term_html("ritual-enfoque"); ?></button>
        </div>

        <!-- Parámetros específicos por ritual -->
        <div id="calibRitualParams" class="form-grid mt-3" style="display:none">
            <div id="calibFaseWrap" style="display:none">
                <span class="field-label">Fase <?= rf_term_html("del-ritual"); ?> C</span>
                <select id="calib_fase" class="input border w-full">
                    <option value="c1">C1 · Caminar despacio (DEBE disparar)</option>
                    <option value="c2">C2 · Agitar la mano lejos (NO debe disparar)</option>
                </select>
                <p class="text-xs text-gray-500 dark:text-gray-600 mt-1">
                    Ejecuta las dos fases: la recomendación combina ambas.
                </p>
            </div>
            <div id="calibEsperadosWrap" style="display:none">
                <span class="field-label">Cruces esperados</span>
                <input type="number" id="calib_esperados" value="3" min="1" max="20" class="input border w-full">
                <p class="text-xs text-gray-500 dark:text-gray-600 mt-1">
                    Cuántas veces vas a cruzar la línea durante <?= rf_term_html("el-ritual"); ?>.
                </p>
            </div>
        </div>

        <div class="form-section__title mt-6">
            <span class="form-section__emoji" aria-hidden="true">📋</span> Recomendación
        </div>
        <div id="calibRecomendaciones" class="text-xs mt-2" style="line-height:1.7">
            — ejecuta <?= rf_term_html("el-ritual"); ?> para obtener una recomendación —
        </div>

        <div class="mt-4 flex flex-wrap gap-x-4 gap-y-2 items-center">
            <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="TemplarIniciar()">▶ <?= rf_term_html("iniciar-ritual"); ?></button>
            <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="TemplarAplicar()">Aplicar recomendación</button>
            <button type="button" class="button text-white bg-theme-6 shadow-md" onclick="TemplarRestaurarFabrica()">Restaurar valores de fábrica</button>
        </div>
    </div>

    <!-- ---- Modo "Configuración general" ---- -->
    <div id="calibPanelGeneral" <?= $calib_modo === "general" ? "" : 'style="display:none"'; ?>>
        <div class="form-section__title mt-6">
            <span class="form-section__emoji" aria-hidden="true">🌐</span> Parámetros globales del algoritmo
        </div>
        <p class="text-xs text-gray-500 dark:text-gray-600 mb-2">
            Valores del <code>.env</code> (fuera de git). El «↺» borra la línea para que aplique el
            default del código (fábrica). Los <?= rf_term_html("rituales-lc"); ?> del modo «Esta cámara» también pueden
            recomendar valores globales (RF_*) aquí.
        </p>
        <div class="overflow-x-auto">
            <table class="w-full text-xs">
                <thead>
                    <tr style="text-align:left;border-bottom:1px solid #333">
                        <th class="p-2">Parámetro</th><th class="p-2">Actual</th><th class="p-2">Fábrica</th><th class="p-2">Descripción</th><th class="p-2"></th>
                    </tr>
                </thead>
                <tbody>
                    <?php foreach ($globales_ui as $k => $g):
                        $v_env = getenv($k);
                        $actual = ($v_env !== false && $v_env !== "") ? $v_env : ("default (" . $g["factory"] . ")");
                        $tiene_reco = isset($reco_glob[$k]); ?>
                        <tr style="border-bottom:1px solid #2a2a2a">
                            <td class="p-2" style="font-family:monospace"><?= $k; ?>
                                <?php if ($tiene_reco): ?>
                                    <span style="color:#2e9e44;font-weight:600" title="Recomendado por el calibrador">· recomendado: <?= htmlspecialchars((string)$reco_glob[$k]["recomendado"]); ?></span>
                                <?php endif; ?>
                            </td>
                            <td class="p-2" style="font-family:monospace"><?= htmlspecialchars((string)$actual); ?></td>
                            <td class="p-2" style="font-family:monospace"><?= htmlspecialchars($g["factory"]); ?></td>
                            <td class="p-2"><?= htmlspecialchars($g["desc"]); ?></td>
                            <td class="p-2">
                                <a href="?page=config&tab=camaras&sub=calibrar&accion=calibrar_restaurar_global&parametro=<?= $k; ?>&modo=general"
                                   class="button button--sm bg-gray-700 text-white" title="Restaurar a fábrica">↺</a>
                            </td>
                        </tr>
                    <?php endforeach; ?>
                </tbody>
            </table>
        </div>
        <div class="mt-4 flex flex-wrap gap-x-4 gap-y-2 items-center">
            <a href="?page=config&tab=camaras&sub=calibrar&accion=calibrar_restaurar_globales&modo=general"
               class="button text-white bg-theme-6 shadow-md">Restaurar todos los globales</a>
            <?php if ($camara_sel): ?>
                <a href="?page=config&tab=camaras&sub=calibrar&accion=calibrar_aplicar_global&camara=<?= (int)$camara_sel["id"]; ?>&modo=general"
                   class="button text-white bg-theme-1 shadow-md" title="Aplica las recomendaciones RF_* pendientes (<?= htmlspecialchars(rf_term("de-los-rituales"), ENT_QUOTES); ?>) al .env">Aplicar recomendaciones globales</a>
            <?php endif; ?>
            <span class="text-xs text-gray-500 dark:text-gray-600">
                <?= rf_term_html("ritual-e"); ?> corre el TAR/FAR sobre el set etiquetado <code>motor/eval/data</code>.
                El barrido offline de movimiento (<code>calibrar_movimiento.py</code>) se ejecuta por CLI con
                vídeos positivos/negativos y escribe su recomendación aquí.
            </span>
        </div>

        <!-- ---------- Vigilancia de deriva (F3) ---------- -->
        <div class="form-section__title mt-6">
            <span class="form-section__emoji" aria-hidden="true">📐</span> Vigilancia de deriva (cámaras movidas)
        </div>
        <p class="text-xs text-gray-500 dark:text-gray-600 mb-2">
            Un timer diario (03:10) compara una <b>firma estructural</b> de cada cámara (fondo mediana +
            bordes) contra su referencia de largo plazo. Avisa solo si la similitud cae 2 días seguidos,
            así una caja o un cambio de luz temporal no disparan la alarma. «Comprobar ahora» tarda ~20 s
            en segundo plano: refresca la página para ver el resultado.
        </p>
        <?php if (!$deriva_estado): ?>
            <p class="text-xs text-gray-500 dark:text-gray-600">No hay cámaras en este local.</p>
        <?php else: ?>
        <div class="overflow-x-auto">
            <table class="w-full text-xs">
                <thead>
                    <tr style="text-align:left;border-bottom:1px solid #333">
                        <th class="p-2">Cámara</th>
                        <th class="p-2">Última comprobación</th>
                        <th class="p-2">Días</th>
                        <th class="p-2">Similitud</th>
                        <th class="p-2">Estado</th>
                        <th class="p-2">Acciones</th>
                    </tr>
                </thead>
                <tbody>
                    <?php foreach ($deriva_estado as $de): ?>
                        <tr style="border-bottom:1px solid #2a2a2a">
                            <td class="p-2"><?= htmlspecialchars($de["descripcion"]); ?></td>
                            <td class="p-2" style="font-family:monospace"><?= htmlspecialchars((string)($de["fecha_ultimo_check"] ?? "— sin comprobar")); ?></td>
                            <td class="p-2"><?= (int)$de["n_dias"]; ?></td>
                            <td class="p-2" style="font-family:monospace">
                                <?= $de["ultima_sim"] !== null ? $de["ultima_sim"] : "—"; ?>
                            </td>
                            <td class="p-2">
                                <?php if ($de["alerta"]): ?>
                                    <span style="color:#e0563c;font-weight:600">🔴 posiblemente movida</span>
                                <?php elseif ($de["n_dias"] === 0): ?>
                                    <span style="color:#9a9a9a">sin referencia</span>
                                <?php else: ?>
                                    <span style="color:#2e9e44">✔ estable</span>
                                <?php endif; ?>
                            </td>
                            <td class="p-2">
                                <a href="?page=config&tab=camaras&sub=calibrar&accion=deriva_check&camara=<?= (int)$de["camara_id"]; ?>&modo=general"
                                   class="button button--sm bg-theme-2 text-white" title="Comprobar ahora (fondo, ~20 s)">Comprobar</a>
                                <a href="?page=config&tab=camaras&sub=calibrar&accion=deriva_reset&camara=<?= (int)$de["camara_id"]; ?>&modo=general"
                                   class="button button--sm bg-gray-700 text-white" title="Restablecer la referencia (usar tras mover la cámara a propósito)">↺ Ref.</a>
                            </td>
                        </tr>
                    <?php endforeach; ?>
                </tbody>
            </table>
        </div>
        <?php if ($deriva_alertas_local): ?>
            <p class="text-xs mt-2" style="color:#e0563c">
                ⚠️ Alerta(s) activa(s): <?= htmlspecialchars(implode(" · ", array_map(function ($a) {
                    return $a["descripcion"] . " (sim " . $a["similitud"] . ")";
                }, $deriva_alertas_local))); ?> — revisa la cámara o «↺ Ref.» si la moviste a propósito.
            </p>
        <?php endif; ?>
        <?php endif; ?>
    </div>
</div>
</div>

<?php else: ?>
<!-- ---------- Forjar (crear cámara) ---------- -->
<div class="form-section" data-panel-forge="crear">
    <div class="form-section__title">
        <span class="form-section__emoji" aria-hidden="true">📷</span>
        Crear cámara
    </div>

    <div class="form-grid">
        <div>
            <label for="nombre_nueva" class="field-label">Descripción</label>
            <input type="text" name="nombre_nueva" id="nombre_nueva" class="input border w-full" placeholder="Descripción">
        </div>
        <div>
            <label for="url_conexion_nueva" class="field-label" data-lore="url-conexion" data-lore-pro="pro-config-url">URL de conexión / ID cámara local</label>
            <input type="text" name="url_conexion_nueva" id="url_conexion_nueva" class="input border w-full" placeholder="Url conexion / id camara local">
        </div>

        <div>
            <span class="field-label">Tipo de acceso</span>
            <div class="flex flex-wrap gap-x-4 gap-y-2 items-center">
                <label for="entrada1" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="puerta-camara" data-lore-pro="pro-config-puerta">
                    <input type="checkbox" name="eos1_puerta" id="entrada1" value="1" style="accent-color:var(--mordor-oro)"> Puerta
                </label>
                <label for="salida1" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="salida-camara" data-lore-pro="pro-config-salida">
                    <input type="checkbox" name="eos1_salida" id="salida1" value="1" style="accent-color:var(--mordor-oro)"> Salida
                </label>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-600 mt-1" data-lore="puerta-y-salida">
                Puedes marcar ambas: la cámara será de entrada y salida a la vez.
            </p>
        </div>

        <div>
            <span class="field-label">Estado</span>
            <label for="encendida_nueva" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400" data-lore="encendida" data-lore-pro="pro-config-encendida">
                <input type="checkbox" name="encendida_nueva" id="encendida_nueva" value="1" style="accent-color:var(--mordor-oro)"> Encendida
            </label>
        </div>

        <div class="form-grid__full">
            <button type="button" class="button text-white bg-theme-1 shadow-md" onclick="crear()">Crear cámara</button>
            <span class="text-xs text-gray-500 dark:text-gray-600 ml-2" data-lore="posicion-yunque">
                Al crearla quedará sin posición; arrástrala al plano en «<?= rf_term_html("el-yunque-corto"); ?>».
            </span>
        </div>

        <div class="form-grid__full">
            <span class="field-label">Vigilancia (alarmas de inactividad)</span>
            <label for="alarma_heredar_nueva" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 cursor-pointer" data-lore="alarma-heredar">
                <input type="checkbox" name="alarma_heredar_nueva" id="alarma_heredar_nueva" value="1" style="accent-color:var(--mordor-oro)" checked> Heredar horario del local (por defecto)
            </label>
            <label for="alarma_24h_nueva" class="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400 cursor-pointer" data-lore="alarma-24h">
                <input type="checkbox" name="alarma_24h_nueva" id="alarma_24h_nueva" value="1" style="accent-color:var(--mordor-oro)"> Actividad 24h (nunca alarma)
            </label>
        </div>
    </div>
</div>
<?php endif; ?>
