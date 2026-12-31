<?php
// V4.12: la carpeta 'sin_rostro' nunca puede crear una persona fantasma.
$src = file_get_contents(__DIR__ . '/../clasificadorV2.php');
$ok = strpos($src, "=== \"sin_rostro\"") !== false
    && strpos($src, 'no se crea persona') !== false;
if (!$ok) {
    fwrite(STDERR, "FALLO: falta la guarda de sin_rostro en la ruta clásica\n");
    exit(1);
}
echo "ok clasificador_sin_rostro\n";
