<?php

declare(strict_types=1);

/*
 * RF V4.10 — AC10: contrato durable staging JPEG+sidecar -> final.
 *
 * Son pruebas de integración reales sobre un filesystem temporal. Fuerzan los
 * fallos mediante objetos de filesystem incompatibles (directorios donde debe
 * haber archivos), sin mocks ni aserciones sobre el texto del fuente.
 */
$root = sys_get_temp_dir() . '/rf_v410_ac10_' . getmypid() . '_' . bin2hex(random_bytes(4));
$stagingDir = $root . '/motor/photo_evidence/1/15';
mkdir($stagingDir, 0775, true);
mkdir($root . '/admin/fotos_originales', 0775, true);

define('RUTA_PROYECTO', $root);
require_once __DIR__ . '/../libs/photo_images.php';

function ac10_assert(bool $condition, string $message): void
{
    if (!$condition) {
        throw new RuntimeException($message);
    }
    echo "PASS  {$message}\n";
}

function ac10_jpeg(): string
{
    if (function_exists('imagecreatetruecolor')) {
        $image = imagecreatetruecolor(3, 2);
        ob_start();
        imagejpeg($image, null, 90);
        $bytes = (string)ob_get_clean();
        imagedestroy($image);
        return $bytes;
    }

    return base64_decode(
        '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////'
        . '2wBDAf//////////////////////////////////////////////////////////////////////////////////////'
        . 'wAARCAACAAMDAREAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/'
        . '9oADAMBAAIQAxAAAAEf/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABBQJ//8QAFBEBAAAAAAAAAAAAAAAA'
        . 'AAAAAP/aAAgBAwEBPwF//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPwF//8QAFBABAAAAAAAAAAAA'
        . 'AAAAAAAAAP/aAAgBAQAGPwJ//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPyF//9oADAMBAAIAAwAA'
        . 'ABAf/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAwEBPxB//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgB'
        . 'AgEBPxB//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxB//9k=',
        true
    ) ?: throw new RuntimeException('No se pudo crear el JPEG de prueba');
}

function ac10_stage(string $dir, string $correlationId, string $jpeg, array|string $sidecar): void
{
    file_put_contents($dir . '/' . $correlationId . '.jpg', $jpeg);
    $payload = is_array($sidecar)
        ? json_encode($sidecar, JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE)
        : $sidecar;
    file_put_contents($dir . '/' . $correlationId . '.jpg.json', $payload);
}

function ac10_remove_tree(string $path): void
{
    if (!is_dir($path)) {
        return;
    }
    $iterator = new RecursiveIteratorIterator(
        new RecursiveDirectoryIterator($path, FilesystemIterator::SKIP_DOTS),
        RecursiveIteratorIterator::CHILD_FIRST
    );
    foreach ($iterator as $entry) {
        $entry->isDir() ? rmdir($entry->getPathname()) : unlink($entry->getPathname());
    }
    rmdir($path);
}

try {
    $jpeg = ac10_jpeg();
    ac10_assert(foto_original_dimensions(
        'data://application/octet-stream;base64,' . base64_encode($jpeg)
    ) !== null, 'el fixture es un JPEG legible');

    // El lock es obligatorio: si no puede abrirse, no se mueve ni se publica nada.
    $correlationId = 'ac10-lock';
    ac10_stage($stagingDir, $correlationId, $jpeg, ['foto_id' => $correlationId]);
    $lockPath = foto_original_index_path($root) . '.lock';
    mkdir($lockPath, 0775, true);
    ac10_assert(
        ingest_photo_original(1001, $correlationId, '1', '15') === false,
        'fallo al abrir el lock nunca devuelve éxito'
    );
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg'), 'fallo de lock conserva JPEG staging');
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg.json'), 'fallo de lock conserva sidecar staging');
    ac10_assert(!file_exists(foto_original_path(1001)), 'fallo de lock no publica JPEG final');
    rmdir($lockPath);
    unlink($stagingDir . '/' . $correlationId . '.jpg');
    unlink($stagingDir . '/' . $correlationId . '.jpg.json');

    // Un sidecar ausente o ilegible no se sustituye por metadata inventada.
    $correlationId = 'ac10-bad-sidecar';
    ac10_stage($stagingDir, $correlationId, $jpeg, '{no-json');
    ac10_assert(
        ingest_photo_original(1002, $correlationId, '1', '15') === false,
        'sidecar inválido nunca devuelve éxito'
    );
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg'), 'sidecar inválido conserva JPEG staging');
    ac10_assert(!file_exists(foto_original_path(1002)), 'sidecar inválido no publica JPEG final');
    unlink($stagingDir . '/' . $correlationId . '.jpg');
    unlink($stagingDir . '/' . $correlationId . '.jpg.json');

    // Un fallo real al publicar el sidecar impide índice y éxito.
    $correlationId = 'ac10-sidecar-write';
    ac10_stage($stagingDir, $correlationId, $jpeg, ['foto_id' => $correlationId]);
    mkdir(foto_original_path(1003) . '.json', 0775, true);
    ac10_assert(
        ingest_photo_original(1003, $correlationId, '1', '15') === false,
        'fallo de publicación del sidecar nunca devuelve éxito'
    );
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg.json'), 'fallo de sidecar conserva staging');
    ac10_assert(!is_file(foto_original_index_path($root)), 'fallo de sidecar no publica el índice');
    if (is_file(foto_original_path(1003))) {
        unlink(foto_original_path(1003));
    }
    rmdir(foto_original_path(1003) . '.json');
    unlink($stagingDir . '/' . $correlationId . '.jpg');
    unlink($stagingDir . '/' . $correlationId . '.jpg.json');

    // El índice es el commit final. Si falla, se conserva staging y el reintento
    // debe completar el contrato sin aceptar un estado parcial.
    $correlationId = 'ac10-manifest';
    ac10_stage($stagingDir, $correlationId, $jpeg, [
        'foto_id' => $correlationId,
        'evidence_version' => 3,
        'width' => 999,
        'height' => 999,
    ]);
    mkdir(foto_original_index_path($root), 0775, true);
    ac10_assert(
        ingest_photo_original(1004, $correlationId, '1', '15') === false,
        'fallo del índice/manifest nunca devuelve éxito'
    );
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg'), 'fallo de índice conserva JPEG staging');
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg.json'), 'fallo de índice conserva sidecar staging');
    rmdir(foto_original_index_path($root));
    ac10_assert(
        ingest_photo_original(1004, $correlationId, '1', '15') === true,
        'reintento tras fallo del índice completa la publicación'
    );
    ac10_assert(!file_exists($stagingDir . '/' . $correlationId . '.jpg'), 'éxito consume JPEG staging');
    ac10_assert(!file_exists($stagingDir . '/' . $correlationId . '.jpg.json'), 'éxito consume sidecar staging');

    $final = foto_original_path(1004);
    $finalBytes = file_get_contents($final);
    $sidecar = json_decode((string)file_get_contents($final . '.json'), true, 512, JSON_THROW_ON_ERROR);
    $dimensions = getimagesize($final);
    ac10_assert($finalBytes === $jpeg, 'readback JPEG conserva exactamente los bytes');
    ac10_assert(($sidecar['sha256'] ?? '') === hash('sha256', $jpeg), 'sidecar contiene hash real');
    ac10_assert(($sidecar['bytes'] ?? -1) === strlen($jpeg), 'sidecar contiene bytes reales');
    ac10_assert(
        is_array($dimensions)
        && ($sidecar['width'] ?? 0) === $dimensions[0]
        && ($sidecar['height'] ?? 0) === $dimensions[1]
        && ($sidecar['dimensions']['width'] ?? 0) === $dimensions[0]
        && ($sidecar['dimensions']['height'] ?? 0) === $dimensions[1],
        'sidecar contiene dimensiones leídas del JPEG final'
    );
    ac10_assert(($sidecar['correlation_id'] ?? '') === $correlationId, 'sidecar final correlaciona la evidencia');
    ac10_assert(($sidecar['foto_id_final'] ?? 0) === 1004, 'sidecar final correlaciona fotos.id');
    $index = json_decode(
        (string)file_get_contents(foto_original_index_path($root)),
        true,
        512,
        JSON_THROW_ON_ERROR
    );
    ac10_assert(
        ($index['entries'][$correlationId] ?? null) === [
            'foto_id' => 1004,
            'path' => 'admin/fotos_originales/1004.jpg',
        ],
        'índice atómico apunta al JPEG final coherente'
    );

    // Un índice previo corrupto no se pisa silenciosamente.
    file_put_contents(foto_original_index_path($root), '{corrupt');
    $correlationId = 'ac10-corrupt-index';
    ac10_stage($stagingDir, $correlationId, $jpeg, ['foto_id' => $correlationId]);
    ac10_assert(
        ingest_photo_original(1005, $correlationId, '1', '15') === false,
        'índice previo corrupto impide declarar éxito'
    );
    ac10_assert(
        file_get_contents(foto_original_index_path($root)) === '{corrupt',
        'índice previo corrupto no se reemplaza perdiendo entradas'
    );
    ac10_assert(is_file($stagingDir . '/' . $correlationId . '.jpg'), 'índice corrupto conserva staging');
} finally {
    ac10_remove_tree($root);
}

echo "OK photo_evidence_ingest_ac10_test\n";
