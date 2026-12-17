<?php

declare(strict_types=1);

/*
 * evidencia_estados_test.php — V3/F8: estados de evidencia en sidecar/legado.
 *
 * No toca MySQL: prueba las funciones puras de libs/avistamientos.php.
 * Ejecutar: php tests/evidencia_estados_test.php   (exit 0 = OK)
 */

require_once __DIR__ . "/../libs/avistamientos.php";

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

ok(count(AVIST_EVIDENCE_STATES) === 9, "9 estados de evidencia definidos");
ok(in_array("PENDING_IMPROVEMENT", AVIST_EVIDENCE_STATES, true), "PENDING_IMPROVEMENT existe");
ok(in_array("REJECTED_NON_FACE", AVIST_EVIDENCE_STATES, true), "REJECTED_NON_FACE existe");

/* --- sidecar nuevo con evidence_state explícito --------------------------- */
$nuevo = avist_normalizar_sidecar([
    "clave" => "g1:1:17:7",
    "generation" => "g1",
    "session_key" => "1:17:7",
    "camera_id" => "17",
    "estado" => "sin_rostro",
    "person" => null,
    "verdict" => "defer",
    "reason" => "blurred_pending_improvement",
    "evidence_state" => "PENDING_IMPROVEMENT",
    "evidence_reason" => "low_sharpness",
    "evidence_role" => "principal",
    "evidence_original_ref" => "foto0",
    "evidence_track_key" => "1:17:7",
    "size_treatment" => "full",
    "mejor_lado_px" => 60.0,
]);
ok(is_array($nuevo), "sidecar con evidence_state es válido");
ok(($nuevo["evidence_state"] ?? "") === "PENDING_IMPROVEMENT",
    "evidence_state explícito se conserva");
ok(($nuevo["estado"] ?? "") === "sin_rostro",
    "estado legado se mantiene independiente");
ok(($nuevo["evidence_role"] ?? "") === "principal",
    "evidence_role se conserva");
ok(($nuevo["evidence_original_ref"] ?? "") === "foto0",
    "referencia a original se conserva");
$plan = avist_plan($nuevo);
ok(($plan["evidence_state"] ?? "") === "PENDING_IMPROVEMENT",
    "el plan expone evidence_state");
ok($plan["sin_rostro"] === true && $plan["persona_cod"] === null,
    "pendiente sin persona no crea estancia/persona");

/* --- registros antiguos sin evidence_state -------------------------------- */
$viejoMatch = avist_normalizar_sidecar([
    "clave" => "g1:1:17:8", "person" => "AbC", "estado" => "asignado",
    "verdict" => "match", "reason" => "match", "mejor_lado_px" => 70,
]);
ok(($viejoMatch["evidence_state"] ?? "") === "IDENTIFIED",
    "legado match -> IDENTIFIED");

$viejoFp = avist_normalizar_sidecar([
    "clave" => "g1:1:17:9", "person" => null, "estado" => "sin_rostro",
    "verdict" => "discard", "reason" => "low_det_score", "mejor_lado_px" => 60,
]);
ok(($viejoFp["evidence_state"] ?? "") === "REJECTED_NON_FACE",
    "legado low_det_score -> REJECTED_NON_FACE");

$viejoBlur = avist_normalizar_sidecar([
    "clave" => "g1:1:17:10", "person" => null, "estado" => "sin_rostro",
    "verdict" => "discard", "reason" => "low_sharpness", "mejor_lado_px" => 60,
]);
ok(($viejoBlur["evidence_state"] ?? "") === "PENDING_IMPROVEMENT",
    "legado low_sharpness -> PENDING_IMPROVEMENT");

$viejo18 = avist_normalizar_sidecar([
    "clave" => "g1:1:17:11", "person" => null, "estado" => "sin_rostro",
    "verdict" => "discard", "reason" => "small_face", "mejor_lado_px" => 18,
]);
ok(($viejo18["evidence_state"] ?? "") === "PENDING_IMPROVEMENT",
    "legado small_face 18px -> PENDING_IMPROVEMENT");

$viejo30 = avist_normalizar_sidecar([
    "clave" => "g1:1:17:12", "person" => null, "estado" => "sin_rostro",
    "verdict" => "defer", "reason" => "accumulating", "mejor_lado_px" => 30,
]);
ok(($viejo30["evidence_state"] ?? "") === "PENDING_CONSENSUS",
    "legado small_face/accumulating 30px -> PENDING_CONSENSUS");

$viejoSinRostro = avist_normalizar_sidecar([
    "clave" => "g1:1:17:13", "person" => null, "estado" => "sin_rostro",
]);
ok(($viejoSinRostro["evidence_state"] ?? "") === "UNIDENTIFIED",
    "legado sin_rostro genérico -> UNIDENTIFIED");

$invalido = avist_normalizar_sidecar([
    "clave" => "g1:1:17:14", "person" => null, "estado" => "sin_rostro",
    "verdict" => "discard", "reason" => "low_det_score",
    "evidence_state" => "ESTADO_INVENTADO",
]);
ok(($invalido["evidence_state"] ?? "") === "REJECTED_NON_FACE",
    "evidence_state inválido cae a derivación legada");
ok(avist_evidencia_estado([
    "estado" => "asignado", "person" => "P", "evidence_state" => "CAPTURED_VALID",
]) === "CAPTURED_VALID",
    "evidence_state es independiente del estado/persona de identificación");

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
