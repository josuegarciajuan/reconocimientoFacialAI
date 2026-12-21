<?php

/** Staging path written by Python before the PHP row exists. */
function foto_original_staging_path(string $local_id, string $camera_id, string $correlation_id): string
{
    foreach ([$local_id, $camera_id, $correlation_id] as $part) {
        if ($part === '' || preg_match('/[^A-Za-z0-9_.-]/', $part)) {
            throw new InvalidArgumentException('Componente de evidencia no válido');
        }
    }
    return rtrim(RUTA_PROYECTO, '/') . '/motor/photo_evidence/' . $local_id . '/' .
        $camera_id . '/' . $correlation_id . '.jpg';
}

function foto_original_path(int $foto_id): string
{
    return rtrim(RUTA_PROYECTO, '/') . '/admin/fotos_originales/' . $foto_id . '.jpg';
}

function foto_original_existe(int $foto_id): bool
{
    return $foto_id > 0 && is_file(foto_original_path($foto_id));
}

function foto_original_url(int $foto_id): string
{
    return foto_original_existe($foto_id) ? './fotos_originales/' . $foto_id . '.jpg' : '';
}

/** Ruta del indice acotado correlation_id -> ubicacion final (V4.7 B04). */
function foto_original_index_path(string $root): string
{
    return rtrim($root, '/') . '/motor/photo_evidence/final_index.json';
}

/** Registra correlation_id -> ubicacion final de la evidencia (atomico). */
function foto_original_index_set(string $root, string $correlation_id,
                                 int $foto_id, string $target): void
{
    $idx = foto_original_index_path($root);
    $dir = dirname($idx);
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    $lock = @fopen($idx . '.lock', 'c');
    if ($lock !== false) {
        @flock($lock, LOCK_EX);
    }
    $entries = [];
    if (is_file($idx)) {
        $data = @json_decode((string)@file_get_contents($idx), true);
        if (is_array($data) && is_array($data['entries'] ?? null)) {
            $entries = $data['entries'];
        }
    }
    $rel = ltrim(str_replace(rtrim($root, '/') . '/', '', $target), '/');
    $entries[$correlation_id] = ['foto_id' => $foto_id, 'path' => $rel];
    if (count($entries) > 4096) {
        $entries = array_slice($entries, -4096, null, true);
    }
    $tmp = $idx . '.tmp.' . getmypid();
    @file_put_contents($tmp, json_encode(['entries' => $entries],
                                         JSON_UNESCAPED_UNICODE));
    @rename($tmp, $idx);
    if ($lock !== false) {
        @flock($lock, LOCK_UN);
        @fclose($lock);
    }
}

/** Publishes the native-resolution frame once `fotos.id` is available. */
function ingest_photo_original(int $foto_id, string $correlation_id, string $local_id, string $camera_id): bool
{
    try {
        $source = foto_original_staging_path($local_id, $camera_id, $correlation_id);
    } catch (InvalidArgumentException $e) {
        return false;
    }
    if (!is_file($source) || filesize($source) <= 0) {
        // V4.7 B04: sin JPEG no debe quedar un sidecar .jpg.json huerfano.
        if (is_file($source . '.json')) {
            @unlink($source . '.json');
        }
        return false;
    }
    $dir = dirname(foto_original_path($foto_id));
    if (!is_dir($dir)) {
        @mkdir($dir, 0755, true);
    }
    $target = foto_original_path($foto_id);
    if (!@rename($source, $target)) {
        return false;
    }
    @chmod($target, 0644);
    // V4.7 B04: mover el sidecar de evidencia junto al JPEG final (evita
    // sidecars huerfanos en motor/photo_evidence) y enriquecerlo.
    $sc_src = $source . '.json';
    $sc_dst = $target . '.json';
    if (is_file($sc_src)) {
        $data = @json_decode((string)@file_get_contents($sc_src), true);
        if (!is_array($data)) {
            $data = [];
        }
        $data['identificador_unico'] = $correlation_id;
        $data['foto_id_final'] = $foto_id;
        if (@file_put_contents($sc_dst, json_encode($data, JSON_UNESCAPED_UNICODE)) !== false) {
            @chmod($sc_dst, 0644);
            @unlink($sc_src);
        }
    }
    foto_original_index_set(RUTA_PROYECTO, $correlation_id, $foto_id, $target);
    return true;
}
