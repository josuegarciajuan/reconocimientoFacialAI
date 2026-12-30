<?php

/* 
 * Helpers de fecha compartidos (fix B13: conversión 12h->24h rota).
 * Se usa desde los listados (rutas, lineas, visitantes, fichajes, accesos).
 */

/**
 * Descompone la fecha del datepicker "n/d[/yyyy] hh:mm AM|PM" en
 * [mes, dia, h, m, anio|null] (24 h). El año es null si la cadena no lo trae.
 * null si la cadena está vacía o malformada.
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
    $anio = (count($fecha) >= 3 && trim((string)$fecha[2]) !== "") ? (int)$fecha[2] : null;
    $h = (int)$hora[0];
    $m = (int)$hora[1];
    $ampm = isset($partes[2]) ? strtoupper(trim($partes[2])) : "";
    if ($ampm === "PM" && $h < 12) {
        $h += 12;
    } elseif ($ampm === "AM" && $h === 12) {
        $h = 0;
    }
    return [$mes, $dia, $h, $m, $anio];
}

/**
 * Timestamp de (mes, dia, h, m). Con año explícito se usa ese año; sin año, la
 * ocurrencia más reciente que NO pase de $limite (el año de $limite o el
 * anterior). Así nunca se inventan fechas futuras.
 */
function rango_ts_hasta(array $partes, int $limite): ?int
{
    [$mes, $dia, $h, $m, $anio] = $partes;
    if ($anio !== null) {
        $ts = mktime($h, $m, 0, $mes, $dia, $anio);
        return $ts === false ? null : $ts;
    }
    $anio_limite = (int)date("Y", $limite);
    foreach ([$anio_limite, $anio_limite - 1] as $candidato) {
        $ts = mktime($h, $m, 0, $mes, $dia, $candidato);
        if ($ts !== false && $ts <= $limite) {
            return $ts;
        }
    }
    $ts = mktime($h, $m, 0, $mes, $dia, $anio_limite - 1);
    return $ts === false ? null : $ts;
}

/**
 * Convierte la fecha del datepicker "n/d[/yyyy] hh:mm AM|PM" a "Y-m-d H:i:s".
 * Si la cadena está vacía o malformada, devuelve $defecto.
 *
 * Sin año escrito se toma la ocurrencia más reciente que no pase de mañana.
 * Para un par desde/hasta usar `rango_fechas_a_sql()`, que ata el «desde» al
 * «hasta» (y entiende los rangos que cruzan el cambio de año).
 */
function rango_a_sql($str, $defecto) {
    $partes = rango_partes($str);
    if ($partes === null) {
        return $defecto;
    }
    $mejor = rango_ts_hasta($partes, time() + 86400);
    if ($mejor === null) {
        return $defecto;
    }
    return date("Y-m-d H:i:s", $mejor);
}

/** Desplaza un timestamp $anios años conservando día y hora. */
function rango_mover_anios(int $ts, int $anios): int
{
    $p = getdate($ts);
    return mktime($p["hours"], $p["minutes"], 0, $p["mon"], $p["mday"], $p["year"] + $anios);
}

/**
 * Resuelve un par desde/hasta del datepicker a ["Y-m-d H:i:s", "Y-m-d H:i:s"].
 *
 * - Con año explícito ("12/30/2026 12:00 AM") se respeta ese año.
 * - Sin año (enlaces antiguos), cada fecha es su ocurrencia más reciente que
 *   no pase de mañana. Si así queda al revés, se elige entre poner el «hasta»
 *   el año que entra o el «desde» el año pasado, quedándose con el que acabe
 *   más cerca de hoy: el 30 de diciembre, «12/30 → 1/2» acaba el 2 de enero
 *   que entra; el 2 de enero, «1/1 → 12/30» es el año pasado completo.
 * - Las cadenas vacías o inválidas usan $def_desde / $def_hasta (fechas
 *   absolutas "Y-m-d H:i:s", normalmente hoy).
 * `$ahora` existe para los tests.
 */
function rango_fechas_a_sql($desde, $hasta, $def_desde, $def_hasta, ?int $ahora = null): array
{
    $ahora = $ahora ?? time();
    $limite = $ahora + 86400;
    $ph = rango_partes($hasta);
    $pd = rango_partes($desde);
    $ts_hasta = $ph !== null ? rango_ts_hasta($ph, $limite) : strtotime((string)$def_hasta);
    $ts_desde = $pd !== null ? rango_ts_hasta($pd, $limite) : strtotime((string)$def_desde);
    if ($ts_hasta === false) {
        $ts_hasta = null;
    }
    if ($ts_desde === false) {
        $ts_desde = null;
    }
    if ($ts_desde !== null && $ts_hasta !== null && $ts_desde > $ts_hasta) {
        if ($pd !== null && $ph !== null && $pd[4] === null && $ph[4] === null) {
            $a_desde = rango_mover_anios($ts_desde, -1);
            $a_hasta = rango_mover_anios($ts_hasta, +1);
            $dist_a = abs($ts_hasta - $ahora);
            $dist_b = abs($a_hasta - $ahora);
            if ($dist_b < $dist_a) {
                $ts_hasta = $a_hasta;
            } else {
                $ts_desde = $a_desde;
            }
        } else {
            $ts_desde = rango_mover_anios($ts_desde, -1);
        }
    }
    return [
        $ts_desde !== null ? date("Y-m-d H:i:s", $ts_desde) : (string)$def_desde,
        $ts_hasta !== null ? date("Y-m-d H:i:s", $ts_hasta) : (string)$def_hasta,
    ];
}

/**
 * Formatea una fecha SQL ("Y-m-d H:i:s") al texto que espera y muestra el
 * datepicker del panel ("M/DD/YYYY hh:mm A", aquí "n/d/Y h:i A"). Se usa para
 * pintar en los campos la fecha que el servidor aplicó de verdad: así el
 * selector (que al iniciarse reescribe el input) no reinterpreta un texto sin
 * año como el año 2012.
 */
function rango_a_datepicker($sql): string
{
    $ts = strtotime((string)$sql);
    return $ts === false ? (string)$sql : date("n/d/Y h:i A", $ts);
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
