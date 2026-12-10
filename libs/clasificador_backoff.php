<?php

/*
 * Lógica PURA de backoff y cuarentena del clasificador V2 (libs/db.php → ingesta).
 *
 * Vive aparte de `clasificadorV2.php` (que es un daemon con un `while (true)`)
 * para poder testearla sin BD, sin ficheros y sin arrancar el bucle.
 */

/** Nº de fallos consecutivos antes de mover un fichero a cuarentena. */
const CLASIF_MAX_FALLOS = 5;

/** Segundos mínimos de espera antes de reintentar un fichero que falló. */
const CLASIF_BACKOFF_SEGS = 5;

/** Ventana (s) del rate-limit de logs por fichero. */
const CLASIF_LOG_WINDOW_SEGS = 60;

/**
 * Fallos de CONEXIÓN consecutivos (sin ningún éxito entre medias) que obligan a
 * reiniciar el daemon: systemd (Restart=always) lo relanza con una conexión nueva.
 */
const CLASIF_FALLOS_CONEXION_MAX = 20;

/**
 * Segundos sin ningún éxito antes de reiniciar el daemon, incluso con menos
 * fallos que CLASIF_FALLOS_CONEXION_MAX (el backoff por fichero espacia los
 * intentos, así que el contador solo no basta para detectar un bloqueo).
 */
const CLASIF_SEGUNDOS_SIN_EXITO = 60;

/**
 * Decide qué hacer tras un fallo de un fichero.
 *
 * @param int $fallosPrevios Fallos acumulados ANTES de este intento (>= 0).
 * @return array{accion:string,fallos:int} accion ∈ 'reintentar' | 'cuarentena'.
 */
function clasificador_decision_fallo(int $fallosPrevios): array
{
    $fallos = max(0, $fallosPrevios) + 1;
    return [
        'accion' => $fallos >= CLASIF_MAX_FALLOS ? 'cuarentena' : 'reintentar',
        'fallos' => $fallos,
    ];
}

/**
 * ¿Toca reintentar un fichero que falló, según el instante de su último fallo?
 *
 * @param int $ultimoFalloTs 0 = nunca falló (reintentar ya).
 * @param int $ahora         Instante actual (time()).
 */
function clasificador_debe_reintentar(int $ultimoFalloTs, int $ahora): bool
{
    if ($ultimoFalloTs <= 0) {
        return true;
    }
    return ($ahora - $ultimoFalloTs) >= CLASIF_BACKOFF_SEGS;
}

/**
 * Rate-limit del log: ¿se puede emitir el mensaje de este fichero ahora?
 * Como mucho uno por ventana (CLASIF_LOG_WINDOW_SEGS).
 */
function clasificador_log_permitido(int $ultimoLogTs, int $ahora): bool
{
    if ($ultimoLogTs <= 0) {
        return true;
    }
    return ($ahora - $ultimoLogTs) >= CLASIF_LOG_WINDOW_SEGS;
}

/**
 * ¿Debe reiniciarse el daemon por una racha de fallos de conexión?
 *
 * Se usa cuando el PDO ya se descartó (`DB::abortarConexion()`) y, aun así, los
 * intentos siguen fallando: una conexión muerta no se arregla reintentando con
 * ella, así que se sale del bucle y systemd relanza el proceso limpio.
 *
 * @param int $fallosConexion Fallos de conexión consecutivos sin ningún éxito.
 * @param int $tsPrimerFallo  Instante (time()) del primer fallo de la racha; 0 = sin racha.
 * @param int $ahora          Instante actual (time()).
 */
function clasificador_debe_reiniciar(int $fallosConexion, int $tsPrimerFallo, int $ahora): bool
{
    if ($fallosConexion >= CLASIF_FALLOS_CONEXION_MAX) {
        return true;
    }
    return $tsPrimerFallo > 0 && ($ahora - $tsPrimerFallo) >= CLASIF_SEGUNDOS_SIN_EXITO;
}

/**
 * Directorio de cuarentena para un fichero del árbol de caras.
 *
 * `motor/caras/<local>/.../archivo` -> `motor/caras/sinclasificar/<local>/fallidos`.
 * El primer nivel `sinclasificar` lo ignora el escáner, así que no se reprocesa.
 *
 * @param string $ruta Ruta (relativa o absoluta) que contenga `motor/caras/`.
 * @param string $raiz Prefijo opcional (p. ej. RUTA_PROYECTO) para devolver ruta absoluta.
 * @return string|null null si no cuelga de motor/caras o el local no es válido.
 */
function clasificador_dir_cuarentena(string $ruta, string $raiz = ''): ?string
{
    $norm = str_replace('\\', '/', $ruta);
    $marca = 'motor/caras/';
    $pos = strpos($norm, $marca);
    if ($pos === false) {
        return null;
    }
    $resto = substr($norm, $pos + strlen($marca));
    // Debe haber al menos un nivel de local: motor/caras/<local>/...
    if (strpos($resto, '/') === false) {
        return null;
    }
    $partes = explode('/', $resto);
    $local = $partes[0] ?? '';
    if ($local === '' || $local === '.' || $local === '..' || $local === 'sinclasificar') {
        return null;
    }
    $rel = $marca . 'sinclasificar/' . $local . '/fallidos';
    if ($raiz === '') {
        return $rel;
    }
    return rtrim($raiz, '/') . '/' . $rel;
}
