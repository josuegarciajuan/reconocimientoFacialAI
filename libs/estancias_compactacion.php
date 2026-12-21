<?php

declare(strict_types=1);

/*
 * libs/estancias_compactacion.php — agrupar estancias seguidas en una sola.
 *
 * Una persona sentada en su puesto acumula cientos de estancias de la misma
 * cámara (ojos cámara 4: 869 estancias en una tarde; 509 en un solo bloque
 * continuo). Este módulo tiene la parte PURA: dado un conjunto de estancias de
 * una persona (varias cámaras), decide qué bloques son "presencia seguida" y
 * cuál es la estancia superviviente de cada bloque.
 *
 * Regla: misma persona + misma cámara; se ordenan por `fecha_ini` (desempate
 * por id) y se encadenan mientras el hueco entre el fin máximo acumulado y el
 * inicio siguiente sea <= `$gap_s`. Un hueco mayor (la persona se levantó y
 * volvió, o se perdió el foco) cierra el bloque y abre otro. Las cámaras NO se
 * mezclan nunca.
 *
 * La ejecución (mover fotos, borrar filas, archivar) vive en
 * tools/compactar_estancias.php.
 */

/**
 * Agrupa estancias en bloques de presencia continua por persona+cámara.
 *
 * @param array<int, array<string, mixed>> $estancias filas con id, persona_id,
 *        camara_id, fecha_ini, fecha_fin (fechas "Y-m-d H:i:s")
 * @param int $gap_s hueco máximo (s) entre fin acumulado y el inicio siguiente
 * @return array<int, array{
 *   persona_id:int, camara_id:string, survivor:int, ids:array<int,int>,
 *   ini:string, fin:string, gap_ini_s:int|null, gap_fin_s:int|null,
 *   estancias:int, hay_hueco_previo:bool
 * }>
 */
function compactar_bloques(array $estancias, int $gap_s): array
{
    $porClave = [];
    foreach ($estancias as $e) {
        $id = (int)($e["id"] ?? 0);
        if ($id <= 0) {
            continue;
        }
        $pid = (int)($e["persona_id"] ?? 0);
        $cam = (string)($e["camara_id"] ?? "");
        $ini = (string)($e["fecha_ini"] ?? "");
        $fin = (string)($e["fecha_fin"] ?? "");
        if ($ini === "") {
            continue;
        }
        if ($fin === "" || strcmp($fin, $ini) < 0) {
            $fin = $ini;
        }
        $porClave[$pid . "\x00" . $cam][] = [
            "id" => $id,
            "persona_id" => $pid,
            "camara_id" => $cam,
            "fecha_ini" => $ini,
            "fecha_fin" => $fin,
        ];
    }

    $bloques = [];
    foreach ($porClave as $filas) {
        usort($filas, static function ($a, $b) {
            $c = strcmp($a["fecha_ini"], $b["fecha_ini"]);
            return $c !== 0 ? $c : ($a["id"] <=> $b["id"]);
        });
        $actual = null;
        $maxFin = null;   // fin máximo acumulado del bloque en curso
        foreach ($filas as $f) {
            $tIni = strtotime($f["fecha_ini"]);
            $tFin = strtotime($f["fecha_fin"]);
            if ($tIni === false) {
                continue;
            }
            if ($tFin === false || $tFin < $tIni) {
                $tFin = $tIni;
            }
            if ($actual !== null && ($tIni - $maxFin) <= $gap_s) {
                $actual["ids"][] = $f["id"];
                if (strcmp($f["fecha_ini"], $actual["ini"]) < 0) {
                    $actual["ini"] = $f["fecha_ini"];
                }
                if (strcmp($f["fecha_fin"], $actual["fin"]) > 0) {
                    $actual["fin"] = $f["fecha_fin"];
                }
                if ($tFin > $maxFin) {
                    $maxFin = $tFin;
                }
                $actual["estancias"]++;
                continue;
            }
            $hueco = $actual !== null ? ($tIni - $maxFin) : null;
            if ($actual !== null) {
                $actual["gap_fin_s"] = $hueco;
                $bloques[] = $actual;
            }
            $actual = [
                "persona_id" => $f["persona_id"],
                "camara_id" => $f["camara_id"],
                "survivor" => $f["id"],
                "ids" => [$f["id"]],
                "ini" => $f["fecha_ini"],
                "fin" => $f["fecha_fin"],
                "gap_ini_s" => $hueco,
                "gap_fin_s" => null,
                "estancias" => 1,
            ];
            $maxFin = $tFin;
        }
        if ($actual !== null) {
            $bloques[] = $actual;
        }
    }
    return $bloques;
}

/**
 * Ordena fotos de peor a mejor calidad (misma clave que la portada).
 *
 * @param array<int, array<string, mixed>> $fotos
 * @return array<int, array<string, mixed>>
 */
function compactar_fotos_de_peor_a_mejor(array $fotos): array
{
    usort($fotos, static function ($a, $b) {
        $ra = ["usable" => 3, "limited" => 2, "insufficient" => 1];
        $ka = [
            isset($a["original_sharpness"]) && $a["original_sharpness"] !== null ? 1 : 0,
            (float)($a["original_sharpness"] ?? 0.0),
            $ra[(string)($a["quality_label"] ?? "")] ?? 0,
            (string)($a["created"] ?? ""),
            (int)($a["id"] ?? 0),
        ];
        $kb = [
            isset($b["original_sharpness"]) && $b["original_sharpness"] !== null ? 1 : 0,
            (float)($b["original_sharpness"] ?? 0.0),
            $ra[(string)($b["quality_label"] ?? "")] ?? 0,
            (string)($b["created"] ?? ""),
            (int)($b["id"] ?? 0),
        ];
        return $ka <=> $kb;
    });
    return $fotos;
}
