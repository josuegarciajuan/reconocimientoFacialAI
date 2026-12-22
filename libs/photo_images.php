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
 * Registra correlation_id -> ubicacion final de la evidencia (atomico).
 *
 * V4.9: admite llamarse con el lock del indice ya tomado (`$conBloqueo=false`)
 * para que la ingesta serialice movimiento + sidecar + indice bajo un unico
 * flock sin doble bloqueo (flock no es reentrante entre dos fopen del mismo
 * proceso).
 */
function foto_original_index_set(string $root, string $correlation_id,
                                 int $foto_id, string $target,
                                 bool $conBloqueo = true): void
{
    $idx = foto_original_index_path($root);
    $dir = dirname($idx);
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    $lock = false;
    if ($conBloqueo) {
        $lock = @fopen($idx . '.lock', 'c');
        if ($lock !== false) {
            @flock($lock, LOCK_EX);
        }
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
        // V4.9: NO se borra el sidecar. Puede ser una carrera sidecar-antes-de-
        // JPEG (el JPEG llega un instante después) o un huérfano que debe
        // archivarse con manifest (nunca perderse silenciosamente).
        return false;
    }
    $dir = dirname(foto_original_path($foto_id));
    if (!is_dir($dir)) {
        @mkdir($dir, 0755, true);
    }
    $target = foto_original_path($foto_id);
    // V4.9: un único flock del índice serializa movimiento + sidecar + índice
    // (evita carreras de ingesta concurrente y de actualización de mejor foto).
    $idx = foto_original_index_path(RUTA_PROYECTO);
    $lock = @fopen($idx . '.lock', 'c');
    if ($lock !== false) {
        @flock($lock, LOCK_EX);
    }
    try {
        $src_sha = @hash_file('sha256', $source);
        $src_bytes = @filesize($source);
        if (is_file($target)) {
            $dst_sha = @hash_file('sha256', $target);
            if ($dst_sha !== false && $src_sha !== false
                    && $dst_sha !== $src_sha) {
                // Nunca sobrescribir un destino con contenido distinto.
                return false;
            }
            // Mismo contenido: el destino ya es correcto; consumir staging.
            @unlink($source);
        } else {
            // rename atómico (mismo fs); si falla, copiar a temporal + rename.
            if (!@rename($source, $target)) {
                $tmp = $target . '.tmp.' . getmypid();
                if (!@copy($source, $tmp) || !@rename($tmp, $target)) {
                    @unlink($tmp);
                    return false;
                }
                @unlink($source);
            }
            @chmod($target, 0644);
        }
        $dims = foto_original_dimensions($target);
        // Sidecar: staging .jpg.json -> final .json enriquecido con
        // trazabilidad (correlation_id, foto_id, hash, bytes, dimensiones,
        // evidence_version). Se publica con write-tmp + rename atómico.
        $sc_src = $source . '.json';
        $sc_dst = $target . '.json';
        $data = [];
        if (is_file($sc_dst)) {
            $prev = @json_decode((string)@file_get_contents($sc_dst), true);
            if (is_array($prev)) {
                $data = $prev;
            }
        }
        if (is_file($sc_src)) {
            $new = @json_decode((string)@file_get_contents($sc_src), true);
            if (is_array($new)) {
                $data = array_merge($data, $new);
            }
        }
        $data['identificador_unico'] = $correlation_id;
        $data['correlation_id'] = $correlation_id;
        $data['foto_id_final'] = $foto_id;
        if ($src_sha !== false) {
            $data['sha256'] = $src_sha;
        }
        if ($src_bytes !== false) {
            $data['bytes'] = (int)$src_bytes;
        }
        if ($dims !== null) {
            $data['width'] = $dims[0];
            $data['height'] = $dims[1];
            $data['dimensions'] = ['width' => $dims[0], 'height' => $dims[1]];
        }
        if (!isset($data['evidence_version'])) {
            $data['evidence_version'] = 1;
        }
        $sc_tmp = $sc_dst . '.tmp.' . getmypid();
        if (@file_put_contents($sc_tmp, json_encode($data, JSON_UNESCAPED_UNICODE)) !== false
                && @rename($sc_tmp, $sc_dst)) {
            @chmod($sc_dst, 0644);
            if (is_file($sc_src)) {
                @unlink($sc_src);
            }
        } else {
            @unlink($sc_tmp);
        }
        foto_original_index_set(RUTA_PROYECTO, $correlation_id, $foto_id,
                                $target, false);
        return true;
    } finally {
        if ($lock !== false) {
            @flock($lock, LOCK_UN);
            @fclose($lock);
        }
    }
}
