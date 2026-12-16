<?php
/**
 * brand.php — identidad de la instancia (multi-instancia) y por tema.
 *
 * Los valores por defecto viven en config/rutas.php (desde .env). Aquí se
 * construyen URLs y textos para no repetir rutas en index/login/manifest/PWA.
 *
 * Identidad por tema:
 *   - "mordor": conserva exactamente la marca temática actual.
 *   - "pro"   : identidad profesional/neutra (por defecto). Si una instancia
 *               (p. ej. `ojos`) sobrescribe RF_BRAND_* en .env, se respeta.
 */

if (!defined("RF_BASE_PATH")) {
    require_once __DIR__ . "/../../config/rutas.php";
}

/** Tema solicitado; por defecto el activo (cookie rf_theme, si existe). */
function rf_brand_tema(?string $tema = null): string
{
    if ($tema === "mordor" || $tema === "pro") {
        return $tema;
    }
    if (function_exists("rf_tema_activo")) {
        return rf_tema_activo();
    }
    return (($_COOKIE["rf_theme"] ?? "") === "mordor") ? "mordor" : "pro";
}

/**
 * Valor de una constante RF_BRAND_* si la instancia la sobrescribió.
 * Los valores por defecto de config/rutas.php son iguales al "legacy" y no
 * cuentan como override. En `ojos` se respeta siempre lo definido en .env.
 */
function rf_brand_override(string $const, string $legacyDefault): ?string
{
    if (!defined($const)) {
        return null;
    }
    $v = (string) constant($const);
    if (defined("RF_INSTANCE") && RF_INSTANCE === "ojos") {
        return $v;
    }
    if ($v === "" || $v === $legacyDefault) {
        return null;
    }
    return $v;
}

function rf_brand_name(?string $tema = null): string
{
    $legacy = "Mordor · El Ojo que Todo lo Ve";
    $ov = rf_brand_override("RF_BRAND_NAME", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "Panel de Vigilancia";
}

function rf_brand_short(?string $tema = null): string
{
    $legacy = "Barad-dûr";
    $ov = rf_brand_override("RF_BRAND_SHORT", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "Panel de Vigilancia";
}

function rf_brand_topbar(?string $tema = null): string
{
    $legacy = "Panel de Vigilancia";
    $ov = rf_brand_override("RF_BRAND_TOPBAR", $legacy);
    return $ov ?? $legacy;
}

function rf_brand_sub(?string $tema = null): string
{
    $legacy = "El Ojo que Todo lo Ve";
    $ov = rf_brand_override("RF_BRAND_SUB", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor"
        ? $legacy
        : "Reconocimiento facial · Control de accesos";
}

function rf_brand_sub_pro(?string $tema = null): string
{
    $legacy = "Reconocimiento facial · Control de accesos";
    $ov = rf_brand_override("RF_BRAND_SUB_PRO", $legacy);
    return $ov ?? $legacy;
}

function rf_brand_desc(?string $tema = null): string
{
    $legacy = "Mordor · Vigilancia y Control de Accesos por Reconocimiento Facial.";
    $ov = rf_brand_override("RF_BRAND_DESC", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor"
        ? $legacy
        : "Vigilancia y control de accesos por reconocimiento facial.";
}

function rf_brand_pwa_emoji(?string $tema = null): string
{
    $legacy = "👁️";
    $ov = rf_brand_override("RF_BRAND_PWA_EMOJI", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "📷";
}

function rf_brand_install_title(?string $tema = null): string
{
    $legacy = "Instalar Mordor";
    $ov = rf_brand_override("RF_BRAND_INSTALL_TITLE", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "Instalar Panel de Vigilancia";
}

function rf_brand_install_sub(?string $tema = null): string
{
    $legacy = "El Ojo que Todo lo Ve, como una app: sin barra del navegador, más rápido y siempre a mano en tu escritorio.";
    $ov = rf_brand_override("RF_BRAND_INSTALL_SUB", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor"
        ? $legacy
        : "Acceso rápido al panel desde tu escritorio, sin barra del navegador.";
}

function rf_brand_theme_color(?string $tema = null): string
{
    $const = "RF_BRAND_THEME_COLOR";
    if (defined("RF_INSTANCE") && RF_INSTANCE === "ojos" && defined($const)) {
        return (string) constant($const);
    }
    $legacy = "#16121a";
    $ov = rf_brand_override($const, $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "#0F5A50";
}

function rf_brand_bg_color(?string $tema = null): string
{
    $const = "RF_BRAND_BG_COLOR";
    if (defined("RF_INSTANCE") && RF_INSTANCE === "ojos" && defined($const)) {
        return (string) constant($const);
    }
    $legacy = "#0b0a0e";
    $ov = rf_brand_override($const, $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "#F5F3EC";
}

/** Versión del icono para cache-busting (`?v=<mtime>`).
 *  Chrome/Android cachea los iconos del manifest con avidez; al cambiar el PNG
 *  cambia el mtime y la URL, sin tocar el `id` del manifest. */
function rf_brand_icon_ver(string $dir, string $file): string
{
    $path = __DIR__ . "/../" . trim($dir, "/") . "/" . ltrim($file, "/");
    $mtime = @filemtime($path);
    return $mtime ? (string) $mtime : "1";
}

function rf_brand_icon_dir(?string $tema = null): string
{
    $legacy = "files";
    $ov = rf_brand_override("RF_BRAND_ICON_DIR", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "files/branding";
}

function rf_brand_icon_file(int $size, ?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    if ($size >= 512) {
        $const = "RF_BRAND_ICON_512";
        $legacy = "icon-512.png";
    } elseif ($size >= 192) {
        $const = "RF_BRAND_ICON_192";
        $legacy = "icon-192.png";
    } else {
        return "icon-192.png";
    }
    $ov = rf_brand_override($const, $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return $legacy;
}

function rf_brand_maskable_file(?string $tema = null): string
{
    $legacy = "icon-512.png";
    $ov = rf_brand_override("RF_BRAND_ICON_MASKABLE", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "icon-maskable-512.png";
}

function rf_brand_icon_url(int $size = 192, ?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    $dir = rf_brand_icon_dir($t);
    $file = rf_brand_icon_file($size, $t);
    return RF_BASE_PATH . "admin/" . trim($dir, "/") . "/" . ltrim($file, "/")
        . "?v=" . rf_brand_icon_ver($dir, $file);
}

function rf_brand_maskable_icon_url(?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    $dir = rf_brand_icon_dir($t);
    $file = rf_brand_maskable_file($t);
    return RF_BASE_PATH . "admin/" . trim($dir, "/") . "/" . ltrim($file, "/")
        . "?v=" . rf_brand_icon_ver($dir, $file);
}

function rf_brand_login_logo(?string $tema = null): string
{
    $legacy = "./files_login/logo-sauron.png";
    $ov = rf_brand_override("RF_BRAND_LOGIN_LOGO", $legacy);
    if ($ov !== null) {
        return $ov;
    }
    return rf_brand_tema($tema) === "mordor" ? $legacy : "./files/branding/icon-192.png";
}

/**
 * Favicon del tema. En mordor conserva el asset histórico de cada contexto;
 * en pro usa el icono neutral de la identidad activa.
 */
function rf_brand_favicon_url(string $contexto = "panel", ?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    if ($t === "mordor") {
        return $contexto === "login"
            ? rf_brand_login_logo("mordor")
            : "./files/logo-sauron.png";
    }
    return rf_brand_icon_url(192, $t);
}

/** Placeholder neutral para avatares/fotos sin imagen (solo pro). */
function rf_avatar_fallback_rel(?string $tema = null): string
{
    return rf_brand_tema($tema) === "mordor"
        ? "./files/logo-sauron.png"
        : "./files/logo.svg";
}

/** Ruta RELATIVA al manifiesto (./files/...). Evita depender del prefijo
 *  público y funciona igual bajo /reconocimientoFacial, /rf y /ojos. */
function rf_brand_icon_rel(int $size = 192, ?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    $dir = rf_brand_icon_dir($t);
    $file = rf_brand_icon_file($size, $t);
    return "./" . trim($dir, "/") . "/" . ltrim($file, "/")
        . "?v=" . rf_brand_icon_ver($dir, $file);
}

function rf_brand_maskable_icon_rel(?string $tema = null): string
{
    $t = rf_brand_tema($tema);
    $dir = rf_brand_icon_dir($t);
    $file = rf_brand_maskable_file($t);
    return "./" . trim($dir, "/") . "/" . ltrim($file, "/")
        . "?v=" . rf_brand_icon_ver($dir, $file);
}

function rf_brand_manifest_start(): string
{
    return RF_BASE_PATH . "admin/";
}

/** JSON que consume admin/files/pwa-install.js. */
function rf_brand_js(?string $tema = null): array
{
    $t = rf_brand_tema($tema);
    return [
        "instance" => defined("RF_INSTANCE") ? RF_INSTANCE : "laboral",
        "theme" => $t,
        "name" => rf_brand_short($t),
        "fullName" => rf_brand_name($t),
        "description" => rf_brand_desc($t),
        "emoji" => rf_brand_pwa_emoji($t),
        "installTitle" => rf_brand_install_title($t),
        "installSub" => rf_brand_install_sub($t),
        "avatarFallback" => rf_avatar_fallback_rel($t),
    ];
}
