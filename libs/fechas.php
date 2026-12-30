<?php

/* 
 * Helpers de fecha compartidos (fix B13: conversión 12h->24h rota).
 * Se usa desde los listados (rutas, lineas, visitantes, fichajes, accesos).
 */

/**
 * Descompone la fecha del datepicker "n/d hh:mm AM|PM" (sin año) en
 * [mes, dia, h, m] en 24 h. null si la cadena está vacía o malformada.
 */
function rango_partes($str): ?array
{
    if ($str === null || trim((string)$str) === "") {
        return null;
    }
    $partes = explode(" ", trim((string)$str));
    if (count($partes) < 2) {
        return null;
    }
    $fecha = explode("/", $partes[0]);
    $hora = explode(":", $partes[1]);
    if (count($fecha) < 2 || count($hora) < 2) {
        return null;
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
    return [$mes, $dia, $h, $m];
}

/**
 * Timestamp de (mes, dia, h, m) con el año ($anio - 1, $anio o $anio + 1)
 * cuya fecha queda más cerca de $ahora.
 */
function rango_ts_mas_cercano(array $partes, int $ahora): ?int
{
    [$mes, $dia, $h, $m] = $partes;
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
    return $mejor;
}

/**
 * Convierte el formato de los inputs datepicker "n/d hh:mm AM|PM" a "Y-m-d H:i:s".
 * Si la cadena está vacía o malformada, devuelve $defecto.
 *
 * El datepicker no envía año: se toma la ocurrencia más cercana a «ahora».
 * Para un par desde/hasta usar `rango_fechas_a_sql()`, que además entiende
 * los rangos que cruzan el cambio de año.
 */
function rango_a_sql($str, $defecto) {
    $partes = rango_partes($str);
    if ($partes === null) {
        return $defecto;
    }
    $mejor = rango_ts_mas_cercano($partes, time());
    if ($mejor === null) {
        return $defecto;
    }
    return date("Y-m-d H:i:s", $mejor);
}

/**
 * Resuelve un par desde/hasta del datepicker a ["Y-m-d H:i:s", "Y-m-d H:i:s"].
 *
 * El datepicker no envía año. Cada fecha toma el año de su ocurrencia más
 * cercana a «ahora», y luego:
 *   - si el «desde» queda después del «hasta» (p. ej. «desde 1/1 hasta 12/30»
 *     escrito el 30 de diciembre), el «desde» pasa al año anterior;
 *   - si el «desde» escrito queda después del «hasta» por defecto (hoy), el
 *     «desde» también pasa al año anterior.
 * Las cadenas vacías o inválidas usan $def_desde / $def_hasta (fechas
 * absolutas "Y-m-d H:i:s", normalmente hoy). `$ahora` existe para los tests.
 */
function rango_fechas_a_sql($desde, $hasta, $def_desde, $def_hasta, ?int $ahora = null): array
{
    $ahora = $ahora ?? time();
    $pd = rango_partes($desde);
    $ph = rango_partes($hasta);
    $ts_desde = $pd !== null ? rango_ts_mas_cercano($pd, $ahora) : strtotime((string)$def_desde);
    $ts_hasta = $ph !== null ? rango_ts_mas_cercano($ph, $ahora) : strtotime((string)$def_hasta);
    if ($ts_desde === false) {
        $ts_desde = null;
    }
    if ($ts_hasta === false) {
        $ts_hasta = null;
    }
    if ($ts_desde !== null && $ts_hasta !== null && $ts_desde > $ts_hasta) {
        $d = getdate($ts_desde);
        $ts_desde = mktime($d["hours"], $d["minutes"], 0, $d["mon"], $d["mday"], $d["year"] - 1);
        if ($ts_desde !== false && $ts_desde > $ts_hasta) {
            $h = getdate($ts_hasta);
            $ts_hasta = mktime($h["hours"], $h["minutes"], 0, $h["mon"], $h["mday"], $h["year"] + 1);
        }
    }
    return [
        $ts_desde !== null ? date("Y-m-d H:i:s", $ts_desde) : (string)$def_desde,
        $ts_hasta !== null ? date("Y-m-d H:i:s", $ts_hasta) : (string)$def_hasta,
    ];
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
