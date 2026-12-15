<?php
declare(strict_types=1);

/**
 * tools/import_cerraduras_cameras.php — Alta de cámaras del proyecto
 * `cerraduras` en el local `viavalentia` de Reconocimiento Facial (spec 47).
 *
 * Las URLs RTSP de `cerraduras.hotel_cameras` están cifradas con
 * `sodium_crypto_secretbox` y la clave vive solo en este host
 * (`/etc/cerraduras/hotel-camera.key`). Por eso esta herramienta se ejecuta EN
 * el host de cerraduras (liveyourdre2) y NO escribe nada en disco: emite por
 * STDOUT el SQL de inserción para que se aplique en la BD de producción
 * (`mail`) a través de la propia conexión SSH, nunca en un fichero.
 *
 * Uso:
 *   # 1) comprobar (no imprime URLs, solo conteos) — seguro
 *   php tools/import_cerraduras_cameras.php --dry-run
 *
 *   # 2) aplicar en producción (la URL nunca se guarda en disco)
 *   php tools/import_cerraduras_cameras.php \
 *     | ssh mail 'cd /root/reconocimientoFacial && set -a; . ./.env; set +a; \
 *         mysql -h"${RF_DB_HOST:-localhost}" -u"$RF_DB_USER" -p"$RF_DB_PASS" \
 *               "${RF_DB_NAME:-reconocimientofacial}"'
 *
 * Idempotente: no duplica una cámara cuyo (local_id, descripcion) ya existe.
 * No incluye `cam_Lorenzo` (cámara de pruebas del proyecto cerraduras, no del
 * hotel). No imprime ninguna URL: los valores solo viajan dentro del SQL.
 */

$opts = getopt('', ['dry-run', 'cerraduras-env::', 'key::', 'host::', 'prefix::', 'subtype::']);
$dry = isset($opts['dry-run']);
$cerrEnv = $opts['cerraduras-env'] ?? '/root/cerraduras/api/.env';
$keyFile = $opts['key'] ?? '/etc/cerraduras/hotel-camera.key';
$host = $opts['host'] ?? '80.28.208.122';
$prefix = $opts['prefix'] ?? 'Hotel canal';
// Substream por defecto (subtype=1): 704x576 HEVC. El canal principal
// (subtype=0) es 2688x1520 HEVC @25fps y 15 decodificaciones simultáneas no
// son viables en CPU. Ver docs/specs/47-local-viavalentia.md.
$subtype = isset($opts['subtype']) ? (int) $opts['subtype'] : 1;

function fail(string $m): void { fwrite(STDERR, "error: $m\n"); exit(1); }

// --- Credenciales de la BD de cerraduras (solo lectura) ---------------------
if (!is_readable($cerrEnv)) {
    fail("no se puede leer $cerrEnv");
}
$env = [];
foreach (file($cerrEnv, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) as $line) {
    if ($line === '' || $line[0] === '#' || strpos($line, '=') === false) {
        continue;
    }
    [$k, $v] = explode('=', $line, 2);
    $env[trim($k)] = trim($v, " \t\"'");
}
$db = new PDO(
    sprintf('mysql:host=%s;dbname=%s;charset=utf8mb4',
        $env['DB_HOST'] ?? '127.0.0.1', $env['DB_NAME'] ?? 'cerraduras'),
    $env['DB_USER'] ?? 'root',
    $env['DB_PASS'] ?? '',
    [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]
);

// --- Clave de cifrado -------------------------------------------------------
if (!is_readable($keyFile)) {
    fail("clave ilegible: $keyFile");
}
$key = substr((string) file_get_contents($keyFile), 0, SODIUM_CRYPTO_SECRETBOX_KEYBYTES);
if (strlen($key) < SODIUM_CRYPTO_SECRETBOX_KEYBYTES) {
    fail("clave inválida: $keyFile");
}

$stmt = $db->prepare(
    "SELECT id, code, label, source_kind, connection_ciphertext, connection_nonce
       FROM hotel_cameras
      WHERE label LIKE :pre AND source_kind = 'RTSP'
        AND enabled = 1 AND archived_at IS NULL
      ORDER BY label"
);
$stmt->execute([':pre' => $prefix . '%']);
$rows = $stmt->fetchAll(PDO::FETCH_ASSOC);

function sql_quote(string $v): string {
    return "'" . str_replace(["\\", "'"], ["\\\\", "\\'"], $v) . "'";
}

$ok = 0; $skip = 0; $bad = 0; $out = [];
foreach ($rows as $r) {
    try {
        $url = sodium_crypto_secretbox_open(
            (string) $r['connection_ciphertext'], (string) $r['connection_nonce'], $key);
        if ($url === false || !preg_match('#^rtsp://#i', $url)) {
            $bad++; continue;
        }
    } catch (Throwable $e) {
        $bad++; continue;
    }
    // Solo canales del NVR del hotel: filtra por host esperado.
    if ($host !== '' && stripos($url, '://') !== false
        && stripos(parse_url($url, PHP_URL_HOST) ?: '', $host) === false) {
        $skip++; continue;
    }
    // Fuerza el subtype pedido (por defecto substream=1) sin tocar credenciales.
    $url = preg_replace('/([?&]subtype=)\d+/i', '${1}' . $subtype, $url);
    $label = trim((string) $r['label']);
    $out[] = sprintf(
        "INSERT INTO camaras (local_id, descripcion, url_conexion, url_desdeserver, sistema, encendida, orden, segundos_analizar, porcentaje_mov, dontCare)\n"
        . "SELECT l.id, %s, %s, %s, 0, 1, (SELECT COALESCE(MAX(c2.orden),0)+1 FROM camaras c2 WHERE c2.local_id=l.id), 2, 35, 120\n"
        . "FROM locales l WHERE l.nombre='viavalentia'\n"
        . "  AND NOT EXISTS (SELECT 1 FROM camaras c WHERE c.local_id=l.id AND c.descripcion=%s);",
        sql_quote($label), sql_quote($url), sql_quote($url), sql_quote($label)
    );
    $ok++;
}

if ($dry) {
    printf("cerraduras: %d cámaras '%s*' encontradas, %d descifradas, %d saltadas (host), %d ilegibles\n",
        count($rows), $prefix, $ok, $skip, $bad);
    exit($bad === 0 ? 0 : 2);
}

if ($ok === 0) {
    fail("ninguna cámara para insertar");
}
// El INSERT ... SELECT ... FROM locales WHERE nombre='viavalentia' ya no
// inserta nada si el local no existe: no hace falta precheck aparte.
echo "START TRANSACTION;\n";
echo implode("\n", $out) . "\n";
echo "COMMIT;\n";
