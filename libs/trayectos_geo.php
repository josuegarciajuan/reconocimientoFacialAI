<?php

/*
 * libs/trayectos_geo.php — Geometría pura de trayectos (sin BD).
 *
 * Convierte entre los tres sistemas de coordenadas del proyecto:
 *   - lienzo 2D  : píxeles 750x562 (cámaras, lineas_plano, senderos).
 *   - croquis    : píxeles de la imagen real (maqueta.plano2d.ancho/alto,
 *                  y cam.plano_px de la maqueta).
 *   - mundo 3D   : metros (x derecha, z abajo) de la maqueta.
 *
 * La afinidad croquis->mundo es la misma que ajusta el motor Python en
 * motor/core/plano3d_geometry.py (fit_plan_affine): 6 parámetros
 *   x = a*px + b*py + c ; z = d*px + e*py + f
 * ajustados por mínimos cuadrados sobre los pares cámara (plano_px ↔ x/z).
 *
 * Funciones puras y testeables (tests/trayectos_geo_test.php).
 */

/** Ancho del lienzo 2D (750 por defecto, respeta la constante global si existe). */
function trayectos_canvas_w(): float
{
    return defined("CANVAS_WIDTH") ? (float)CANVAS_WIDTH : 750.0;
}

/** Alto del lienzo 2D (562 por defecto). */
function trayectos_canvas_h(): float
{
    return defined("CANVAS_HEIGHT") ? (float)CANVAS_HEIGHT : 562.0;
}

/** Resuelve A·x = b por eliminación gaussiana. null si es degenerado. */
function trayectos_solve_linear(array $a, array $b): ?array
{
    $n = count($a);
    if ($n === 0 || count($b) !== $n) {
        return null;
    }
    $m = [];
    for ($i = 0; $i < $n; $i++) {
        $m[$i] = array_merge($a[$i], [$b[$i]]);
    }
    for ($col = 0; $col < $n; $col++) {
        $piv = $col;
        for ($r = $col + 1; $r < $n; $r++) {
            if (abs($m[$r][$col]) > abs($m[$piv][$col])) {
                $piv = $r;
            }
        }
        if (abs($m[$piv][$col]) < 1e-12) {
            return null;
        }
        if ($piv !== $col) {
            [$m[$col], $m[$piv]] = [$m[$piv], $m[$col]];
        }
        $pv = $m[$col][$col];
        for ($j = $col; $j <= $n; $j++) {
            $m[$col][$j] /= $pv;
        }
        for ($r = 0; $r < $n; $r++) {
            if ($r === $col) {
                continue;
            }
            $f = $m[$r][$col];
            if (abs($f) < 1e-15) {
                continue;
            }
            for ($j = $col; $j <= $n; $j++) {
                $m[$r][$j] -= $f * $m[$col][$j];
            }
        }
    }
    $x = [];
    for ($i = 0; $i < $n; $i++) {
        $x[$i] = $m[$i][$n];
    }
    return $x;
}

/** Mínimos cuadrados por ecuaciones normales (k incógnitas). */
function trayectos_least_squares(array $rows, array $rhs, int $k): ?array
{
    $ata = array_fill(0, $k, array_fill(0, $k, 0.0));
    $aty = array_fill(0, $k, 0.0);
    foreach ($rows as $i => $row) {
        $y = $rhs[$i];
        for ($i2 = 0; $i2 < $k; $i2++) {
            $aty[$i2] += $row[$i2] * $y;
            for ($j = 0; $j < $k; $j++) {
                $ata[$i2][$j] += $row[$i2] * $row[$j];
            }
        }
    }
    for ($i = 0; $i < $k; $i++) {
        $ata[$i][$i] += 1e-9; // regularización mínima
    }
    return trayectos_solve_linear($ata, $aty);
}

/**
 * Ajusta la afinidad croquis(px) -> mundo(x,z).
 * @param array $pairs [{px:[x,y], world:[x,z]}, ...]
 * @return array {a,b,c,d,e,f}
 */
function trayectos_afinidad_fit(array $pairs): array
{
    $ident = ["a" => 1.0, "b" => 0.0, "c" => 0.0, "d" => 0.0, "e" => 1.0, "f" => 0.0];
    $pts = [];
    foreach ($pairs as $p) {
        $px = $p["px"] ?? null;
        $wd = $p["world"] ?? null;
        if (is_array($px) && count($px) >= 2 && is_array($wd) && count($wd) >= 2) {
            $pts[] = [(float)$px[0], (float)$px[1], (float)$wd[0], (float)$wd[1]];
        }
    }
    $n = count($pts);
    if ($n === 0) {
        return $ident;
    }
    if ($n >= 3) {
        $rows = [];
        $rhx = [];
        $rhz = [];
        foreach ($pts as [$x, $y, $wx, $wz]) {
            $rows[] = [$x, $y, 1.0];
            $rhx[] = $wx;
            $rhz[] = $wz;
        }
        $sx = trayectos_least_squares($rows, $rhx, 3);
        $sz = trayectos_least_squares($rows, $rhz, 3);
        if ($sx !== null && $sz !== null) {
            $af = [
                "a" => $sx[0], "b" => $sx[1], "c" => $sx[2],
                "d" => $sz[0], "e" => $sz[1], "f" => $sz[2],
            ];
            $det = $af["a"] * $af["e"] - $af["b"] * $af["d"];
            if (!is_finite($det) || abs($det) < 1e-6) {
                return $ident;
            }
            return $af;
        }
    }
    // 1-2 puntos: escala isotrópica + traslación.
    $mx = $my = $mwx = $mwz = 0.0;
    foreach ($pts as [$x, $y, $wx, $wz]) {
        $mx += $x; $my += $y; $mwx += $wx; $mwz += $wz;
    }
    $mx /= $n; $my /= $n; $mwx /= $n; $mwz /= $n;
    $s = 1.0;
    if ($n === 2) {
        $dx = $pts[1][0] - $pts[0][0];
        $dy = $pts[1][1] - $pts[0][1];
        $dwx = $pts[1][2] - $pts[0][2];
        $dwz = $pts[1][3] - $pts[0][3];
        $dpx = hypot($dx, $dy);
        $dw = hypot($dwx, $dwz);
        if ($dpx > 1e-6 && $dw > 1e-6 && ($dw / $dpx) > 0.0005 && ($dw / $dpx) < 5.0) {
            $s = $dw / $dpx;
        }
    }
    return [
        "a" => $s, "b" => 0.0, "c" => $mwx - $s * $mx,
        "d" => 0.0, "e" => $s, "f" => $mwz - $s * $my,
    ];
}

/** Aplica la afinidad a un punto de croquis. @return array [x,z] */
function trayectos_afinidad_aplicar(array $af, float $px, float $py): array
{
    $a = $af["a"] ?? 1.0;
    $b = $af["b"] ?? 0.0;
    $c = $af["c"] ?? 0.0;
    $d = $af["d"] ?? 0.0;
    $e = $af["e"] ?? 1.0;
    $f = $af["f"] ?? 0.0;
    return [$a * $px + $b * $py + $c, $d * $px + $e * $py + $f];
}

/** Invierte la afinidad (mundo -> croquis). null si es degenerada. */
function trayectos_afinidad_invertir(array $af): ?array
{
    $a = (float)($af["a"] ?? 1.0);
    $b = (float)($af["b"] ?? 0.0);
    $c = (float)($af["c"] ?? 0.0);
    $d = (float)($af["d"] ?? 0.0);
    $e = (float)($af["e"] ?? 1.0);
    $f = (float)($af["f"] ?? 0.0);
    $det = $a * $e - $b * $d;
    if (!is_finite($det) || abs($det) < 1e-9) {
        return null;
    }
    $ia = $e / $det;
    $ib = -$b / $det;
    $id = -$d / $det;
    $ie = $a / $det;
    return [
        "a" => $ia, "b" => $ib, "c" => -($ia * $c + $ib * $f),
        "d" => $id, "e" => $ie, "f" => -($id * $c + $ie * $f),
    ];
}

/** Factor lienzo(750x562) -> croquis real. */
function trayectos_canvas_a_croquis(float $cx, float $cy, array $plano2d): array
{
    $w = (float)($plano2d["ancho"] ?? 0);
    $h = (float)($plano2d["alto"] ?? 0);
    $sx = $w > 1 ? $w / trayectos_canvas_w() : 1.0;
    $sy = $h > 1 ? $h / trayectos_canvas_h() : 1.0;
    return [$cx * $sx, $cy * $sy];
}

/** Factor croquis real -> lienzo(750x562). */
function trayectos_croquis_a_canvas(float $px, float $py, array $plano2d): array
{
    $w = (float)($plano2d["ancho"] ?? 0);
    $h = (float)($plano2d["alto"] ?? 0);
    $sx = $w > 1 ? $w / trayectos_canvas_w() : 1.0;
    $sy = $h > 1 ? $h / trayectos_canvas_h() : 1.0;
    return [$sx > 0 ? $px / $sx : $px, $sy > 0 ? $py / $sy : $py];
}

/** Punto del lienzo 2D -> mundo (metros). @return array [x,z] */
function trayectos_canvas_a_mundo(array $af, array $plano2d, float $cx, float $cy): array
{
    [$px, $py] = trayectos_canvas_a_croquis($cx, $cy, $plano2d);
    return trayectos_afinidad_aplicar($af, $px, $py);
}

/** Punto del mundo (metros) -> lienzo 2D. @return array [x,y] px */
function trayectos_mundo_a_canvas(array $af, array $plano2d, float $x, float $z): ?array
{
    $inv = trayectos_afinidad_invertir($af);
    if ($inv === null) {
        return null;
    }
    [$px, $py] = trayectos_afinidad_aplicar($inv, $x, $z);
    return trayectos_croquis_a_canvas($px, $py, $plano2d);
}

/** ¿Está (x,z) dentro del polígono del contorno? (ray casting) */
function trayectos_punto_en_poligono(float $x, float $z, array $poly): bool
{
    $n = count($poly);
    if ($n < 3) {
        return false;
    }
    $inside = false;
    for ($i = 0, $j = $n - 1; $i < $n; $j = $i++) {
        $xi = (float)$poly[$i][0];
        $zi = (float)$poly[$i][1];
        $xj = (float)$poly[$j][0];
        $zj = (float)$poly[$j][1];
        $intersecta = (($zi > $z) !== ($zj > $z))
            && ($x < ($xj - $xi) * ($z - $zi) / (($zj - $zi) ?: 1e-12) + $xi);
        if ($intersecta) {
            $inside = !$inside;
        }
    }
    return $inside;
}

/** Distancia de (x,z) al cuadrado del polígono (centroide si vacío). */
function trayectos_distancia_poligono(float $x, float $z, array $poly): float
{
    $n = count($poly);
    if ($n === 0) {
        return INF;
    }
    $cxp = 0.0;
    $czp = 0.0;
    foreach ($poly as $p) {
        $cxp += (float)$p[0];
        $czp += (float)$p[1];
    }
    return hypot($x - $cxp / $n, $z - $czp / $n);
}

/** Longitud (metros) de una polilínea [[x,z],...]. */
function trayectos_longitud(array $puntos): float
{
    $d = 0.0;
    for ($i = 0; $i < count($puntos) - 1; $i++) {
        $d += hypot($puntos[$i + 1][0] - $puntos[$i][0], $puntos[$i + 1][1] - $puntos[$i][1]);
    }
    return $d;
}
