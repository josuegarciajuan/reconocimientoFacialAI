<?php

/*
 * Salud de la ingesta a BD (clasificadorV2.php).
 *
 * El 2026-12-10 el clasificador quedó vivo pero sin guardar nada durante horas
 * (conexión MySQL muerta tras `wait_timeout`): las caras se acumulaban en
 * `motor/caras/` y el listado salía vacío sin que nadie se enterara.
 *
 * Aquí vive la comprobación que usa el diagnóstico del panel: si hay caras
 * pendientes de ingesta con antigüedad suficiente y la BD no ha recibido
 * estancias nuevas en ese tiempo, la ingesta está bloqueada.
 *
 * `ingesta_estado()` es PURA (sin BD ni disco) para poder testearla.
 */

/** Antigüedad (s) de la cara pendiente más vieja para considerarla atascada. */
const INGESTA_UMBRAL_SEGS = 600;

/**
 * Estado de la ingesta a partir de señales ya recogidas.
 *
 * @param int      $pendientes        Caras esperando en motor/caras/.
 * @param int      $masAntiguoTs      mtime de la cara pendiente más antigua (0 = ninguna).
 * @param int|null $ultimaEstanciaTs  `created` de la última estancia ingerida (null = nunca).
 * @param int      $ahora            Instante actual (time()).
 * @param int      $umbralSegs       Antigüedad mínima para alertar.
 * @return array{nivel:string,mensaje:string,antiguedad:int}
 *         nivel ∈ 'ok' | 'aviso' | 'alerta'.
 */
function ingesta_estado(
    int $pendientes,
    int $masAntiguoTs,
    ?int $ultimaEstanciaTs,
    int $ahora,
    int $umbralSegs = INGESTA_UMBRAL_SEGS
): array {
    if ($pendientes <= 0 || $masAntiguoTs <= 0) {
        return [
            'nivel' => 'ok',
            'mensaje' => 'No hay caras pendientes de ingesta.',
            'antiguedad' => 0,
        ];
    }

    $antiguedad = max(0, $ahora - $masAntiguoTs);
    if ($antiguedad < $umbralSegs) {
        return [
            'nivel' => 'ok',
            'mensaje' => $pendientes . ' cara(s) en cola, la más antigua de hace ' . $antiguedad . ' s.',
            'antiguedad' => $antiguedad,
        ];
    }

    // Hay una cara vieja en cola: solo es problema si la BD tampoco avanza.
    $bdParada = $ultimaEstanciaTs === null || ($ahora - $ultimaEstanciaTs) >= $umbralSegs;
    if (!$bdParada) {
        return [
            'nivel' => 'aviso',
            'mensaje' => $pendientes . ' cara(s) en cola (la más antigua de hace ' . $antiguedad
                . ' s), pero la BD sigue recibiendo estancias.',
            'antiguedad' => $antiguedad,
        ];
    }

    $sinBd = $ultimaEstanciaTs === null
        ? 'nunca se ha registrado una estancia'
        : 'la última estancia es de hace ' . ($ahora - $ultimaEstanciaTs) . ' s';

    return [
        'nivel' => 'alerta',
        'mensaje' => 'Ingesta bloqueada: ' . $pendientes . ' cara(s) sin procesar (la más antigua de hace '
            . $antiguedad . ' s) y ' . $sinBd . '. Revisa rf-clasificador.',
        'antiguedad' => $antiguedad,
    ];
}

/**
 * Recorre `motor/caras/` y cuenta las caras pendientes y la más antigua.
 *
 * Ignora los subárboles que el daemon no procesa (`sinclasificar*`, `aux`,
 * `inicial`), igual que `clasificadorV2.php`. El recorrido es acotado para no
 * castigar al panel si la cola es enorme.
 *
 * @param string $raiz Raíz de motor/caras (con o sin barra final).
 * @param int    $max  Nº máximo de ficheros a inspeccionar.
 * @return array{total:int,mas_antiguo:int}
 */
function ingesta_escanear_pendientes(string $raiz, int $max = 5000): array
{
    $ignorar = ['sinclasificar', 'sinclasificar_videos', 'sinclasificar_bck_haycarasde2022', 'aux', 'inicial'];
    $total = 0;
    $mas_antiguo = 0;
    $pendientes = [$raiz];

    while ($pendientes && $total < $max) {
        $dir = array_pop($pendientes);
        if (!is_dir($dir)) {
            continue;
        }
        $handle = @opendir($dir);
        if (!$handle) {
            continue;
        }
        while (($elemento = readdir($handle)) !== false) {
            if ($elemento === '.' || $elemento === '..') {
                continue;
            }
            $ruta = rtrim($dir, '/') . '/' . $elemento;
            if (is_dir($ruta)) {
                // Los directorios ignorados solo aparecen en el primer nivel.
                if (dirname($ruta) === rtrim($raiz, '/') && in_array($elemento, $ignorar, true)) {
                    continue;
                }
                $pendientes[] = $ruta;
                continue;
            }
            $total++;
            $mtime = @filemtime($ruta);
            $mtime = $mtime === false ? 0 : (int)$mtime;
            if ($mtime > 0 && ($mas_antiguo === 0 || $mtime < $mas_antiguo)) {
                $mas_antiguo = $mtime;
            }
            if ($total >= $max) {
                break;
            }
        }
        closedir($handle);
    }

    return ['total' => $total, 'mas_antiguo' => $mas_antiguo];
}

/**
 * `created` de la última estancia ingerida en las cámaras de un local.
 * null si nunca hubo ninguna (o si la consulta falla).
 */
function ingesta_ultima_estancia_ts(int $local_id): ?int
{
    try {
        $row = DB::selectOne(
            'SELECT MAX(e.created) AS ultima FROM estancias e
              JOIN camaras c ON c.id = e.camara_id
             WHERE c.local_id = ?',
            [$local_id]
        );
    } catch (Throwable $e) {
        return null;
    }
    $ultima = (string)($row['ultima'] ?? '');
    $ts = $ultima !== '' ? strtotime($ultima) : false;
    return $ts === false ? null : (int)$ts;
}
