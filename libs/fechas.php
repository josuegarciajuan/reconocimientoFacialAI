<?php

/* 
 * Helpers de fecha compartidos (fix B13: conversión 12h->24h rota).
 * Se usa desde los listados (rutas, lineas, visitantes, fichajes, accesos).
 */

/**
 * Convierte el formato de los inputs datepicker "n/d hh:mm AM|PM" a "Y-m-d H:i:s".
 * Si la cadena está vacía o malformada, devuelve $defecto.
 *
 * El datepicker no envía año: se elige la ocurrencia más cercana a «ahora»
 * (año anterior, actual o siguiente). Así, filtrar el 30/12 el día 2 de enero
 * resuelve el 30/12 del año pasado (y no dentro de 11 meses), y filtrar
 * «hasta 02/01» el 30 de diciembre resuelve el 2 de enero del año que entra.
 */
function rango_a_sql($str, $defecto) {
    if ($str === null || trim((string)$str) === "") {
        return $defecto;
    }
    $partes = explode(" ", trim((string)$str));
    if (count($partes) < 2) {
        return $defecto;
    }
    $fecha = explode("/", $partes[0]);
    $hora = explode(":", $partes[1]);
    if (count($fecha) < 2 || count($hora) < 2) {
        return $defecto;
    }
    $mes = (int)$fecha[0];
    $dia = (int)$fecha[1];
    $h = (int)$hora[0];
    $m = (int)$hora[1];
    $ampm = isset($partes[2]) ? strtoupper(trim($partes[2])) : "";
    if ($ampm === "PM" && $h < 12) {
        $h += 12;
    } elseif ($ampm === "AM" && $h === 12) {
        $h = 0;
    }
    $ahora = time();
    $anio = (int)date("Y", $ahora);
    $mejor = null;
    $mejor_dist = null;
    foreach ([$anio - 1, $anio, $anio + 1] as $candidato) {
        $ts = mktime($h, $m, 0, $mes, $dia, $candidato);
        if ($ts === false) {
            continue;
        }
        $dist = abs($ts - $ahora);
        if ($mejor_dist === null || $dist < $mejor_dist) {
            $mejor_dist = $dist;
            $mejor = $ts;
        }
    }
    if ($mejor === null) {
        return $defecto;
    }
    return date("Y-m-d H:i:s", $mejor);
}

/**
 * ¿La estancia sigue abierta?
 *
 * El motor registra una presencia de UNA sola detección con
 * `fecha_ini = fecha_fin` (ver `clasificadorV2.php`), así que igualdad de
 * fechas NO significa "abierta": es una presencia puntual ya cerrada. Solo es
 * abierta si no hay fecha de fin (NULL/vacía) o es una fecha cero.
 */
function estancia_abierta($fecha_fin): bool {
    $fin = trim((string)$fecha_fin);
    if ($fin === "") {
        return true;
    }
    return strpos($fin, "0000-00-00") === 0;
}

/**
 * Duración legible a partir de segundos.
 */
function formato_duracion($s) {
    $s = (int)$s;
    if ($s < 0) {
        $s = 0;
    }
    if ($s < 60) {
        return $s . "s";
    }
    $m = intdiv($s, 60);
    $sec = $s % 60;
    if ($m < 60) {
        return $m . "m y " . $sec . "s";
    }
    $h = intdiv($m, 60);
    $m = $m % 60;
    return $h . "h y " . $m . "m y " . $sec . "s";
}
