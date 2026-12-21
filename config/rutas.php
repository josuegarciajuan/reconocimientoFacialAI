<?php

/* 
 * Config de rutas y credenciales por entorno.
 * REFACTOR Fase 0 (2026-08-17):
 *  - Entorno "server" = máquina actual (hostname liveyourdre2). RUTA_PYTHON apunta al venv aislado.
 *  - Default por defecto a "server" (B21: antes quedaba indefinido si el hostname no estaba mapeado).
 *  - NOTA (M10): credenciales reales deben ir a .env en Fase 5. Las de entornos legacy
 *    (oficina/localhost) se purgan en la Fase 5.
 */


$entornos=[
    "liveyourdre2" => "server",
    "camjump"      => "server",   // legacy (webdock antiguo), se mantiene mapeado
    "oficina"      => "oficina",
];
$host= gethostname();

$server="server"; // default: si el hostname no está mapeado, usamos "server" (antes: indefinido)
foreach($entornos as $nombre=>$entorno){
    if($host==$nombre){
        $server=$entorno;
        break;
    }
}

/* M10: credenciales desde .env (fuera de git). Si no existe .env, se usan los valores por defecto. */
$env_file = __DIR__ . "/../.env";
if (is_file($env_file)) {
    foreach (file($env_file, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) as $linea) {
        $linea = trim($linea);
        if ($linea === "" || $linea[0] === "#" || strpos($linea, "=") === false) {
            continue;
        }
        list($k, $v) = explode("=", $linea, 2);
        $v = trim($v);
        // Mismo criterio que motor/core/env.py: aceptar valores entrecomillados
        // (necesario para marcas con espacios, p. ej. RF_BRAND_NAME="Ojos ...").
        if (strlen($v) >= 2 && (($v[0] === '"' && substr($v, -1) === '"')
                || ($v[0] === "'" && substr($v, -1) === "'"))) {
            $v = substr($v, 1, -1);
        }
        if (getenv($k) === false) {
            putenv($k . "=" . $v);
        }
    }
}
if (!function_exists("env_or")) {
    function env_or($k, $d) {
        $v = getenv($k);
        return ($v === false || $v === "") ? $d : $v;
    }
}

switch($server){
    case "server":
        /* Entorno actual: /root/reconocimientoFacial (Ubuntu 22.04, PHP 8.4, MariaDB, venv Python 3.10) */
        define("URL_PROGRAMA_SERVER", env_or("RF_URL", "http://localhost/reconocimientoFacial/"));

        define('BD_BBDD', env_or('RF_DB_NAME', 'reconocimientofacial'));
        define('BD_USUARIO', env_or('RF_DB_USER', 'root'));
        define('BD_PASS', env_or('RF_DB_PASS', ''));
        define('BD_HOST', env_or('RF_DB_HOST', 'localhost'));
        define('PREFIJO_TABLAS', '');

        define('RUTA_PROYECTO', env_or('RF_RUTA', "/root/reconocimientoFacial/"));
        define("RUTA_PHP","php");
        define("RUTA_PYTHON", env_or('RF_PYTHON', "/root/reconocimientoFacial/motor/venv/bin/python"));  // venv aislado (R6)

        define("URL_BASE_SERVER", env_or('RF_URL', "http://localhost/reconocimientoFacial/"));

        // URL para las llamadas INTERNAS del motor al ws.php (mismo host, p. ej.
        // capturador.php consultando camaras). No debe depender de la IP pública:
        // muchos hosts cloud no tienen hairpin NAT y una petición del host a su
        // propia IP pública se queda en timeout (rompió la captura al reiniciar
        // rf-capturador). 127.0.0.1 con el puerto del vhost (8090) SIEMPRE
        // resuelve. Override con RF_URL_INTERNAL (p. ej. en dev/prod).
        define("URL_BASE_LOCAL", env_or('RF_URL_INTERNAL', "http://127.0.0.1:8090/reconocimientoFacial/"));

        // FTP legacy (M12): pendiente de sustituir por transferencia local/pysftp en Fase 2
        define("FTP_SERVER", env_or('RF_FTP_HOST', "localhost"));
        define("FTP_USER", env_or('RF_FTP_USER', ""));
        define("FTP_PASS", env_or('RF_FTP_PASS', ""));
        break;


    case "oficina":
        /* ENTORNO LEGACY — sin mantenimiento; credenciales obsoletas */
        define("URL_PROGRAMA_SERVER","http://localhost/reconocimientofacialV2/");

        define('BD_BBDD', 'reconocimientofacial');
        define('BD_USUARIO', 'newuser');
        define('BD_PASS', 'prueba123@4522gwrQWWERw');   // LEGACY — mover a .env o purgar (M10)
        define('BD_HOST', 'localhost');
        define('PREFIJO_TABLAS', '');

        define('RUTA_PROYECTO', "/var/www/html/reconocimientofacialV2/");
        define("RUTA_PHP","php");
        define("RUTA_PYTHON","/root/reconocimientoFacial/motor/venv/bin/python");

        define("URL_BASE_SERVER","http://localhost/reconocimientofacialV2/");
        define("URL_BASE_LOCAL","http://localhost/reconocimientofacialV2/");
        define("FTP_SERVER","localhost");
        define("FTP_USER","");
        define("FTP_PASS","");
        break;

    default:
        die("Entorno no soportado: ".$server);
}

// ---------------------------------------------------------------------------
// Identidad de instancia (multi-instancia: laboral en `mail`, personal en
// liveyourdre2). Los valores por defecto preservan el comportamiento actual.
// ---------------------------------------------------------------------------
define("RF_INSTANCE", env_or("RF_INSTANCE", "laboral"));
// Autenticación: `password` (login propio, laboral) o `gate` (solo el patrón
// universal de panel-gate, ojos). El valor por defecto no altera laboral.
// En `https://josue.ink/rf/` la instancia laboral está exenta del patrón en
// panel-gate (`/root/panel-gate/exempt.json`): autentica solo este login.
define("RF_AUTH_MODE", env_or("RF_AUTH_MODE", "password"));
define("RF_BASE_PATH", rtrim(env_or("RF_BASE_PATH", "/reconocimientoFacial/"), "/") . "/");
define("RF_SUPERSERVER_PROJECT", env_or("RF_SUPERSERVER_PROJECT", "reconocimientoFacial"));

// Marca visible (topbar, login y PWA). Para `ojos` se sobreescribe en .env.
define("RF_BRAND_NAME", env_or("RF_BRAND_NAME", "Mordor · El Ojo que Todo lo Ve"));
define("RF_BRAND_SHORT", env_or("RF_BRAND_SHORT", "Barad-dûr"));
define("RF_BRAND_TOPBAR", env_or("RF_BRAND_TOPBAR", "Panel de Vigilancia"));
define("RF_BRAND_SUB", env_or("RF_BRAND_SUB", "El Ojo que Todo lo Ve"));
define("RF_BRAND_SUB_PRO", env_or("RF_BRAND_SUB_PRO", "Reconocimiento facial · Control de accesos"));
define("RF_BRAND_DESC", env_or("RF_BRAND_DESC", "Mordor · Vigilancia y Control de Accesos por Reconocimiento Facial."));
define("RF_BRAND_THEME_COLOR", env_or("RF_BRAND_THEME_COLOR", "#16121a"));
define("RF_BRAND_BG_COLOR", env_or("RF_BRAND_BG_COLOR", "#0b0a0e"));
define("RF_BRAND_ICON_DIR", env_or("RF_BRAND_ICON_DIR", "files"));
define("RF_BRAND_ICON_192", env_or("RF_BRAND_ICON_192", "icon-192.png"));
define("RF_BRAND_ICON_512", env_or("RF_BRAND_ICON_512", "icon-512.png"));
define("RF_BRAND_ICON_MASKABLE", env_or("RF_BRAND_ICON_MASKABLE", "icon-512.png"));
define("RF_BRAND_LOGIN_LOGO", env_or("RF_BRAND_LOGIN_LOGO", "./files_login/logo-sauron.png"));
define("RF_BRAND_PWA_EMOJI", env_or("RF_BRAND_PWA_EMOJI", "👁️"));
define("RF_BRAND_INSTALL_TITLE", env_or("RF_BRAND_INSTALL_TITLE", "Instalar Mordor"));
define("RF_BRAND_INSTALL_SUB", env_or("RF_BRAND_INSTALL_SUB", "El Ojo que Todo lo Ve, como una app: sin barra del navegador, más rápido y siempre a mano en tu escritorio."));

// Credenciales del superadmin (M10: desde .env). Por defecto: cambiar-ahora.
define("ADMIN_USER", env_or("RF_ADMIN_USER", "admin"));

/**
 * Hash de la contraseña del superadmin, calculado PEREZOSAMENTE.
 *
 * Antes `password_hash()` se ejecutaba al incluir este fichero, es decir en CADA
 * petición del panel (incluidos todos los polls AJAX). bcrypt es caro y no hace
 * falta salvo en el login; bajo saturación de CPU domina el coste de php-fpm y
 * dispara la latencia del panel. Ahora solo se calcula la 1ª vez que se verifica
 * un login. Si se define RF_ADMIN_PASS_HASH en el .env (hash precomputado con
 * `php -r 'echo password_hash("...", PASSWORD_DEFAULT);'`), ni siquiera se
 * calcula en el login.
 */
if (!function_exists("admin_pass_hash")) {
    function admin_pass_hash(): string {
        static $hash = null;
        if ($hash !== null) { return $hash; }
        $pre = env_or("RF_ADMIN_PASS_HASH", "");
        $hash = ($pre !== "")
            ? $pre
            : password_hash(env_or("RF_ADMIN_PASS", "cambiar-ahora"), PASSWORD_DEFAULT);
        return $hash;
    }
}

// Auto-login por dispositivo (matrícula única): habilitado, IP de matrícula y cookie.
// Ver libs/autologin.php y la migración sql/2026-08-18-dispositivos-autologin.sql.
define("AUTOLOGIN_ENABLED", env_or("RF_AUTOLOGIN_ENABLED", "0") === "1");
define("AUTOLOGIN_IP", env_or("RF_AUTOLOGIN_IP", ""));
define("AUTOLOGIN_COOKIE", env_or("RF_AUTOLOGIN_COOKIE", "rf_autologin"));

require_once(__DIR__ . "/config.php");
