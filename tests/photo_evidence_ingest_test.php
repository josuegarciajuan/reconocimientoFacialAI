<?php
declare(strict_types=1);

/*
 * RF V4.7 B04: la ingesta mueve el JPEG original y su sidecar .jpg.json a
 * admin/fotos_originales/<fotos.id>.jpg(.json), sin dejar sidecars huerfanos en
 * motor/photo_evidence, y registra el indice correlation -> ubicacion final.
 */
$root = sys_get_temp_dir() . '/rf_v47_photo_ingest_' . getmypid() . '_' . bin2hex(random_bytes(4));
$ev = $root . '/motor/photo_evidence/1/15';
@mkdir($ev, 0775, true);
@mkdir($root . '/admin/fotos_originales', 0775, true);

if (!defined('RUTA_PROYECTO')) {
    define('RUTA_PROYECTO', $root);
}
require_once __DIR__ . '/../libs/photo_images.php';

$corr = 'corrV47';
file_put_contents($ev . '/' . $corr . '.jpg', 'JPEGDATA-V47');
file_put_contents($ev . '/' . $corr . '.jpg.json', json_encode([
    'foto_id' => $corr, 'evidence_version' => 1, 'width' => 80,
    'height' => 60, 'identificador_unico' => $corr,
]));

$ok = ingest_photo_original(321, $corr, '1', '15');
if (!$ok) {
    throw new RuntimeException('ingest_photo_original devolvio false');
}
if (!is_file($root . '/admin/fotos_originales/321.jpg')) {
    throw new RuntimeException('JPEG final no publicado');
}
$final_sc = $root . '/admin/fotos_originales/321.jpg.json';
if (!is_file($final_sc)) {
    throw new RuntimeException('sidecar de evidencia no movido a la ubicacion final');
}
$data = json_decode((string)file_get_contents($final_sc), true);
if (($data['identificador_unico'] ?? '') !== $corr
        || (int)($data['foto_id_final'] ?? 0) !== 321) {
    throw new RuntimeException('sidecar final no enriquecido con correlation/foto_id');
}
if (is_file($ev . '/' . $corr . '.jpg.json')) {
    throw new RuntimeException('sidecar .jpg.json huerfano en motor/photo_evidence');
}
$idx = $root . '/motor/photo_evidence/final_index.json';
if (!is_file($idx)) {
    throw new RuntimeException('indice final_index.json no escrito');
}
$idx_data = json_decode((string)file_get_contents($idx), true);
$path = $idx_data['entries'][$corr]['path'] ?? '';
if ($path !== 'admin/fotos_originales/321.jpg') {
    throw new RuntimeException('indice final incorrecto: ' . $path);
}
// Sidecar sin JPEG: V4.9 NO se borra (carrera sidecar-antes-de-JPEG o huefano
// a archivar con manifest; nunca perderse). No se publica nada.
@unlink($root . '/admin/fotos_originales/321.jpg');
file_put_contents($ev . '/solo.jpg.json', '{}');
if (ingest_photo_original(322, 'solo', '1', '15') !== false) {
    throw new RuntimeException('ingesta acepto un JPEG ausente');
}
if (!is_file($ev . '/solo.jpg.json')) {
    throw new RuntimeException('V4.9: la ingesta borro un sidecar sin JPEG');
}
if (is_file($root . '/admin/fotos_originales/322.jpg')) {
    throw new RuntimeException('ingesta publico un destino sin JPEG');
}

// Limpieza del temporal.
$it = new RecursiveIteratorIterator(
    new RecursiveDirectoryIterator($root, FilesystemIterator::SKIP_DOTS),
    RecursiveIteratorIterator::CHILD_FIRST);
foreach ($it as $f) {
    $f->isDir() ? @rmdir($f->getPathname()) : @unlink($f->getPathname());
}
@rmdir($root);
echo "OK photo_evidence_ingest_test\n";
