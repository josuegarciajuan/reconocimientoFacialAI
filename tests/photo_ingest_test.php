<?php
declare(strict_types=1);

require_once __DIR__ . '/../libs/photo_ingest.php';
require_once __DIR__ . '/../libs/avistamientos.php';

if (foto_ingestable_nombre('persona.jpg.hq.tmp.jpg')) {
    throw new RuntimeException('El temporal HQ no puede entrar en la ingesta');
}
foreach (['persona.jpg', 'persona.jpg.hq', 'PERSONA.JPG.HQ'] as $name) {
    if (!foto_ingestable_nombre($name)) {
        throw new RuntimeException("La foto final válida fue rechazada: {$name}");
    }
}

/*
 * F4: el clasificador NO borra fotos de una estancia. La antigua política
 * "una foto por visita" (unlink + DELETE) se sustituye por `es_portada`.
 * Se comprueba sobre el fuente para que el test corra sin BD.
 */
$clasificador = (string)file_get_contents(__DIR__ . '/../clasificadorV2.php');
if (strpos($clasificador, 'SELECT id FROM fotos WHERE estancia_id = ? ORDER BY id ASC') !== false) {
    throw new RuntimeException('clasificadorV2 todavía selecciona fotos sobrantes para borrarlas');
}
if (strpos($clasificador, 'unlink(ruta_foto_publicada') !== false) {
    throw new RuntimeException('clasificadorV2 todavía borra JPEGs publicados');
}
if (strpos($clasificador, 'avist_recalcular_portada(') === false) {
    throw new RuntimeException('clasificadorV2 no recalcula es_portada al insertar');
}

// La elección de portada es pura y comprobable sin BD.
$portada = avist_elegir_portada([
    ['id' => 10, 'original_sharpness' => 12.0],
    ['id' => 11, 'original_sharpness' => 80.0],
    ['id' => 12, 'original_sharpness' => null],
]);
if ($portada !== 11) {
    throw new RuntimeException('es_portada debe ser la foto de mayor nitidez (11)');
}
if (avist_elegir_portada([['id' => 1], ['id' => 2]]) !== 2) {
    throw new RuntimeException('sin métricas, es_portada debe ser la más reciente (2)');
}

echo "photo_ingest_test.php: OK\n";
