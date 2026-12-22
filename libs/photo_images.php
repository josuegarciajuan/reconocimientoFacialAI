<?php

declare(strict_types=1);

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

/** Dimensiones reales (width, height) de un JPEG, o null si no se puede leer. */
function foto_original_dimensions(string $path): ?array
{
    $info = @getimagesize($path);
    if (is_array($info) && ($info[0] ?? 0) > 0 && ($info[1] ?? 0) > 0) {
        return [(int)$info[0], (int)$info[1]];
    }
    return null;
}

/**
 * Registra correlation_id -> ubicacion final de la evidencia (atómico).
 *
 * V4.9: admite llamarse con el lock del indice ya tomado (`$conBloqueo=false`)
 * para que la ingesta serialice movimiento + sidecar + indice bajo un unico
 * flock sin doble bloqueo (flock no es reentrante entre dos fopen del mismo
 * proceso).
 */
function foto_original_index_set(string $root, string $correlation_id,
                                 int $foto_id, string $target,
                                 bool $conBloqueo = true): bool
{
    $idx = foto_original_index_path($root);
    $dir = dirname($idx);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true) && !is_dir($dir)) {
        return false;
    }
    $lock = false;
    if ($conBloqueo) {
        $lock = @fopen($idx . '.lock', 'c');
        if ($lock === false) {
            return false;
        }
        if (!@flock($lock, LOCK_EX)) {
            fclose($lock);
            return false;
        }
    }
    try {
        $entries = [];
        if (file_exists($idx)) {
            if (!is_file($idx)) {
                return false;
            }
            $raw = @file_get_contents($idx);
            if ($raw === false) {
                return false;
            }
            try {
                $data = json_decode($raw, true, 512, JSON_THROW_ON_ERROR);
            } catch (JsonException) {
                return false;
            }
            if (!is_array($data) || !is_array($data['entries'] ?? null)) {
                return false;
            }
            $entries = $data['entries'];
        }

        $rootPrefix = rtrim($root, '/') . '/';
        if (!str_starts_with($target, $rootPrefix)) {
            return false;
        }
        $rel = substr($target, strlen($rootPrefix));
        $expected = ['foto_id' => $foto_id, 'path' => $rel];
        $entries[$correlation_id] = $expected;
        if (count($entries) > 4096) {
            $entries = array_slice($entries, -4096, null, true);
        }
        try {
            $encoded = json_encode(
                ['entries' => $entries],
                JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE
            );
        } catch (JsonException) {
            return false;
        }
        if (!foto_original_atomic_write($idx, $encoded)) {
            return false;
        }

        $readback = @file_get_contents($idx);
        if ($readback === false) {
            return false;
        }
        try {
            $verified = json_decode($readback, true, 512, JSON_THROW_ON_ERROR);
        } catch (JsonException) {
            return false;
        }
        return is_array($verified)
            && ($verified['entries'][$correlation_id] ?? null) === $expected;
    } finally {
        if ($lock !== false) {
            @flock($lock, LOCK_UN);
            fclose($lock);
        }
    }
}

/** Escribe un archivo en el mismo directorio y lo publica mediante rename atómico. */
function foto_original_atomic_write(string $path, string $contents): bool
{
    $dir = dirname($path);
    if (!is_dir($dir)) {
        return false;
    }
    $tmp = @tempnam($dir, '.' . basename($path) . '.tmp.');
    if ($tmp === false) {
        return false;
    }
    try {
        $written = @file_put_contents($tmp, $contents, LOCK_EX);
        if ($written !== strlen($contents)) {
            return false;
        }
        if (function_exists('fsync')) {
            $handle = @fopen($tmp, 'rb');
            if ($handle === false) {
                return false;
            }
            $synced = @fsync($handle);
            fclose($handle);
            if (!$synced) {
                return false;
            }
        }
        return @rename($tmp, $path);
    } finally {
        if (file_exists($tmp)) {
            @unlink($tmp);
        }
    }
}

/**
 * Devuelve metadata leída del JPEG real.
 *
 * @return array{sha256: string, bytes: int, width: int, height: int}|null
 */
function foto_original_jpeg_metadata(string $path): ?array
{
    if (!is_file($path)) {
        return null;
    }
    clearstatcache(true, $path);
    $bytes = @filesize($path);
    $sha256 = @hash_file('sha256', $path);
    $dimensions = foto_original_dimensions($path);
    if (!is_int($bytes) || $bytes <= 0 || !is_string($sha256)
            || strlen($sha256) !== 64 || $dimensions === null) {
        return null;
    }
    return [
        'sha256' => $sha256,
        'bytes' => $bytes,
        'width' => $dimensions[0],
        'height' => $dimensions[1],
    ];
}

/** @return array<string, mixed>|null */
function foto_original_json_read(string $path): ?array
{
    if (!is_file($path)) {
        return null;
    }
    $raw = @file_get_contents($path);
    if ($raw === false) {
        return null;
    }
    try {
        $data = json_decode($raw, true, 512, JSON_THROW_ON_ERROR);
    } catch (JsonException) {
        return null;
    }
    return is_array($data) && !array_is_list($data) ? $data : null;
}

/** Comprueba que identificadores presentes en el sidecar no contradigan la ingesta. */
function foto_original_sidecar_matches(array $data, string $correlation_id, int $foto_id): bool
{
    foreach (['foto_id', 'identificador_unico', 'correlation_id'] as $field) {
        if (array_key_exists($field, $data)
                && (string)$data[$field] !== $correlation_id) {
            return false;
        }
    }
    return !array_key_exists('foto_id_final', $data)
        || (int)$data['foto_id_final'] === $foto_id;
}

/** Publica el frame nativo solo si JPEG, sidecar e índice superan readback. */
function ingest_photo_original(int $foto_id, string $correlation_id, string $local_id, string $camera_id): bool
{
    if ($foto_id <= 0) {
        return false;
    }
    try {
        $source = foto_original_staging_path($local_id, $camera_id, $correlation_id);
    } catch (InvalidArgumentException) {
        return false;
    }
    $sourceSidecar = $source . '.json';
    if (!is_file($source) || !is_file($sourceSidecar)) {
        // El sidecar puede llegar antes que el JPEG. Ninguna mitad se consume.
        return false;
    }
    $dir = dirname(foto_original_path($foto_id));
    if (!is_dir($dir) && !@mkdir($dir, 0755, true) && !is_dir($dir)) {
        return false;
    }
    $target = foto_original_path($foto_id);
    $idx = foto_original_index_path(RUTA_PROYECTO);
    $indexDir = dirname($idx);
    if (!is_dir($indexDir) && !@mkdir($indexDir, 0775, true) && !is_dir($indexDir)) {
        return false;
    }
    $lock = @fopen($idx . '.lock', 'c');
    if ($lock === false) {
        return false;
    }
    if (!@flock($lock, LOCK_EX)) {
        fclose($lock);
        return false;
    }
    try {
        // Validar de nuevo bajo lock evita TOCTOU entre la detección y el copy.
        $sourceMetadata = foto_original_jpeg_metadata($source);
        $sourceData = foto_original_json_read($sourceSidecar);
        if ($sourceMetadata === null || $sourceData === null
                || !foto_original_sidecar_matches(
                    $sourceData,
                    $correlation_id,
                    $foto_id
                )) {
            return false;
        }

        if (is_file($target)) {
            $targetMetadata = foto_original_jpeg_metadata($target);
            if ($targetMetadata === null || $targetMetadata !== $sourceMetadata) {
                return false;
            }
        } else {
            $jpeg = @file_get_contents($source);
            if ($jpeg === false || strlen($jpeg) !== $sourceMetadata['bytes']
                    || hash('sha256', $jpeg) !== $sourceMetadata['sha256']
                    || !foto_original_atomic_write($target, $jpeg)) {
                return false;
            }
            @chmod($target, 0644);
        }

        $finalMetadata = foto_original_jpeg_metadata($target);
        if ($finalMetadata === null || $finalMetadata !== $sourceMetadata) {
            return false;
        }
        $sidecarTarget = $target . '.json';
        $existingData = foto_original_json_read($sidecarTarget);
        if (is_file($sidecarTarget) && ($existingData === null
                || !foto_original_sidecar_matches(
                    $existingData,
                    $correlation_id,
                    $foto_id
                ))) {
            return false;
        }

        $data = array_merge($existingData ?? [], $sourceData);
        $data['identificador_unico'] = $correlation_id;
        $data['correlation_id'] = $correlation_id;
        $data['foto_id_final'] = $foto_id;
        $data['sha256'] = $finalMetadata['sha256'];
        $data['bytes'] = $finalMetadata['bytes'];
        $data['width'] = $finalMetadata['width'];
        $data['height'] = $finalMetadata['height'];
        $data['dimensions'] = [
            'width' => $finalMetadata['width'],
            'height' => $finalMetadata['height'],
        ];
        if (!isset($data['evidence_version'])) {
            $data['evidence_version'] = 1;
        }
        try {
            $encodedSidecar = json_encode(
                $data,
                JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE
            );
        } catch (JsonException) {
            return false;
        }
        if (!foto_original_atomic_write($sidecarTarget, $encodedSidecar)) {
            return false;
        }
        @chmod($sidecarTarget, 0644);

        $sidecarReadback = foto_original_json_read($sidecarTarget);
        if ($sidecarReadback === null
                || ($sidecarReadback['sha256'] ?? null) !== $finalMetadata['sha256']
                || ($sidecarReadback['bytes'] ?? null) !== $finalMetadata['bytes']
                || ($sidecarReadback['width'] ?? null) !== $finalMetadata['width']
                || ($sidecarReadback['height'] ?? null) !== $finalMetadata['height']
                || ($sidecarReadback['dimensions']['width'] ?? null) !== $finalMetadata['width']
                || ($sidecarReadback['dimensions']['height'] ?? null) !== $finalMetadata['height']
                || !foto_original_sidecar_matches(
                    $sidecarReadback,
                    $correlation_id,
                    $foto_id
                )) {
            return false;
        }

        if (!foto_original_index_set(
            RUTA_PROYECTO,
            $correlation_id,
            $foto_id,
            $target,
            false
        )) {
            return false;
        }

        // Solo el índice verificado compromete la operación y permite consumir staging.
        if (!@unlink($sourceSidecar) || !@unlink($source)) {
            return false;
        }
        return true;
    } finally {
        @flock($lock, LOCK_UN);
        fclose($lock);
    }
}
