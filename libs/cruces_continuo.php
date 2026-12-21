<?php

declare(strict_types=1);

/*
 * libs/cruces_continuo.php — parte PURA de la compactación de cruces seguidos.
 *
 * Equivalente para líneas de la estancia continua (spec 53/54): la misma
 * persona cruzando (u oscilando junto a) la misma línea varias veces en una
 * ventana corta es UNA presencia continua, no N eventos con N fotos.
 *
 * Regla: misma persona + misma línea; se ordenan por instante
 * (`capture_ts`/`fecha`) y se encadenan mientras el hueco con el último
 * instante acumulado sea <= `$gap_s` (RF_CRUCE_CONTINUO_S, 120 s por defecto).
 * Un hueco mayor (se fue y volvió) cierra el bloque y abre otro. Nunca se
 * mezclan líneas ni personas. Los cruces con decisión manual
 * (`asociacion_bloqueada = 1`) quedan fuera: no se marcan ni se les quita foto.
 *
 * De cada bloque se elige un cruce PRINCIPAL (mejor caja corporal y, a
 * igualdad, el más antiguo); el resto son `continuacion_de` ese principal.
 *
 * La ejecución (UPDATE, archivar fotos, historial) vive en
 * libs/cruces_personas.php y en tools/compactar_cruces.php.
 */

/**
 * Clave de calidad de un cruce (mayor = mejor candidato a principal/foto).
 * Se prefiere: caja corporal válida, mayor área (cuerpo más visible), el más
 * antiguo y, a igualdad, el id menor (estable).
 *
 * @param array<string, mixed> $cruce
 * @return array{int,float,float,int}
 */
function cruces_continuo_clave(array $cruce): array
{
    $x1 = isset($cruce["body_x1_norm"]) && is_numeric($cruce["body_x1_norm"]) ? (float)$cruce["body_x1_norm"] : null;
    $y1 = isset($cruce["body_y1_norm"]) && is_numeric($cruce["body_y1_norm"]) ? (float)$cruce["body_y1_norm"] : null;
    $x2 = isset($cruce["body_x2_norm"]) && is_numeric($cruce["body_x2_norm"]) ? (float)$cruce["body_x2_norm"] : null;
    $y2 = isset($cruce["body_y2_norm"]) && is_numeric($cruce["body_y2_norm"]) ? (float)$cruce["body_y2_norm"] : null;
    $valida = $x1 !== null && $y1 !== null && $x2 !== null && $y2 !== null
        && $x2 > $x1 && $y2 > $y1;
    $area = $valida ? ($x2 - $x1) * ($y2 - $y1) : 0.0;
    $ts = 0.0;
    foreach (["capture_ts", "fecha"] as $campo) {
        $v = trim((string)($cruce[$campo] ?? ""));
        if ($v !== "" && !str_starts_with($v, "0000-00-00")) {
            $t = strtotime($v);
            if ($t !== false) {
                $ts = (float)$t;
                break;
            }
        }
    }
    return [$valida ? 1 : 0, $area, -$ts, -(int)($cruce["id"] ?? 0)];
}

/** Epoch (float) de un cruce, o null si no tiene fecha usable. */
function cruces_continuo_epoch(array $cruce): ?float
{
    foreach (["capture_ts", "fecha"] as $campo) {
        $v = trim((string)($cruce[$campo] ?? ""));
        if ($v === "" || str_starts_with($v, "0000-00-00")) {
            continue;
        }
        $t = strtotime($v);
        if ($t !== false) {
            return (float)$t;
        }
    }
    return null;
}

/**
 * Agrupa cruces en bloques de presencia continua por persona+línea.
 *
 * @param array<int, array<string, mixed>> $cruces filas con id, persona_id,
 *        linea_id, capture_ts/fecha, body_*_norm, asociacion_bloqueada
 * @param int $gap_s hueco máximo (s) entre cruces consecutivos del bloque
 * @return array<int, array{
 *   persona_id:int, linea_id:int, principal:int, continuaciones:array<int,int>,
 *   ids:array<int,int>, ini:float, fin:float, cruces:int, gap_ini_s:int|null
 * }>
 */
function cruces_continuo_agrupar(array $cruces, int $gap_s): array
{
    $gap_s = max(0, $gap_s);
    $porClave = [];
    foreach ($cruces as $c) {
        $id = (int)($c["id"] ?? 0);
        if ($id <= 0) {
            continue;
        }
        if ((int)($c["asociacion_bloqueada"] ?? 0) === 1) {
            continue;
        }
        $pid = (int)($c["persona_id"] ?? 0);
        $lid = (int)($c["linea_id"] ?? 0);
        if ($pid <= 0 || $lid <= 0) {
            continue;
        }
        $ts = cruces_continuo_epoch($c);
        if ($ts === null) {
            continue;
        }
        $porClave[$pid . "\x00" . $lid][] = ["id" => $id, "ts" => $ts, "row" => $c];
    }

    $bloques = [];
    foreach ($porClave as $items) {
        usort($items, static function ($a, $b) {
            return $a["ts"] === $b["ts"] ? ($a["id"] <=> $b["id"]) : ($a["ts"] <=> $b["ts"]);
        });
        $actual = null;
        $ultimoTs = null;
        foreach ($items as $it) {
            if ($actual !== null && ($it["ts"] - $ultimoTs) <= $gap_s) {
                $actual["rows"][] = $it["row"];
                $actual["ids"][] = $it["id"];
                $actual["fin"] = $it["ts"];
                $actual["cruces"]++;
                $ultimoTs = $it["ts"];
                continue;
            }
            $hueco = $actual !== null ? (int)round($it["ts"] - $ultimoTs) : null;
            if ($actual !== null) {
                $actual["gap_fin_s"] = $hueco;
                $bloques[] = cruces_continuo_cerrar_bloque($actual);
            }
            $actual = [
                "persona_id" => (int)$it["row"]["persona_id"],
                "linea_id" => (int)$it["row"]["linea_id"],
                "rows" => [$it["row"]],
                "ids" => [$it["id"]],
                "ini" => $it["ts"],
                "fin" => $it["ts"],
                "gap_ini_s" => $hueco,
                "gap_fin_s" => null,
                "cruces" => 1,
            ];
            $ultimoTs = $it["ts"];
        }
        if ($actual !== null) {
            $bloques[] = cruces_continuo_cerrar_bloque($actual);
        }
    }
    return $bloques;
}

/**
 * Cierra un bloque en curso: elige el principal y separa las continuaciones.
 *
 * @param array<string, mixed> $bloque
 * @return array<string, mixed>
 */
function cruces_continuo_cerrar_bloque(array $bloque): array
{
    $mejorId = null;
    $mejorClave = null;
    foreach ($bloque["rows"] as $row) {
        $clave = cruces_continuo_clave($row);
        if ($mejorClave === null || $clave > $mejorClave) {
            $mejorClave = $clave;
            $mejorId = (int)$row["id"];
        }
    }
    $continuaciones = array_values(array_filter(
        $bloque["ids"],
        static fn($id) => (int)$id !== (int)$mejorId
    ));
    unset($bloque["rows"]);
    $bloque["principal"] = (int)$mejorId;
    $bloque["continuaciones"] = $continuaciones;
    return $bloque;
}

/**
 * Ids de un bloque cuya FOTO se conserva (mejor calidad primero, `$max`
 * fotos; `$max <= 0` = sin límite). El principal siempre va primero.
 *
 * @param array<string, mixed> $bloque
 * @param array<int, array<string, mixed>> $rows filas del bloque (id + caja)
 * @return array<int, int>
 */
function cruces_continuo_ids_con_foto(array $bloque, array $rows, int $max): array
{
    $porId = [];
    foreach ($rows as $r) {
        $porId[(int)($r["id"] ?? 0)] = $r;
    }
    $ids = [];
    foreach ($bloque["ids"] ?? [] as $id) {
        $id = (int)$id;
        if (isset($porId[$id])) {
            $ids[] = $id;
        }
    }
    usort($ids, static function ($a, $b) use ($porId) {
        $ka = cruces_continuo_clave($porId[$a]);
        $kb = cruces_continuo_clave($porId[$b]);
        return $kb <=> $ka;
    });
    if ($max > 0 && count($ids) > $max) {
        $ids = array_slice($ids, 0, $max);
    }
    return $ids;
}
