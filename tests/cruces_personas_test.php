<?php

/*
 * Test de la lógica pura de asociación cruce ↔ persona (libs/cruces_personas.php).
 * No toca BD: ejercita geometría de cajas, parseo de tiempos y la expresión de
 * persona efectiva.
 * Ejecutar: php tests/cruces_personas_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/cruces_personas.php";

$fallos = 0;
$total = 0;

function ok(bool $cond, string $msg): void
{
    global $fallos, $total;
    $total++;
    if ($cond) {
        echo "PASS  $msg\n";
    } else {
        $fallos++;
        echo "FAIL  $msg\n";
    }
}

// --- 1. caja válida ---
ok(cruces_caja_valida(0.1, 0.1, 0.5, 0.9), "1. caja normal válida");
ok(!cruces_caja_valida(0.5, 0.1, 0.1, 0.9), "1. x2<x1 inválida");
ok(!cruces_caja_valida(null, 0.1, 0.5, 0.9), "1. null inválida");
ok(!cruces_caja_valida(0.1, 0.1, 0.1, 0.9), "1. ancho cero inválida");

// --- 2. centro dentro de la caja ---
$caja = [0.2, 0.2, 0.8, 0.9];
ok(cruces_centro_en_caja(0.5, 0.5, $caja[0], $caja[1], $caja[2], $caja[3], 0.0),
    "2. centro dentro");
ok(!cruces_centro_en_caja(0.05, 0.5, $caja[0], $caja[1], $caja[2], $caja[3], 0.0),
    "2. centro fuera sin margen");
ok(cruces_centro_en_caja(0.05, 0.5, $caja[0], $caja[1], $caja[2], $caja[3], 0.30),
    "2. centro fuera entra con margen amplio");
ok(!cruces_centro_en_caja(0.05, 0.5, $caja[0], $caja[1], $caja[2], $caja[3], 0.10),
    "2. centro muy a la izquierda no entra con margen 10%");

// --- 3. caja corporal de una fila ---
$fila = ["body_x1_norm" => 0.1, "body_y1_norm" => 0.2, "body_x2_norm" => 0.6, "body_y2_norm" => 0.9];
$cb = cruces_caja_corporal($fila);
ok(is_array($cb) && $cb["x2"] === 0.6, "3. caja corporal válida");
ok(cruces_caja_corporal(["body_x1_norm" => null]) === null, "3. caja corporal incompleta -> null");

// --- 4. epoch del cruce ---
ok(cruces_epoch_cruce(["capture_ts" => "2026-12-09 10:00:00.500", "fecha" => "2026-12-09 09:00:00"]) === (float)strtotime("2026-12-09 10:00:00.500"),
    "4. usa capture_ts si existe");
ok(cruces_epoch_cruce(["capture_ts" => null, "fecha" => "2026-12-09 09:00:00"]) === (float)strtotime("2026-12-09 09:00:00"),
    "4. cae a fecha");
ok(cruces_epoch_cruce(["capture_ts" => null, "fecha" => ""]) === null, "4. sin fecha -> null");

// --- 5. persona efectiva (expresión SQL) ---
$sql = cruces_persona_efectiva_sql();
ok(str_contains($sql, "asociacion_bloqueada = 1") && str_contains($sql, "COALESCE(av.persona_id, cl.persona_id)"),
    "5. persona efectiva prioriza manual y usa COALESCE");

echo "\n$total comprobaciones, $fallos fallos\n";
exit($fallos === 0 ? 0 : 1);
