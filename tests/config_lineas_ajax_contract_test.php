<?php
declare(strict_types=1);

/*
 * config_lineas_ajax_contract_test.php — el editor de líneas debe usar una
 * ruta AJAX propia y no chocar con el calibrador Templar (a=20).
 *
 * No necesita BD ni navegador.
 */

$root = dirname(__DIR__);
$ajax = (string)file_get_contents($root . '/admin/pages/config/acciones_ajax.php');
$js = (string)file_get_contents($root . '/admin/pages/config/javascript.php');

function exige(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('CONTRATO ROTO: ' . $msg);
    }
    echo "OK: $msg\n";
}

preg_match_all('/^\s*case\s+"(\d+)"\s*:/m', $ajax, $coincidencias);
$rutas = $coincidencias[1] ?? [];
$cuenta = array_count_values($rutas);

exige(($cuenta['19'] ?? 0) === 1, 'guardado de líneas usa la ruta propia a=19 una sola vez');
exige(($cuenta['20'] ?? 0) === 1, 'Templar conserva a=20 sin otra rama que lo eclipse');
exige(strpos($ajax, 'case "19": // guardar todas las líneas') !== false, 'a=19 es el guardado de líneas');
exige(strpos($ajax, 'case "20": // iniciar ritual del calibrador') !== false, 'a=20 sigue siendo Templar');

$guardarInicio = strpos($js, 'function TrazadorGuardar()');
$guardar = $guardarInicio === false ? '' : substr($js, $guardarInicio, 2500);
exige(strpos($guardar, 'acciones_ajax.php?a=19') !== false, 'el editor de líneas envía el guardado a a=19');

$templarInicio = strpos($js, 'function TemplarIniciar()');
$templar = $templarInicio === false ? '' : substr($js, $templarInicio, 2500);
exige(strpos($templar, 'acciones_ajax.php?a=20') !== false, 'Templar sigue iniciando sus rituales por a=20');

echo "config_lineas_ajax_contract_test.php: OK\n";
