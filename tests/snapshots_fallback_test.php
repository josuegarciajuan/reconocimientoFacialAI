<?php
declare(strict_types=1);

/*
 * snapshots_fallback_test.php — V4.3/T06 (D4): respaldo de miniaturas.
 * Comprueba contratos puros sin BD ni datos reales.
 */

$root = dirname(__DIR__);
require_once $root . '/libs/snapshots.php';

function check_sf(bool $cond, string $msg): void
{
    if (!$cond) {
        fwrite(STDERR, "FALLO: $msg\n");
        exit(1);
    }
    echo "OK: $msg\n";
}

$id = 999999998;
check_sf(snapshot_abs($id) === snapshot_dir() . "/" . $id . ".jpg",
    'snapshot_abs usa el directorio de snapshots');
$info = snapshot_info($id);
check_sf($info['existe'] === false && $info['edad'] === -1,
    'snapshot inexistente: existe=false y edad=-1');
check_sf(snapshot_ancho() >= 160, 'snapshot_ancho mínimo razonable');

$ref = file_get_contents($root . '/tools/snapshots_refresh.php');
check_sf(strpos($ref, 'RF_SNAP_FALLBACK_AGE_S') !== false,
    'snapshots_refresh usa RF_SNAP_FALLBACK_AGE_S');
check_sf(strpos($ref, '?: 300') !== false,
    'respaldo por defecto a 300 s');
$timer = file_get_contents($root . '/deploy/systemd/rf-snapshots.timer');
check_sf(strpos($timer, 'OnUnitActiveSec=300') !== false,
    'timer de respaldo cada 5 min');
$svc = file_get_contents($root . '/deploy/systemd/rf-snapshots.service');
check_sf(strpos($svc, 'snapshots_refresh.php') !== false,
    'servicio ejecuta snapshots_refresh.php');

echo "snapshots_fallback_test.php: OK\n";
