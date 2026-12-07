<?php
declare(strict_types=1);

/*
 * export_db.php — snapshot JSON de identidad/avistamientos/cruces (SOLO LECTURA).
 *
 * Lo ejecuta la campaña de recall en producción por SSH:
 *     php tools/campania/export_db.php > db_snapshot.json
 *
 * Reglas:
 * - No escribe en la BD ni en el motor.
 * - Todas las fechas salen como epoch (UNIX_TIMESTAMP) para que la correlación
 *   no dependa de zonas horarias ni de formatos.
 * - No imprime credenciales ni rutas internas del .env.
 */

if (PHP_SAPI !== "cli") {
    exit(1);
}

require_once __DIR__ . "/../../config/rutas.php";
require_once __DIR__ . "/../../libs/db.php";

function rows(string $sql): array
{
    try {
        return DB::select($sql);
    } catch (Throwable $e) {
        return [];
    }
}

function epoch_cols(array $rows, array $cols): array
{
    $out = [];
    foreach ($rows as $r) {
        foreach ($cols as $c) {
            if (array_key_exists($c, $r) && $r[$c] !== null) {
                $r[$c] = (float)$r[$c];
            }
        }
        $out[] = $r;
    }
    return $out;
}

$personas = rows(
    "SELECT id, cod_interno, nombre, estado, fusionada_en, posible_duplicado_de,
            UNIX_TIMESTAMP(created) AS created
     FROM personas"
);

$camaras = rows("SELECT id, descripcion, local_id FROM camaras WHERE sistema = 0");

$lineas = rows(
    "SELECT id, camara_id, nombre, x1, y1, x2, y2, eliminada FROM lineas"
);

$avistamientos = epoch_cols(rows(
    "SELECT id, local_id, camara_id, event_id, track_key, persona_id, estado,
            n_frames, n_caras, mejor_lado_px, mejor_nitidez, mejor_faceness,
            pose_mejor, calidad, UNIX_TIMESTAMP(ts_ini) AS ts_ini,
            UNIX_TIMESTAMP(ts_fin) AS ts_fin
     FROM avistamientos"
), ["ts_ini", "ts_fin"]);

$estancias = epoch_cols(rows(
    "SELECT id, persona_id, camara_id, avistamiento_id,
            UNIX_TIMESTAMP(fecha_ini) AS fecha_ini,
            UNIX_TIMESTAMP(fecha_fin) AS fecha_fin
     FROM estancias"
), ["fecha_ini", "fecha_fin"]);

$fotos = epoch_cols(rows(
    "SELECT id, estancia_id, avistamiento_id, es_portada,
            UNIX_TIMESTAMP(created) AS created
     FROM fotos"
), ["created"]);

$cruces = epoch_cols(rows(
    "SELECT id, linea_id, direccion, x_cruce, y_cruce,
            UNIX_TIMESTAMP(fecha) AS ts
     FROM cruces_lineas"
), ["ts"]);

echo json_encode([
    "generated_at" => time(),
    "personas" => $personas,
    "camaras" => $camaras,
    "lineas" => $lineas,
    "avistamientos" => $avistamientos,
    "estancias" => $estancias,
    "fotos" => $fotos,
    "cruces" => $cruces,
], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
