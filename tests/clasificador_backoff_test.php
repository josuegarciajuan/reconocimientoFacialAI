<?php
declare(strict_types=1);

/*
 * Contrato de la lógica pura de backoff / cuarentena del clasificador V2.
 * No toca BD ni el sistema de ficheros: solo funciones puras.
 */
require_once __DIR__ . '/../libs/clasificador_backoff.php';

// --- clasificador_decision_fallo: reintenta hasta el umbral y luego cuarentena ---
$esperado = [
    0 => ['reintentar', 1],
    1 => ['reintentar', 2],
    2 => ['reintentar', 3],
    3 => ['reintentar', 4],
    4 => ['cuarentena', 5],   // 5º fallo -> cuarentena
    9 => ['cuarentena', 10],
];
foreach ($esperado as $previos => [$accion, $total]) {
    $d = clasificador_decision_fallo($previos);
    if ($d['accion'] !== $accion || $d['fallos'] !== $total) {
        throw new RuntimeException(
            "decision_fallo({$previos}) = " . json_encode($d) . " (esperado {$accion}/{$total})"
        );
    }
}

// Negativos se tratan como 0 (defensivo).
if (clasificador_decision_fallo(-3)['fallos'] !== 1) {
    throw new RuntimeException('decision_fallo(-3) debía normalizar a 1 fallo');
}

// --- clasificador_debe_reintentar: backoff de 5 s ---
if (!clasificador_debe_reintentar(0, 1000)) {
    throw new RuntimeException('un fichero sin fallos debe reintentarse ya');
}
if (clasificador_debe_reintentar(1000, 1000)) {
    throw new RuntimeException('no debe reintentar inmediatamente tras fallar');
}
if (clasificador_debe_reintentar(1000, 1000 + CLASIF_BACKOFF_SEGS - 1)) {
    throw new RuntimeException('no debe reintentar antes del backoff');
}
if (!clasificador_debe_reintentar(1000, 1000 + CLASIF_BACKOFF_SEGS)) {
    throw new RuntimeException('debe reintentar al cumplir el backoff');
}

// --- clasificador_log_permitido: como mucho 1 log por minuto y fichero ---
if (!clasificador_log_permitido(0, 1000)) {
    throw new RuntimeException('el primer log debe permitirse');
}
if (clasificador_log_permitido(1000, 1000 + CLASIF_LOG_WINDOW_SEGS - 1)) {
    throw new RuntimeException('no debe loguear dos veces dentro de la ventana');
}
if (!clasificador_log_permitido(1000, 1000 + CLASIF_LOG_WINDOW_SEGS)) {
    throw new RuntimeException('debe permitir log al abrir la ventana');
}

// --- clasificador_dir_cuarentena: carpeta ignorada por el escáner ---
$ruta = 'motor/caras/laboral/cam1/persona_123/foto_2026-01-01.jpg';
$dir = clasificador_dir_cuarentena($ruta);
if ($dir !== 'motor/caras/sinclasificar/laboral/fallidos') {
    throw new RuntimeException("dir_cuarentena inesperado: " . var_export($dir, true));
}
// Con raíz absoluta.
$abs = clasificador_dir_cuarentena($ruta, '/root/reconocimientoFacial/');
if ($abs !== '/root/reconocimientoFacial/motor/caras/sinclasificar/laboral/fallidos') {
    throw new RuntimeException("dir_cuarentena con raíz inesperado: " . var_export($abs, true));
}
// Rutas inválidas -> null.
if (clasificador_dir_cuarentena('motor/caras/sinclasificar/laboral/fallidos/x.jpg') !== null) {
    throw new RuntimeException('no debe permitir cuarentena dentro de sinclasificar');
}
if (clasificador_dir_cuarentena('motor/caras/x.jpg') !== null) {
    throw new RuntimeException('sin segmento de local debe devolver null');
}
if (clasificador_dir_cuarentena('otra/ruta/foto.jpg') !== null) {
    throw new RuntimeException('ruta fuera de motor/caras debe devolver null');
}

// --- clasificador_debe_reiniciar: racha de fallos de conexión ---
// Sin racha: nunca reiniciar.
if (clasificador_debe_reiniciar(0, 0, 5000)) {
    throw new RuntimeException('sin fallos de conexión no debe reiniciar');
}
// Pocos fallos y poco tiempo: seguir reintentando.
if (clasificador_debe_reiniciar(3, 1000, 1000 + CLASIF_SEGUNDOS_SIN_EXITO - 1)) {
    throw new RuntimeException('no debe reiniciar con pocos fallos y poco tiempo');
}
// Umbral de fallos alcanzado.
if (!clasificador_debe_reiniciar(CLASIF_FALLOS_CONEXION_MAX, 1000, 1001)) {
    throw new RuntimeException('debe reiniciar al alcanzar CLASIF_FALLOS_CONEXION_MAX');
}
// Racha demasiado larga en el tiempo aunque haya pocos fallos (el backoff por
// fichero espacia los intentos, así que el contador solo no basta).
if (!clasificador_debe_reiniciar(2, 1000, 1000 + CLASIF_SEGUNDOS_SIN_EXITO)) {
    throw new RuntimeException('debe reiniciar al superar CLASIF_SEGUNDOS_SIN_EXITO');
}

// --- simulación del ciclo completo: 5 fallos -> cuarentena ---
$fallos = 0;
$accionFinal = null;
for ($i = 0; $i < 7; $i++) {
    $d = clasificador_decision_fallo($fallos);
    $fallos = $d['fallos'];
    $accionFinal = $d['accion'];
    if ($accionFinal === 'cuarentena') {
        break;
    }
}
if ($accionFinal !== 'cuarentena' || $fallos !== CLASIF_MAX_FALLOS) {
    throw new RuntimeException("el ciclo no alcanzó cuarentena en " . CLASIF_MAX_FALLOS . " fallos");
}

echo "clasificador_backoff_test.php: OK\n";
