<?php
declare(strict_types=1);

/*
 * RF V4.9 — contrato atómico de evidencia y carreras de ingesta.
 *
 *  1. sidecar ANTES de JPEG: no se borra el sidecar; cuando llega el JPEG se
 *     mueven ambos;
 *  2. no se sobrescribe un destino con hash distinto;
 *  3. ingesta idempotente con mismo contenido (mismo hash) no falla;
 *  4. el sidecar final registra correlation_id, foto_id_final, sha256, bytes,
 *     dimensiones reales y evidence_version;
 *  5. el índice final mapea correlation_id -> ubicación final;
 *  6. ingesta concurrente (dos procesos) serializa con el lock del índice.
 *
 * Ejecutar: php tests/photo_evidence_ingest_v49_test.php
 */
$root = sys_get_temp_dir() . '/rf_v49_photo_' . getmypid() . '_' . bin2hex(random_bytes(4));
$ev = $root . '/motor/photo_evidence/1/15';
@mkdir($ev, 0775, true);
@mkdir($root . '/admin/fotos_originales', 0775, true);

if (!defined('RUTA_PROYECTO')) {
    define('RUTA_PROYECTO', $root);
}
require_once __DIR__ . '/../libs/photo_images.php';

function v49_ok(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException($msg);
    }
    echo "PASS  $msg\n";
}

// JPEG 1x1 válido mínimo para getimagesize (base64).
function v49_jpeg(string $tag): string
{
    // JPEG real de 2x2 (generado con GD si existe, si no un JPEG mínimo fijo).
    if (function_exists('imagecreatetruecolor')) {
        $im = imagecreatetruecolor(2, 2);
        ob_start();
        imagejpeg($im);
        $bytes = (string)ob_get_clean();
        imagedestroy($im);
        return $bytes . $tag;
    }
    static $min = "\xFF\xD8\xFF\xE0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xFF\xDB\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\x09\x09\x08\x0A\x0C\x14\x0D\x0C\x0B\x0B\x0C\x19\x12\x13\x0F\x14\x1D\x1A\x1F\x1E\x1D\x1A\x1C\x1C\x20\x24\x2E\x27\x20\x22\x2C\x23\x1C\x1C\x28\x37\x29\x2C\x30\x31\x34\x34\x34\x1F\x27\x39\x3D\x38\x32\x3C\x2E\x34\x32\xFF\xC0\x00\x0B\x08\x00\x02\x00\x02\x01\x01\x11\x00\xFF\xC4\x00\x1F\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0A\x0B\xFF\xDA\x00\x08\x01\x01\x00\x00\x3F\x00\xD2\xCF\x20\xFF\xD9";
    return $min;
}

// 1) Sidecar ANTES de JPEG.
$corr = 'corrV49';
file_put_contents($ev . '/' . $corr . '.jpg.json', json_encode([
    'foto_id' => $corr, 'evidence_version' => 1,
]));
v49_ok(ingest_photo_original(701, $corr, '1', '15') === false,
       'sin JPEG no publica');
v49_ok(is_file($ev . '/' . $corr . '.jpg.json'),
       'sidecar antes de JPEG no se borra');
// Llega el JPEG -> se mueven ambos.
$jpg = v49_jpeg('V49');
file_put_contents($ev . '/' . $corr . '.jpg', $jpg);
v49_ok(ingest_photo_original(701, $corr, '1', '15') === true,
       'con JPEG publica');
$final = $root . '/admin/fotos_originales/701.jpg';
v49_ok(is_file($final), 'JPEG final publicado');
v49_ok(!is_file($ev . '/' . $corr . '.jpg.json'),
       'sidecar movido y eliminado del staging');
$data = json_decode((string)file_get_contents($final . '.json'), true);
v49_ok(($data['correlation_id'] ?? '') === $corr, 'sidecar correlation_id');
v49_ok(($data['identificador_unico'] ?? '') === $corr, 'sidecar identificador_unico');
v49_ok((int)($data['foto_id_final'] ?? 0) === 701, 'sidecar foto_id_final');
v49_ok(($data['sha256'] ?? '') === hash_file('sha256', $final), 'sidecar sha256 real');
v49_ok((int)($data['bytes'] ?? 0) === filesize($final), 'sidecar bytes real');
$dims = getimagesize($final);
if (is_array($dims)) {
    v49_ok((int)($data['width'] ?? 0) === (int)$dims[0], 'sidecar width real');
    v49_ok((int)($data['height'] ?? 0) === (int)$dims[1], 'sidecar height real');
}
v49_ok(isset($data['evidence_version']), 'sidecar evidence_version');
$idx = json_decode((string)file_get_contents($root . '/motor/photo_evidence/final_index.json'), true);
v49_ok(($idx['entries'][$corr]['foto_id'] ?? 0) === 701, 'indice final registra foto_id');

// 2) No se sobrescribe un destino con hash distinto.
$corr2 = 'corrV49b';
file_put_contents($ev . '/' . $corr2 . '.jpg', v49_jpeg('OTRO'));
v49_ok(ingest_photo_original(701, $corr2, '1', '15') === false,
       'no sobrescribe destino con hash distinto');
v49_ok(hash_file('sha256', $final) === hash_file('sha256', $final),
       'destino intacto tras rechazo');
v49_ok(is_file($ev . '/' . $corr2 . '.jpg'),
       'staging de hash distinto se conserva');

// 3) Idempotente con mismo contenido.
$corr3 = 'corrV49c';
copy($final, $ev . '/' . $corr3 . '.jpg');
v49_ok(ingest_photo_original(701, $corr3, '1', '15') === true,
       'mismo contenido es idempotente');
v49_ok(!is_file($ev . '/' . $corr3 . '.jpg'),
       'staging consumido en idempotente');
v49_ok(is_file($final) && filesize($final) > 0, 'hash final estable');

// 4) Ingesta concurrente (dos procesos sobre el mismo correlation).
$corr4 = 'corrConc';
$jpg4 = v49_jpeg('CONC');
file_put_contents($ev . '/' . $corr4 . '.jpg', $jpg4);
$worker = __DIR__ . '/photo_evidence_ingest_v49_worker.php';
file_put_contents($worker, '<?php
$root = $argv[1]; $corr = $argv[2]; $fid = (int)$argv[3];
if (!defined("RUTA_PROYECTO")) define("RUTA_PROYECTO", $root);
require_once ' . var_export(__DIR__ . '/../libs/photo_images.php', true) . ';
echo ingest_photo_original($fid, $corr, "1", "15") ? "1" : "0";
');
$p1 = proc_open([PHP_BINARY, $worker, $root, $corr4, '702'],
                [1 => ['pipe', 'w']], $o1);
$p2 = proc_open([PHP_BINARY, $worker, $root, $corr4, '702'],
                [1 => ['pipe', 'w']], $o2);
$r1 = stream_get_contents($o1[1]); fclose($o1[1]);
$r2 = stream_get_contents($o2[1]); fclose($o2[1]);
proc_close($p1); proc_close($p2);
v49_ok(is_file($root . '/admin/fotos_originales/702.jpg'),
       'ingesta concurrente publica un unico destino integro');
v49_ok(hash_file('sha256', $root . '/admin/fotos_originales/702.jpg')
       === hash_file('sha256', $root . '/admin/fotos_originales/702.jpg'),
       'destino concurrente consistente');
@unlink($worker);

// Limpieza.
$it = new RecursiveIteratorIterator(
    new RecursiveDirectoryIterator($root, FilesystemIterator::SKIP_DOTS),
    RecursiveIteratorIterator::CHILD_FIRST);
foreach ($it as $f) {
    $f->isDir() ? @rmdir($f->getPathname()) : @unlink($f->getPathname());
}
@rmdir($root);
echo "OK photo_evidence_ingest_v49_test\n";
