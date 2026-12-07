<?php
declare(strict_types=1);

/*
 * panel_helpers_test.php — comprobaciones ligeras de los helpers del panel.
 *
 * No toca la base de datos ni datos reales. Verifica contratos puros:
 *   - snapshots: rutas y estado de un snapshot inexistente.
 *   - face_thumb: cadena vacía para una foto sin fichero.
 *   - filtros/planos: funciones disponibles.
 */

$root = dirname(__DIR__);
require_once $root . '/libs/snapshots.php';
require_once $root . '/libs/face_thumb.php';

function check(bool $cond, string $msg): void
{
    if (!$cond) {
        fwrite(STDERR, "FALLO: $msg\n");
        exit(1);
    }
    echo "OK: $msg\n";
}

$id = 999999999;

$info = snapshot_info($id);
check(is_array($info) && isset($info['existe'], $info['mtime'], $info['edad'], $info['url'], $info['abs']), 'snapshot_info devuelve contrato completo');
check($info['existe'] === false, 'snapshot inexistente marcado como tal');
check($info['mtime'] === 0 && $info['edad'] === -1, 'snapshot inexistente: mtime 0 y edad -1');
check(snapshot_rel($id) === 'fotos_camara/' . $id . '.jpg', 'snapshot_rel usa .jpg');
check(snapshot_ancho() >= 160, 'snapshot_ancho tiene un mínimo razonable');

$html = rf_face_thumb($id);
check($html === '', 'rf_face_thumb sin fichero devuelve cadena vacía');

$html2 = rf_face_thumb($id, '', '', '', false);
check($html2 === '<span class="text-xs text-gray-500">—</span>', 'rf_face_thumb sin fichero y solo_si_existe=false devuelve guion');

check(function_exists('rf_js_quote'), 'rf_js_quote disponible');
check(rf_js_quote("a'b") === "a\\&#039;b", 'rf_js_quote escapa comillas simples');

echo "panel_helpers_test.php: OK\n";
