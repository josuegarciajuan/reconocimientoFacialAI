<?php

declare(strict_types=1);

/*
 * libs/accesos.php — configuración de acceso (entradas/salidas) por local.
 *
 * Sustituye a camaras.puerta / camaras.salida (docs/specs/49-acceso-por-camaras-o-lineas.md).
 *
 *   modo 'camaras': cada cámara tiene UN sentido (entrada|salida); cada estancia
 *                   nueva en ella es un evento de acceso.
 *   modo 'lineas' : cada línea declara la dirección (1|2) que representa ENTRADA;
 *                   la contraria es SALIDA. Cada cruce válido es un evento.
 *
 * Los eventos se leen de la vista v_acceso_eventos (sql/2026-12-15-...).
 * Las funciones "puras" (sin BD) están al principio y las cubre
 * tests/accesos_test.php.
 */

require_once __DIR__ . "/db.php";

const ACCESO_MODOS = ["camaras", "lineas"];
const ACCESO_SENTIDOS = ["entrada", "salida"];

/* ------------------------------------------------------------------------- */
/* Lógica pura                                                               */
/* ------------------------------------------------------------------------- */

/** Dirección contraria (1 <-> 2); null si no es válida. */
function accesos_direccion_opuesta(int $direccion): ?int
{
    return match ($direccion) {
        1 => 2,
        2 => 1,
        default => null,
    };
}

/**
 * Traduce la dirección de un cruce al sentido de acceso según la dirección
 * configurada como ENTRADA. null = dirección inválida (cruce ignorado).
 */
function accesos_sentido_cruce(int $direccion, int $direccion_entrada): ?string
{
    if (!in_array($direccion, [1, 2], true) || !in_array($direccion_entrada, [1, 2], true)) {
        return null;
    }
    return $direccion === $direccion_entrada ? "entrada" : "salida";
}

/** +1 entrada, -1 salida, 0 desconocido. */
function accesos_delta_sentido(?string $sentido): int
{
    return match ($sentido) {
        "entrada" => 1,
        "salida" => -1,
        default => 0,
    };
}

/**
 * Valida y normaliza una configuración recibida del panel.
 *
 * @param array $cfg ['modo'=>string,
 *                    'camaras'=>[['camara_id'=>int,'sentido'=>string],...],
 *                    'lineas'=>[['linea_id'=>int,'direccion_entrada'=>int],...]]
 * @param int[] $camaras_local ids de cámaras del local
 * @param array<int,int> $lineas_activas linea_id => camara_id (líneas activas)
 * @return array{ok:bool,errores:string[],cfg:array}
 */
function accesos_validar_config(array $cfg, array $camaras_local, array $lineas_activas): array
{
    $errores = [];
    $modo = (string)($cfg["modo"] ?? "");
    if (!in_array($modo, ACCESO_MODOS, true)) {
        $errores[] = "Modo de acceso no válido.";
        $modo = "camaras";
    }
    $validas_cam = array_flip(array_map("intval", $camaras_local));

    $camaras = [];
    foreach ((array)($cfg["camaras"] ?? []) as $fila) {
        if (!is_array($fila)) {
            $errores[] = "Fila de cámara no válida.";
            continue;
        }
        $id = (int)($fila["camara_id"] ?? 0);
        $sentido = (string)($fila["sentido"] ?? "");
        if (!isset($validas_cam[$id])) {
            $errores[] = "La cámara $id no pertenece a este local.";
            continue;
        }
        if (!in_array($sentido, ACCESO_SENTIDOS, true)) {
            $errores[] = "Sentido no válido para la cámara $id.";
            continue;
        }
        if (isset($camaras[$id]) && $camaras[$id] !== $sentido) {
            $errores[] = "La cámara $id no puede ser entrada y salida a la vez.";
            continue;
        }
        $camaras[$id] = $sentido;
    }

    $lineas = [];
    foreach ((array)($cfg["lineas"] ?? []) as $fila) {
        if (!is_array($fila)) {
            $errores[] = "Fila de línea no válida.";
            continue;
        }
        $id = (int)($fila["linea_id"] ?? 0);
        $dir = (int)($fila["direccion_entrada"] ?? 0);
        if (!isset($lineas_activas[$id])) {
            $errores[] = "La línea $id no existe, está eliminada o no es de este local.";
            continue;
        }
        if (!in_array($dir, [1, 2], true)) {
            $errores[] = "Dirección de entrada no válida para la línea $id (1 o 2).";
            continue;
        }
        if (isset($lineas[$id]) && $lineas[$id] !== $dir) {
            $errores[] = "La línea $id tiene dos direcciones de entrada distintas.";
            continue;
        }
        $lineas[$id] = $dir;
    }

    return [
        "ok" => $errores === [],
        "errores" => $errores,
        "cfg" => ["modo" => $modo, "camaras" => $camaras, "lineas" => $lineas],
    ];
}

/**
 * Avisos no bloqueantes: falta entrada o salida en el modo activo.
 * @return string[]
 */
function accesos_avisos(array $cfg): array
{
    $avisos = [];
    if (($cfg["modo"] ?? "camaras") === "lineas") {
        if (!$cfg["lineas"]) {
            $avisos[] = "No hay ninguna línea seleccionada: no se detectarán entradas ni salidas.";
        }
        return $avisos;
    }
    $sentidos = array_values($cfg["camaras"] ?? []);
    if (!in_array("entrada", $sentidos, true)) {
        $avisos[] = "Ninguna cámara está marcada como ENTRADA.";
    }
    if (!in_array("salida", $sentidos, true)) {
        $avisos[] = "Ninguna cámara está marcada como SALIDA.";
    }
    return $avisos;
}

/**
 * Neto (entradas - salidas) de un conjunto de conteos bajo una configuración.
 *
 * @param array $cfg configuración normalizada
 * @param array<int,int> $conteo_camaras camara_id => nº de estancias nuevas
 * @param array<int,array<int,int>> $conteo_lineas linea_id => [direccion => nº cruces]
 */
function accesos_neto(array $cfg, array $conteo_camaras, array $conteo_lineas): int
{
    $neto = 0;
    if (($cfg["modo"] ?? "camaras") === "lineas") {
        foreach ($cfg["lineas"] as $linea_id => $dir_entrada) {
            foreach ((array)($conteo_lineas[$linea_id] ?? []) as $dir => $n) {
                $neto += accesos_delta_sentido(accesos_sentido_cruce((int)$dir, (int)$dir_entrada)) * (int)$n;
            }
        }
        return $neto;
    }
    foreach ($cfg["camaras"] as $camara_id => $sentido) {
        $neto += accesos_delta_sentido($sentido) * (int)($conteo_camaras[$camara_id] ?? 0);
    }
    return $neto;
}

/** Ajuste de aforo al cambiar de configuración: neto nuevo - neto anterior. */
function accesos_ajuste_aforo(int $neto_anterior, int $neto_nuevo): int
{
    return $neto_nuevo - $neto_anterior;
}

/**
 * Reconstruye la línea temporal del aforo de hoy a partir de los eventos del día.
 *
 * El aforo inicial se deduce por diferencia: inicial = aforo_actual - neto(eventos).
 * Así, al reproducir los eventos en orden siempre se llega al aforo actual, aunque
 * el día empezara con gente dentro o el aforo se haya fijado a mano.
 *
 * @param array $eventos eventos ordenados cronológicamente; cada uno debe traer
 *                       al menos 'sentido' ('entrada'|'salida'); los demás campos
 *                       se conservan tal cual.
 * @param int $aforo_actual aforo vigente del local (locales.aforo_actual).
 * @return array{inicial:int,final:int,entradas:int,salidas:int,aviso:string,eventos:array}
 */
function accesos_linea_tiempo(array $eventos, int $aforo_actual): array
{
    $neto = 0;
    $entradas = 0;
    $salidas = 0;
    foreach ($eventos as $ev) {
        $d = accesos_delta_sentido(isset($ev["sentido"]) ? (string)$ev["sentido"] : null);
        $neto += $d;
        if ($d > 0) {
            $entradas++;
        } elseif ($d < 0) {
            $salidas++;
        }
    }
    $inicial = $aforo_actual - $neto;
    $aviso = "";
    if ($inicial < 0) {
        $aviso = "El aforo inicial calculado es negativo: el aforo se fijó a mano o hay movimientos sin registrar.";
    }
    $acum = $inicial;
    $out = [];
    foreach ($eventos as $ev) {
        $d = accesos_delta_sentido(isset($ev["sentido"]) ? (string)$ev["sentido"] : null);
        if ($d === 0) {
            continue;
        }
        $acum += $d;
        $out[] = array_merge($ev, [
            "delta" => $d,
            "aforo_tras" => $acum,
        ]);
    }
    return [
        "inicial" => $inicial,
        "final" => $aforo_actual,
        "entradas" => $entradas,
        "salidas" => $salidas,
        "aviso" => $aviso,
        "eventos" => $out,
    ];
}

/** Placeholders "?,?,?" para un IN seguro; null si la lista está vacía. */
function accesos_in(array $ids): ?string
{
    return $ids ? implode(",", array_fill(0, count($ids), "?")) : null;
}

/* ------------------------------------------------------------------------- */
/* Lectura / escritura de configuración                                      */
/* ------------------------------------------------------------------------- */

/** Configuración guardada del local (ambos modos se conservan). */
function accesos_leer_config(int $local_id): array
{
    $loc = DB::selectOne("SELECT modo_acceso FROM locales WHERE id = ?", [$local_id]);
    $modo = $loc && in_array($loc["modo_acceso"], ACCESO_MODOS, true) ? (string)$loc["modo_acceso"] : "camaras";
    $camaras = [];
    foreach (DB::select("SELECT camara_id, sentido FROM acceso_camaras WHERE local_id = ?", [$local_id]) as $r) {
        $camaras[(int)$r["camara_id"]] = (string)$r["sentido"];
    }
    $lineas = [];
    foreach (DB::select("SELECT linea_id, direccion_entrada FROM acceso_lineas WHERE local_id = ?", [$local_id]) as $r) {
        $lineas[(int)$r["linea_id"]] = (int)$r["direccion_entrada"];
    }
    return ["modo" => $modo, "camaras" => $camaras, "lineas" => $lineas];
}

/** @return int[] ids de cámaras del local */
function accesos_camaras_local(int $local_id): array
{
    return array_map("intval", array_column(DB::select("SELECT id FROM camaras WHERE local_id = ?", [$local_id]), "id"));
}

/** @return array<int,int> linea_id => camara_id de las líneas activas del local */
function accesos_lineas_activas(int $local_id): array
{
    $out = [];
    foreach (DB::select(
        "SELECT l.id, l.camara_id FROM lineas l JOIN camaras c ON c.id = l.camara_id
         WHERE c.local_id = ? AND COALESCE(l.eliminada, 0) = 0",
        [$local_id]
    ) as $r) {
        $out[(int)$r["id"]] = (int)$r["camara_id"];
    }
    return $out;
}

/** Neto del día de hoy bajo una configuración, leyendo estancias/cruces reales. */
function accesos_neto_hoy(array $cfg): int
{
    $hoy = date("Y-m-d") . " 00:00:00";
    $conteo_cam = [];
    $conteo_lin = [];
    if (($cfg["modo"] ?? "camaras") === "lineas") {
        $ids = array_keys($cfg["lineas"]);
        $in = accesos_in($ids);
        if ($in !== null) {
            foreach (DB::select(
                "SELECT linea_id, direccion, COUNT(*) AS n FROM cruces_lineas
                 WHERE linea_id IN ($in) AND direccion IN (1, 2) AND COALESCE(capture_ts, fecha) >= ?
                 GROUP BY linea_id, direccion",
                array_merge($ids, [$hoy])
            ) as $r) {
                $conteo_lin[(int)$r["linea_id"]][(int)$r["direccion"]] = (int)$r["n"];
            }
        }
    } else {
        $ids = array_keys($cfg["camaras"]);
        $in = accesos_in($ids);
        if ($in !== null) {
            foreach (DB::select(
                "SELECT camara_id, COUNT(*) AS n FROM estancias
                 WHERE camara_id IN ($in) AND fecha_ini >= ? GROUP BY camara_id",
                array_merge($ids, [$hoy])
            ) as $r) {
                $conteo_cam[(int)$r["camara_id"]] = (int)$r["n"];
            }
        }
    }
    return accesos_neto($cfg, $conteo_cam, $conteo_lin);
}

/** Marca el local para que el conciliador regenere sus fichajes. */
function accesos_marcar_recalculo(int $local_id): void
{
    DB::execute("UPDATE locales SET acceso_recalc_pendiente = 1 WHERE id = ?", [$local_id]);
}

/** Marca recálculo del local al que pertenece un cruce (cambió su persona). */
function accesos_marcar_recalculo_cruce(int $cruce_id): void
{
    DB::execute(
        "UPDATE locales lo
           JOIN camaras c ON c.local_id = lo.id
           JOIN lineas l ON l.camara_id = c.id
           JOIN cruces_lineas cl ON cl.linea_id = l.id
            SET lo.acceso_recalc_pendiente = 1
          WHERE cl.id = ? AND lo.modo_acceso = 'lineas'",
        [$cruce_id]
    );
}

/**
 * Guarda la configuración de forma transaccional.
 *
 * Bloquea la fila del local, valida, ajusta `aforo_actual` con la diferencia
 * del neto de hoy entre la configuración anterior y la nueva, sustituye ambas
 * tablas y marca `acceso_recalc_pendiente`.
 *
 * @return array{ok:bool,errores:string[],avisos:string[],ajuste_aforo:int}
 */
function accesos_guardar_config(int $local_id, array $entrada): array
{
    $propio = DB::selectOne("SELECT id FROM locales WHERE id = ?", [$local_id]);
    if ($local_id <= 0 || !$propio) {
        return ["ok" => false, "errores" => ["Local no válido."], "avisos" => [], "ajuste_aforo" => 0];
    }
    $v = accesos_validar_config($entrada, accesos_camaras_local($local_id), accesos_lineas_activas($local_id));
    if (!$v["ok"]) {
        return ["ok" => false, "errores" => $v["errores"], "avisos" => [], "ajuste_aforo" => 0];
    }
    $nueva = $v["cfg"];

    DB::beginTransaction();
    try {
        $loc = DB::selectOne("SELECT aforo_actual FROM locales WHERE id = ? FOR UPDATE", [$local_id]);
        if (!$loc) {
            throw new RuntimeException("Local no encontrado.");
        }
        $anterior = accesos_leer_config($local_id);
        $ajuste = accesos_ajuste_aforo(accesos_neto_hoy($anterior), accesos_neto_hoy($nueva));

        DB::execute("DELETE FROM acceso_camaras WHERE local_id = ?", [$local_id]);
        foreach ($nueva["camaras"] as $camara_id => $sentido) {
            DB::execute(
                "INSERT INTO acceso_camaras (local_id, camara_id, sentido) VALUES (?, ?, ?)
                 ON DUPLICATE KEY UPDATE local_id = VALUES(local_id), sentido = VALUES(sentido)",
                [$local_id, $camara_id, $sentido]
            );
        }
        DB::execute("DELETE FROM acceso_lineas WHERE local_id = ?", [$local_id]);
        foreach ($nueva["lineas"] as $linea_id => $dir) {
            DB::execute(
                "INSERT INTO acceso_lineas (local_id, linea_id, direccion_entrada) VALUES (?, ?, ?)
                 ON DUPLICATE KEY UPDATE local_id = VALUES(local_id), direccion_entrada = VALUES(direccion_entrada)",
                [$local_id, $linea_id, $dir]
            );
        }
        DB::execute(
            "UPDATE locales SET modo_acceso = ?, aforo_actual = aforo_actual + ?, acceso_recalc_pendiente = 1
             WHERE id = ?",
            [$nueva["modo"], $ajuste, $local_id]
        );
        DB::commit();
    } catch (Throwable $e) {
        DB::rollBack();
        error_log("[accesos] guardar config local $local_id: " . $e->getMessage());
        return ["ok" => false, "errores" => ["No se pudo guardar la configuración."], "avisos" => [], "ajuste_aforo" => 0];
    }
    return ["ok" => true, "errores" => [], "avisos" => accesos_avisos($nueva), "ajuste_aforo" => $ajuste];
}

/* ------------------------------------------------------------------------- */
/* Hooks de aforo                                                            */
/* ------------------------------------------------------------------------- */

/**
 * Aplica ±1 al aforo del local si el evento cuenta según el modo vigente.
 * Bloquea la fila del local (FOR UPDATE) para no cruzarse con un cambio de
 * configuración; si ya hay una transacción abierta la reutiliza.
 *
 * @param string $fuente 'estancia' (id de cámara) | 'cruce' (id de línea + dirección)
 */
function accesos_aplicar_aforo(int $local_id, string $fuente, int $objeto_id, int $direccion = 0): void
{
    if ($local_id <= 0 || $objeto_id <= 0) {
        return;
    }
    $propia = !DB::inTransaction();
    if ($propia) {
        DB::beginTransaction();
    }
    try {
        $loc = DB::selectOne("SELECT modo_acceso FROM locales WHERE id = ? FOR UPDATE", [$local_id]);
        $delta = 0;
        if ($loc && $fuente === "estancia" && $loc["modo_acceso"] === "camaras") {
            $r = DB::selectOne(
                "SELECT sentido FROM acceso_camaras WHERE local_id = ? AND camara_id = ?",
                [$local_id, $objeto_id]
            );
            $delta = accesos_delta_sentido($r ? (string)$r["sentido"] : null);
        } elseif ($loc && $fuente === "cruce" && $loc["modo_acceso"] === "lineas") {
            $r = DB::selectOne(
                "SELECT direccion_entrada FROM acceso_lineas WHERE local_id = ? AND linea_id = ?",
                [$local_id, $objeto_id]
            );
            $delta = $r ? accesos_delta_sentido(accesos_sentido_cruce($direccion, (int)$r["direccion_entrada"])) : 0;
        }
        if ($delta !== 0) {
            DB::execute("UPDATE locales SET aforo_actual = aforo_actual + ? WHERE id = ?", [$delta, $local_id]);
        }
        if ($propia) {
            DB::commit();
        }
    } catch (Throwable $e) {
        if ($propia) {
            DB::rollBack();
        }
        error_log("[accesos] aforo local $local_id: " . $e->getMessage());
    }
}

/** Hook: estancia NUEVA en una cámara (modo cámaras). */
function accesos_hook_estancia_nueva($camara_id, $local_id): void
{
    accesos_aplicar_aforo((int)$local_id, "estancia", (int)$camara_id);
}

/** Hook: cruce NUEVO en una línea (modo líneas). Cuenta con o sin persona. */
function accesos_hook_cruce_nuevo(int $linea_id, int $direccion): void
{
    $r = DB::selectOne(
        "SELECT c.local_id FROM lineas l JOIN camaras c ON c.id = l.camara_id WHERE l.id = ?",
        [$linea_id]
    );
    if ($r) {
        accesos_aplicar_aforo((int)$r["local_id"], "cruce", $linea_id, $direccion);
    }
}

/* ------------------------------------------------------------------------- */
/* Consultas auxiliares sobre la vista (consumidores del panel)              */
/* ------------------------------------------------------------------------- */

/**
 * URL de la foto asociada a un evento de acceso ("" si no hay).
 * estancia -> primera foto de la estancia; cruce -> portada del avistamiento asociado.
 */
function accesos_foto_url(string $fuente, int $fuente_id): string
{
    require_once __DIR__ . "/fotos.php";
    if ($fuente === "estancia") {
        return foto_estancia_url($fuente_id);
    }
    $id = accesos_foto_cruce_id($fuente_id);
    return $id > 0 ? "./caras_procesadas/" . $id . ".jpg" : "";
}

/** id de la foto (portada) del avistamiento asociado a un cruce, o 0. */
function accesos_foto_cruce_id(int $cruce_id): int
{
    require_once __DIR__ . "/fotos.php";
    $rows = DB::select(
        "SELECT f.id FROM cruces_lineas cl JOIN fotos f ON f.avistamiento_id = cl.avistamiento_id
         WHERE cl.id = ? ORDER BY f.es_portada DESC, f.id ASC LIMIT 5",
        [$cruce_id]
    );
    foreach ($rows as $r) {
        if (foto_existe((int)$r["id"])) {
            return (int)$r["id"];
        }
    }
    return 0;
}

/** IDs de cámaras con un sentido dado, según el modo y la configuración. */
function accesos_camaras_por_sentido(int $local_id, string $sentido): array
{
    $cfg = accesos_leer_config($local_id);
    if ($cfg["modo"] === "lineas") {
        // En modo líneas las "cámaras de acceso" son las que tienen alguna línea configurada.
        $lineas = accesos_lineas_activas($local_id);
        $out = [];
        foreach (array_keys($cfg["lineas"]) as $lid) {
            if (isset($lineas[$lid])) {
                $out[$lineas[$lid]] = $lineas[$lid];
            }
        }
        return array_values($out);
    }
    return array_keys(array_filter($cfg["camaras"], static fn($s) => $s === $sentido));
}
