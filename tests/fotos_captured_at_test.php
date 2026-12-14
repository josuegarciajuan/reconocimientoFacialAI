<?php
declare(strict_types=1);

/*
 * fotos_captured_at_test.php — orden de caras en la ficha del visitante.
 *
 * Comprueba sin BD:
 *   1. la extracción pura del instante de captura desde el nombre del fichero
 *      (mismo formato que extrae_datos de clasificadorV2.php);
 *   2. los contratos de código: la ficha ordena por captured_at DESC (con
 *      desempate estable por id DESC), la ingesta lo guarda y la migración es
 *      idempotente.
 */

require_once __DIR__ . '/../libs/fotos.php';

function fca_ok(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('FALLO: ' . $msg);
    }
    echo "OK: {$msg}\n";
}

/* 1. Parseo del nombre ------------------------------------------------ */
fca_ok(
    foto_captured_at_desde_nombre('12_2026-12-02_16:05:09_0_10.jpg') === '2026-12-02 16:05:09',
    'nombre canónico (offset 0)'
);
fca_ok(
    foto_captured_at_desde_nombre('C3_2026-12-02_16:05:09_30_10.jpg') === '2026-12-02 16:05:39',
    'suma los segundos de offset'
);
fca_ok(
    foto_captured_at_desde_nombre('cam_2026-12-02_16:05:09.500_0_1.jpg') === '2026-12-02 16:05:09',
    'ignora la fracción de segundo del token hora'
);
fca_ok(
    foto_captured_at_desde_nombre('cam_2026-12-01_10:00:00_0_a.jpg----cam_2026-12-02_16:05:09_0_b.jpg')
        === '2026-12-01 10:00:00',
    'en pares ---- toma el de entrada'
);
fca_ok(
    foto_captured_at_desde_nombre('cam_2026-12-02_16:05:09_0_10.jpg.hq') === '2026-12-02 16:05:09',
    'tolera sufijo .hq'
);
fca_ok(foto_captured_at_desde_nombre('persona.jpg') === null, 'nombre sin fecha -> null');
fca_ok(foto_captured_at_desde_nombre('cam_2026-12-02_16:05:09_abc_1.jpg') === null, 'offset no numérico -> null');
fca_ok(
    foto_captured_at_desde_nombre('/tmp/motor/caras/1/2/persona_2026-12-02_16:05:09_5_x.jpg')
        === '2026-12-02 16:05:14',
    'acepta ruta completa (basename)'
);

/* 2. Contratos de código ---------------------------------------------- */
$root = dirname(__DIR__);

$edit = (string)file_get_contents($root . '/admin/pages/visitantes/edit.php');
fca_ok(
    strpos($edit, 'ORDER BY COALESCE(f.captured_at, e.fecha_ini) DESC, f.id DESC') !== false,
    'la ficha ordena de más reciente a más antiguo con desempate estable'
);
fca_ok(
    strpos($edit, 'WHERE e.persona_id = ? AND c.local_id = ?') !== false,
    'el listado sigue acotado a la persona y su local'
);
fca_ok(
    strpos($edit, '"fecha"') !== false && strpos($edit, '$f["captured_at"]') !== false,
    'cada tarjeta muestra la captura real de su propia foto'
);
fca_ok(
    strpos($edit, 'ORDER BY e.id ASC') !== false,
    'las estancias conservan su orden para métricas y cabecera'
);

$clasificador = (string)file_get_contents($root . '/clasificadorV2.php');
fca_ok(
    strpos($clasificador, 'foto_captured_at_desde_nombre($elemento)') !== false,
    'la ingesta clásica guarda el instante de captura'
);
fca_ok(
    strpos($clasificador, 'captured_at) VALUES (?, ?, ?, ?)') !== false,
    'el INSERT de fotos incluye captured_at'
);

$avist = (string)file_get_contents($root . '/libs/avistamientos.php');
fca_ok(
    strpos($avist, '$captured_at') !== false && strpos($avist, 'COALESCE(captured_at, ?)') !== false,
    'la ingesta por sidecar guarda y completa captured_at'
);

$sql = (string)file_get_contents($root . '/sql/2026-12-14-fotos-captured-at.sql');
fca_ok(strpos($sql, "column_name = 'captured_at'") !== false, 'migración idempotente añade la columna');
fca_ok(strpos($sql, 'idx_fotos_estancia_captured') !== false, 'migración crea el índice de orden');
fca_ok(strpos($sql, 'UPDATE') === false, 'migración no inventa fechas: el backfill decide por prioridad');

$tool = (string)file_get_contents($root . '/tools/backfill_fotos_captured_at.php');
fca_ok(strpos($tool, 'foto_captured_at_desde_nombre') !== false, 'backfill prioriza el nombre del fichero');
fca_ok(strpos($tool, 'a.ts_ini') !== false && strpos($tool, 'e.fecha_ini') !== false, 'backfill tiene respaldos avistamiento y estancia');

echo "fotos_captured_at_test.php: OK\n";
