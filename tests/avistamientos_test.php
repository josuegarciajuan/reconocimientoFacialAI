<?php

declare(strict_types=1);

/*
 * avistamientos_test.php — contrato del sidecar de avistamiento (F4).
 *
 * No toca MySQL: prueba las funciones puras de libs/avistamientos.php
 * (lectura/saneado del sidecar, clave de idempotencia, plan de ingesta y
 * elección de portada). La parte SQL se ejerce en producción contra la
 * migración `sql/2026-12-08-avistamientos.sql`.
 *
 * Ejecutar: php tests/avistamientos_test.php   (exit 0 = OK)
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

$tmpDir = rtrim(sys_get_temp_dir(), "/") . "/rf_avist_test_" . getmypid();
@mkdir($tmpDir, 0775, true);

/* --- 1. sidecar válido ---------------------------------------------------- */
$sidecar = [
    "clave" => "gen:1:22:17",
    "generation" => "1733580000-ab12",
    "session_key" => "1:22:17",
    "track_key" => "1:22:17",
    "event_id" => "22-1733580000123",
    "local_id" => 1,
    "camera_id" => "22",
    "ts_ini" => 1733580000.123,
    "ts_fin" => 1733580004.5,
    "n_frames" => 4,
    "n_caras" => 3,
    "mejor_lado_px" => 78.0,
    "mejor_nitidez" => 120.5,
    "mejor_faceness" => 21.3,
    "pose_mejor" => "f",
    "calidad" => 0.81,
    "estado" => "asignado",
    "person" => "AbC123",
    "verdict" => "match",
    "reason" => "match",
    "score" => 0.44,
    "second" => 0.31,
    "second_person" => null,
    "tentativa" => false,
    "embedding_ref" => "1:22:17",
    "foto_id" => "a1b2c3",
    "ts" => 1733580003.2,
];
$ruta = $tmpDir . "/1712345678_1_22_17.jpg";
file_put_contents($ruta . ".json", json_encode($sidecar));

$leido = avist_leer_sidecar($ruta);
ok(is_array($leido), "sidecar válido se lee");
ok(($leido["clave"] ?? "") === "gen:1:22:17", "clave conservada");
ok(($leido["person"] ?? null) === "AbC123", "persona conservada");
ok(($leido["n_caras"] ?? 0) === 3, "n_caras parseado");
ok(abs(($leido["ts_fin"] ?? 0) - 1733580004.5) < 0.001, "ts_fin float conservado");
ok(($leido["estado"] ?? "") === "asignado", "estado válido conservado");

/* --- 2. sidecar ausente / inválido / corrupto ----------------------------- */
ok(avist_leer_sidecar($tmpDir . "/no_existe.jpg") === null, "sidecar ausente -> null");
file_put_contents($tmpDir . "/roto.jpg.json", "{esto no es json");
ok(avist_leer_sidecar($tmpDir . "/roto.jpg") === null, "JSON corrupto -> null (no lanza)");
file_put_contents($tmpDir . "/array.jpg.json", json_encode([1, 2, 3]));
ok(avist_leer_sidecar($tmpDir . "/array.jpg") === null, "JSON que no es objeto -> null");
file_put_contents($tmpDir . "/sinclave.jpg.json", json_encode(["n_caras" => 1]));
ok(avist_leer_sidecar($tmpDir . "/sinclave.jpg") === null, "sidecar sin clave ni generation/session -> null");

/* --- 3. saneado de longitudes de columna ---------------------------------- */
$largo = avist_normalizar_sidecar(["clave" => str_repeat("a", 400)]);
ok(is_array($largo) && strlen($largo["clave"]) === AVIST_MAX_CLAVE,
    "clave se recorta al límite de columna");
$personaLarga = avist_normalizar_sidecar([
    "clave" => "k1",
    "person" => str_repeat("p", 400),
]);
ok(is_array($personaLarga) && strlen((string)$personaLarga["person"]) === AVIST_MAX_PERSONA,
    "person se recorta a 255");

/* --- 4. clave de idempotencia --------------------------------------------- */
ok(avist_clave(["clave" => "gen:1:22:17"]) === "gen:1:22:17", "clave explícita");
ok(avist_clave(["generation" => "1733580000-ab12", "session_key" => "1:22:17"])
    === "1733580000-ab12:1:22:17", "fallback generation:session_key");
ok(avist_clave(["clave" => "", "session_key" => "1:22:17"]) === "1:22:17",
    "fallback a session_key si no hay generation");
ok(avist_clave([]) === "", "sin datos -> clave vacía");

$a = avist_normalizar_sidecar($sidecar);
$b = avist_normalizar_sidecar(array_merge($sidecar, ["n_caras" => 5, "ts_fin" => 1733580100.0]));
ok(is_array($a) && is_array($b) && avist_clave($a) === avist_clave($b),
    "idempotencia: dos refuerzos comparten la misma clave");

/* --- 5. plan de ingesta: sin_rostro, tentativa y posible duplicado -------- */
$sinRostro = avist_normalizar_sidecar([
    "clave" => "gen:1:22:18",
    "generation" => "1733580000-ab12",
    "session_key" => "1:22:18",
    "camera_id" => "22",
    "estado" => "sin_rostro",
    "person" => null,
]);
ok(is_array($sinRostro), "sidecar sin_rostro es válido");
$planSin = avist_plan($sinRostro);
ok($planSin["sin_rostro"] === true, "sin_rostro se detecta");
ok($planSin["crear_estancia"] === false, "sin_rostro NO crea estancia");
ok($planSin["persona_cod"] === null, "sin_rostro no tiene persona");
ok($planSin["estado_avistamiento"] === "sin_rostro", "estado avistamiento sin_rostro");

$tentativa = avist_normalizar_sidecar([
    "clave" => "gen:1:22:19",
    "generation" => "1733580000-ab12",
    "session_key" => "1:22:19",
    "camera_id" => "22",
    "estado" => "asignado",
    "person" => "NUEVA1",
    "tentativa" => true,
    "second_person" => "AbC123",
]);
$planTent = avist_plan($tentativa);
ok($planTent["persona_estado"] === "tentativa", "tentativa -> persona tentativa");
ok($planTent["posible_duplicado_cod"] === "AbC123",
    "second_person -> posible_duplicado_de (código)");
ok($planTent["estado_avistamiento"] === "tentativo", "estado avistamiento tentativo");

$confirmada = avist_plan(avist_normalizar_sidecar([
    "clave" => "gen:1:22:20",
    "person" => "AbC123",
    "estado" => "asignado",
    "tentativa" => false,
]));
ok($confirmada["persona_estado"] === "confirmada", "sin tentativa -> persona confirmada");
ok($confirmada["posible_duplicado_cod"] === null, "sin second_person -> sin duplicado");

/* --- 6. elección de portada (misma lógica que avist_recalcular_portada) --- */
ok(avist_elegir_portada([
    ["id" => 1, "original_sharpness" => 10.0, "quality_label" => "limited"],
    ["id" => 2, "original_sharpness" => 50.0, "quality_label" => "usable"],
    ["id" => 3, "original_sharpness" => null, "quality_label" => "usable"],
]) === 2, "portada = mayor original_sharpness");
ok(avist_elegir_portada([
    ["id" => 4, "original_sharpness" => null, "quality_label" => "insufficient", "created" => "2026-12-07 10:00:00"],
    ["id" => 5, "original_sharpness" => null, "quality_label" => "usable", "created" => "2026-12-07 09:00:00"],
]) === 5, "sin sharpness desempata por quality_label");
ok(avist_elegir_portada([
    ["id" => 7, "original_sharpness" => null, "created" => "2026-12-07 09:00:00"],
    ["id" => 8, "original_sharpness" => null, "created" => "2026-12-07 11:00:00"],
]) === 8, "sin métricas -> la más reciente");
ok(avist_elegir_portada([]) === null, "estancia sin fotos -> sin portada");

/* --- 7. clasificadorV2 ya no borra fotos ---------------------------------- */
$clasificador = (string)file_get_contents(__DIR__ . "/../clasificadorV2.php");
// El único DELETE de `fotos` que queda es el rollback de una publicación que
// falló (nunca una fila correcta); el borrado de "fotos sobrantes" ya no existe.
ok(strpos($clasificador, "SELECT id FROM fotos WHERE estancia_id = ? ORDER BY id ASC") === false,
    "clasificadorV2 ya no selecciona fotos sobrantes de la estancia para borrarlas");
ok(strpos($clasificador, "unlink(ruta_foto_publicada") === false,
    "clasificadorV2 no despublica/borra JPEGs de estancia");
ok(strpos($clasificador, "avist_recalcular_portada(") !== false,
    "clasificadorV2 recalcula es_portada");
ok(strpos($clasificador, "avist_ingestar(") !== false,
    "clasificadorV2 usa la ingesta por sidecar");

// Limpieza de los ficheros del test.
foreach (glob($tmpDir . "/*") ?: [] as $f) {
    @unlink($f);
}
@rmdir($tmpDir);

echo "\n" . ($fallos === 0 ? "OK" : "FALLOS: {$fallos}") . " ({$total} comprobaciones)\n";
exit($fallos === 0 ? 0 : 1);
