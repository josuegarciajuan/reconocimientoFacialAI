<?php

declare(strict_types=1);

/*
 * libs/rutas_sesiones.php — RUTA = sesión de actividad de una persona en un local.
 *
 * Definición (docs/specs/04-spec-rutas.md + 45-trayectos-3d.md):
 *   - Una ruta empieza con la primera evidencia fiable (estancia o cruce) y
 *     termina cuando pasan MÁS de N minutos sin evidencias (N configurable por
 *     local en `locales.ruta_inactividad_minutos`, por defecto 30). Un hueco de
 *     exactamente N minutos sigue en la misma ruta.
 *   - Evidencias admitidas: TODAS las estancias de la persona y los cruces de
 *     línea con `estado_asociacion IN ('identificado_auto','identificado_manual')`.
 *   - Una estancia es una PARADA (fecha_ini..fecha_fin); un cruce es un hito
 *     instantáneo. Un cruce que cae dentro de una estancia de su misma cámara
 *     NO se descarta: se anida como sub-evento de la parada (no crea movimiento).
 *   - El hueco se mide desde el fin efectivo acumulado de la evidencia anterior
 *     (fecha_fin de la estancia o instante del cruce; con solapes, el máximo).
 *   - Orden estable: instante, tipo (estancia antes que cruce) e id.
 *   - Un evento pertenece a una única ruta.
 *
 * El índice (`rutas_sesiones` + `rutas_eventos`) es REGENERABLE: la fuente de
 * verdad son `estancias` y `cruces_lineas`. `rutas_reconstruir_persona()` lo
 * reconstruye de forma transaccional e idempotente conservando los ids.
 *
 * Las funciones "puras" (sin BD) están al principio y las cubre
 * tests/rutas_sesiones_test.php. Requiere la migración
 * `sql/2026-12-29-rutas-sesiones.sql`.
 */

require_once __DIR__ . "/db.php";
require_once __DIR__ . "/etiquetas.php";
require_once __DIR__ . "/fotos.php";
require_once __DIR__ . "/rutas.php";
require_once __DIR__ . "/rutas3d.php";

/** Versión del algoritmo de cálculo (cambiarla fuerza recálculo). */
const RUTAS_SESION_VERSION = 1;
/** Inactividad por defecto (minutos) si el local no tiene config válida. */
const RUTAS_SESION_INACTIVIDAD_DEFECTO = 30;
/** Rango válido de `locales.ruta_inactividad_minutos`. */
const RUTAS_SESION_INACTIVIDAD_MIN = 1;
const RUTAS_SESION_INACTIVIDAD_MAX = 1440;
/** Estados de asociación de cruce admitidos como evidencia fiable. */
const RUTAS_SESION_ESTADOS_CRUCE = ["identificado_auto", "identificado_manual"];

/* ------------------------------------------------------------------------- */
/* Lógica pura (sin BD, testeable)                                           */
/* ------------------------------------------------------------------------- */

/**
 * Epoch (int) desde epoch o datetime 'Y-m-d H:i:s'; null si no es válido.
 */
function rutas_sesiones_instante($valor): ?int
{
    if ($valor === null || $valor === "") {
        return null;
    }
    if (is_int($valor) || is_float($valor)) {
        $v = (int)$valor;
        return $v > 0 ? $v : null;
    }
    if (is_string($valor)) {
        $v = trim($valor);
        if ($v === "") {
            return null;
        }
        if (is_numeric($v)) {
            $n = (int)$v;
            return $n > 0 ? $n : null;
        }
        if (str_starts_with($v, "0000-00-00")) {
            return null;
        }
        $ts = strtotime($v);
        return $ts !== false && $ts > 0 ? $ts : null;
    }
    return null;
}

/**
 * Orden cronológico estable: por instante, desempate por tipo (estancia antes
 * que cruce) y por id.
 */
function rutas_sesiones_ordenar(array $eventos): array
{
    $out = array_values($eventos);
    usort($out, static function (array $a, array $b): int
    {
        $rango = static fn(array $e): int => (($e["tipo"] ?? "") === "cruce") ? 1 : 0;
        return [
            (int)($a["t_ini"] ?? 0),
            $rango($a),
            (int)($a["id"] ?? 0),
        ] <=> [
            (int)($b["t_ini"] ?? 0),
            $rango($b),
            (int)($b["id"] ?? 0),
        ];
    });
    return $out;
}

/**
 * Normaliza una lista de evidencias a la forma canónica, las ordena y anida
 * los cruces que caen dentro de una estancia de su misma cámara.
 *
 * Entrada: lista de ['tipo'=>'estancia'|'cruce','id'=>int,'t_ini'=>int|datetime,
 *   't_fin'=>int|datetime|null,'camara_id'=>int,'linea_id'=>?int, ...].
 * (Si ya trae 'anidados', se aplanan y se vuelven a anidar: idempotente.)
 *
 * Salida: eventos de primer nivel ordenados, cada uno con
 *   ['tipo','id','t_ini','t_fin','camara_id','linea_id','anidados'=>[...]].
 * Los cruces anidados conservan su forma y viven dentro de `anidados`.
 */
function rutas_sesiones_normalizar_evidencias(array $evidencias): array
{
    $planos = [];
    $vistos = [];
    $recoger = static function (array $e) use (&$recoger, &$planos, &$vistos): void
    {
        $tipo = (string)($e["tipo"] ?? "");
        if ($tipo !== "estancia" && $tipo !== "cruce") {
            return;
        }
        $id = (int)($e["id"] ?? 0);
        if ($id <= 0) {
            return;
        }
        $clave = $tipo . ":" . $id;
        if (isset($vistos[$clave])) {
            return;
        }
        $t_ini = rutas_sesiones_instante($e["t_ini"] ?? ($e["t"] ?? null));
        if ($t_ini === null) {
            return;
        }
        $t_fin = $tipo === "estancia"
            ? (rutas_sesiones_instante($e["t_fin"] ?? null) ?? $t_ini)
            : $t_ini;
        if ($t_fin < $t_ini) {
            $t_fin = $t_ini;
        }
        $vistos[$clave] = true;
        $planos[] = [
            "tipo" => $tipo,
            "id" => $id,
            "t_ini" => $t_ini,
            "t_fin" => $t_fin,
            "camara_id" => (int)($e["camara_id"] ?? 0),
            "linea_id" => isset($e["linea_id"]) && $e["linea_id"] !== null ? (int)$e["linea_id"] : null,
            "anidados" => [],
        ];
        foreach (($e["anidados"] ?? []) as $a) {
            if (is_array($a)) {
                $recoger(["tipo" => "cruce"] + $a + ["linea_id" => $a["linea_id"] ?? null]);
            }
        }
    };
    foreach ($evidencias as $e) {
        if (is_array($e)) {
            $recoger($e);
        }
    }
    return rutas_sesiones_anidar(rutas_sesiones_ordenar($planos));
}

/**
 * Anida los cruces dentro de la estancia de su misma cámara que los contiene
 * (t_ini <= cruce <= t_fin). Asume eventos ya ordenados cronológicamente.
 * Un cruce anidado deja de ser evento de primer nivel pero sigue siendo
 * evidencia (cuenta en `num_cruces`).
 */
function rutas_sesiones_anidar(array $eventos): array
{
    $out = [];
    foreach ($eventos as $ev) {
        $ev["anidados"] = $ev["anidados"] ?? [];
        if (($ev["tipo"] ?? "") === "cruce") {
            $anidado = false;
            foreach ($out as $i => $top) {
                if (($top["tipo"] ?? "") !== "estancia") {
                    continue;
                }
                if ((int)$top["camara_id"] !== (int)($ev["camara_id"] ?? 0)) {
                    continue;
                }
                if ((int)$ev["t_ini"] >= (int)$top["t_ini"] && (int)$ev["t_ini"] <= (int)$top["t_fin"]) {
                    $out[$i]["anidados"][] = $ev;
                    $anidado = true;
                    break;
                }
            }
            if ($anidado) {
                continue;
            }
        }
        $out[] = $ev;
    }
    return $out;
}

/**
 * Resumen de una sesión (lista ordenada de eventos de primer nivel, con sus
 * `anidados`). Los cruces anidados cuentan en `num_cruces` pero no cambian
 * `primer_*` / `ultimo_*` (que son eventos de primer nivel).
 */
function rutas_sesiones_resumen(array $eventos): array
{
    $t_ini = null;
    $t_fin = null;
    $numEst = 0;
    $numCruces = 0;
    $camaras = [];
    $primero = null;
    $ultimo = null;
    foreach ($eventos as $ev) {
        $ti = (int)($ev["t_ini"] ?? 0);
        $tf = (int)($ev["t_fin"] ?? $ti);
        if ($t_ini === null || $ti < $t_ini) {
            $t_ini = $ti;
        }
        if ($t_fin === null || $tf > $t_fin) {
            $t_fin = $tf;
        }
        if (($ev["tipo"] ?? "") === "estancia") {
            $numEst++;
        } else {
            $numCruces++;
        }
        $cam = (int)($ev["camara_id"] ?? 0);
        if ($cam > 0) {
            $camaras[$cam] = true;
        }
        foreach (($ev["anidados"] ?? []) as $a) {
            $numCruces++;
        }
        if ($primero === null) {
            $primero = $ev;
        }
        $ultimo = $ev;
    }
    return [
        "t_ini" => $t_ini,
        "t_fin" => $t_fin,
        "fecha_ini" => $t_ini !== null ? date("Y-m-d H:i:s", $t_ini) : null,
        "fecha_fin_evidencia" => $t_fin !== null ? date("Y-m-d H:i:s", $t_fin) : null,
        "num_estancias" => $numEst,
        "num_cruces" => $numCruces,
        "num_camaras" => count($camaras),
        "primer_tipo" => $primero["tipo"] ?? null,
        "primer_evidencia_id" => $primero ? (int)$primero["id"] : null,
        "ultimo_tipo" => $ultimo["tipo"] ?? null,
        "ultimo_evidencia_id" => $ultimo ? (int)$ultimo["id"] : null,
        "duracion_s" => ($t_ini !== null && $t_fin !== null) ? max(0, $t_fin - $t_ini) : 0,
    ];
}

/**
 * Agrupa eventos normalizados (con sus anidados) en sesiones cortando cuando
 * el hueco desde el fin efectivo acumulado supera `$umbral_min` minutos. Un
 * hueco igual al umbral NO corta.
 *
 * @return array lista de ['eventos'=>[...], 'resumen'=>[...]]
 */
function rutas_sesiones_agrupar(array $eventos, int $umbral_min): array
{
    $umbral_s = max(0, $umbral_min) * 60;
    $grupos = [];
    $actual = [];
    $fin_efectivo = null;
    foreach ($eventos as $ev) {
        $t_ini = (int)($ev["t_ini"] ?? 0);
        $t_fin = (int)($ev["t_fin"] ?? $t_ini);
        if (!$actual) {
            $actual = [$ev];
            $fin_efectivo = $t_fin;
            continue;
        }
        if (($t_ini - (int)$fin_efectivo) > $umbral_s) {
            $grupos[] = $actual;
            $actual = [$ev];
            $fin_efectivo = $t_fin;
            continue;
        }
        $actual[] = $ev;
        if ($t_fin > $fin_efectivo) {
            $fin_efectivo = $t_fin;
        }
    }
    if ($actual) {
        $grupos[] = $actual;
    }
    $out = [];
    foreach ($grupos as $evs) {
        $out[] = ["eventos" => $evs, "resumen" => rutas_sesiones_resumen($evs)];
    }
    return $out;
}

/**
 * Construye las sesiones a partir de evidencias crudas (normaliza, ordena,
 * anida y agrupa).
 *
 * @return array lista de ['eventos'=>[...], 'resumen'=>[...]]
 */
function rutas_sesiones_construir(array $evidencias, int $umbral_min): array
{
    return rutas_sesiones_agrupar(rutas_sesiones_normalizar_evidencias($evidencias), $umbral_min);
}

/**
 * Estado DERIVADO de una sesión: `en_curso` si `ahora - fin_efectivo` no supera
 * el umbral; `cerrada` si lo supera. `$ahora` inyectable para tests.
 *
 * @param array $resumen salida de rutas_sesiones_resumen() (usa t_fin o fecha_fin_evidencia)
 */
function rutas_sesiones_estado(array $resumen, int $umbral_min, ?int $ahora = null): string
{
    $ahora = $ahora ?? time();
    $fin = $resumen["t_fin"] ?? null;
    if ($fin === null && isset($resumen["fecha_fin_evidencia"])) {
        $fin = rutas_sesiones_instante($resumen["fecha_fin_evidencia"]);
    }
    if ($fin === null) {
        return "cerrada";
    }
    $umbral_s = max(1, $umbral_min) * 60;
    return (($ahora - (int)$fin) <= $umbral_s) ? "en_curso" : "cerrada";
}

/**
 * Claves canónicas "tipo:id" de todas las evidencias de una sesión (primer
 * nivel + anidadas). Útil para emparejar con filas existentes.
 *
 * @return string[]
 */
function rutas_sesiones_claves(array $eventos): array
{
    $claves = [];
    foreach ($eventos as $ev) {
        $claves[] = (string)($ev["tipo"] ?? "") . ":" . (int)($ev["id"] ?? 0);
        foreach (($ev["anidados"] ?? []) as $a) {
            $claves[] = (string)($a["tipo"] ?? "cruce") . ":" . (int)($a["id"] ?? 0);
        }
    }
    return $claves;
}

/**
 * Evidencias de una sesión en orden cronológico plano (primer nivel + anidadas),
 * como lista de ['tipo','id']. Es lo que se guarda en `rutas_eventos`.
 *
 * @return array<int,array{tipo:string,id:int}>
 */
function rutas_sesiones_evidencias_planas(array $eventos): array
{
    $tmp = [];
    foreach ($eventos as $ev) {
        $tmp[] = [
            "tipo" => (string)$ev["tipo"],
            "id" => (int)$ev["id"],
            "t_ini" => (int)$ev["t_ini"],
        ];
        foreach (($ev["anidados"] ?? []) as $a) {
            $tmp[] = [
                "tipo" => (string)($a["tipo"] ?? "cruce"),
                "id" => (int)$a["id"],
                "t_ini" => (int)$a["t_ini"],
            ];
        }
    }
    usort($tmp, static function (array $a, array $b): int
    {
        return [
            $a["t_ini"],
            $a["tipo"] === "cruce" ? 1 : 0,
            $a["id"],
        ] <=> [
            $b["t_ini"],
            $b["tipo"] === "cruce" ? 1 : 0,
            $b["id"],
        ];
    });
    return array_map(static fn(array $e): array => ["tipo" => $e["tipo"], "id" => $e["id"]], $tmp);
}

/**
 * Empareja sesiones calculadas con filas existentes para conservar sus ids:
 *   1) si la sesión comparte su PRIMERA evidencia con una fila existente, se
 *      reutiliza esa fila (la de menor id si hubiera varias);
 *   2) si no, se reutiliza la primera fila libre que comparta CUALQUIER evidencia;
 *   3) si no hay ninguna, null (se creará una ruta nueva).
 *
 * @param array $sesiones salida de rutas_sesiones_agrupar()
 * @param array $existentes [['id'=>int, 'claves'=>string[]], ...] (orden por id)
 * @return array<int,?int> índice de sesión => id existente reutilizado
 */
function rutas_sesiones_emparejar(array $sesiones, array $existentes): array
{
    $usados = [];
    $mapa = [];
    foreach ($sesiones as $i => $s) {
        $mapa[$i] = null;
        $evs = $s["eventos"] ?? [];
        if (!$evs) {
            continue;
        }
        $primera = (string)$evs[0]["tipo"] . ":" . (int)$evs[0]["id"];
        foreach ($existentes as $ex) {
            $id = (int)$ex["id"];
            if (isset($usados[$id])) {
                continue;
            }
            $claves = array_flip($ex["claves"] ?? []);
            if (isset($claves[$primera])) {
                $mapa[$i] = $id;
                $usados[$id] = true;
                break;
            }
        }
    }
    foreach ($sesiones as $i => $s) {
        if ($mapa[$i] !== null) {
            continue;
        }
        $clavesS = array_flip(rutas_sesiones_claves($s["eventos"] ?? []));
        foreach ($existentes as $ex) {
            $id = (int)$ex["id"];
            if (isset($usados[$id])) {
                continue;
            }
            $clavesE = array_flip($ex["claves"] ?? []);
            if (array_intersect_key($clavesS, $clavesE)) {
                $mapa[$i] = $id;
                $usados[$id] = true;
                break;
            }
        }
    }
    return $mapa;
}

/* ------------------------------------------------------------------------- */
/* Configuración y lectura de evidencias (BD)                                */
/* ------------------------------------------------------------------------- */

/** Minutos de inactividad configurados para el local (fallback 30). */
function rutas_config_inactividad_minutos(int $local_id): int
{
    $defecto = RUTAS_SESION_INACTIVIDAD_DEFECTO;
    if ($local_id <= 0) {
        return $defecto;
    }
    try {
        $r = DB::selectOne(
            "SELECT ruta_inactividad_minutos FROM locales WHERE id = ?",
            [$local_id]
        );
    } catch (Throwable $e) {
        // Migración no aplicada todavía: se usa el fallback.
        return $defecto;
    }
    if (!$r || $r["ruta_inactividad_minutos"] === null) {
        return $defecto;
    }
    $v = (int)$r["ruta_inactividad_minutos"];
    if ($v <= 0) {
        return $defecto;
    }
    return max(RUTAS_SESION_INACTIVIDAD_MIN, min(RUTAS_SESION_INACTIVIDAD_MAX, $v));
}

/**
 * Evidencias fiables de una persona en un local, normalizadas y ordenadas:
 * todas sus estancias + cruces con estado fiables (persona efectiva del cruce,
 * misma regla que cruces_persona_efectiva_sql()).
 *
 * El filtro `$desde`/`$hasta` (epoch, opcional) es de SOLAPE con el rango; la
 * reconstrucción completa no lo usa para no partir sesiones.
 *
 * @return array eventos normalizados (primer nivel con `anidados`)
 */
function rutas_evidencias_persona(
    int $local_id,
    int $persona_id,
    ?int $desde = null,
    ?int $hasta = null
): array {
    if ($local_id <= 0 || $persona_id <= 0) {
        return [];
    }
    $evidencias = [];

    // 1) Estancias (siempre, con o sin entrada/salida).
    $where = ["e.persona_id = ?", "c.local_id = ?"];
    $params = [$persona_id, $local_id];
    if ($desde !== null && $desde > 0) {
        $where[] = "e.fecha_fin >= ?";
        $params[] = date("Y-m-d H:i:s", $desde);
    }
    if ($hasta !== null && $hasta > 0) {
        $where[] = "e.fecha_ini <= ?";
        $params[] = date("Y-m-d H:i:s", $hasta);
    }
    $estancias = DB::select(
        "SELECT e.id, e.camara_id, e.fecha_ini, e.fecha_fin
           FROM estancias e
           JOIN camaras c ON c.id = e.camara_id
          WHERE " . implode(" AND ", $where),
        $params
    );
    foreach ($estancias as $e) {
        $evidencias[] = [
            "tipo" => "estancia",
            "id" => (int)$e["id"],
            "t_ini" => (string)$e["fecha_ini"],
            "t_fin" => (string)$e["fecha_fin"],
            "camara_id" => (int)$e["camara_id"],
            "linea_id" => null,
        ];
    }

    // 2) Cruces fiables. Persona efectiva del cruce (misma expresión que
    //    cruces_persona_efectiva_sql(): bloqueo manual manda; si no,
    //    avistamiento y, en su defecto, la caché cl.persona_id).
    $where = [
        "c.local_id = ?",
        "cl.estado_asociacion IN (?, ?)",
        "(CASE WHEN cl.asociacion_bloqueada = 1 THEN cl.persona_id
               ELSE COALESCE(av.persona_id, cl.persona_id) END) = ?",
    ];
    $params = [$local_id, RUTAS_SESION_ESTADOS_CRUCE[0], RUTAS_SESION_ESTADOS_CRUCE[1], $persona_id];
    if ($desde !== null && $desde > 0) {
        $where[] = "COALESCE(cl.capture_ts, cl.fecha) >= ?";
        $params[] = date("Y-m-d H:i:s", $desde);
    }
    if ($hasta !== null && $hasta > 0) {
        $where[] = "COALESCE(cl.capture_ts, cl.fecha) <= ?";
        $params[] = date("Y-m-d H:i:s", $hasta);
    }
    $cruces = DB::select(
        "SELECT cl.id, cl.linea_id, COALESCE(cl.capture_ts, cl.fecha) AS instante, l.camara_id
           FROM cruces_lineas cl
           JOIN lineas l ON l.id = cl.linea_id
           JOIN camaras c ON c.id = l.camara_id
           LEFT JOIN avistamientos av ON av.id = cl.avistamiento_id
          WHERE " . implode(" AND ", $where),
        $params
    );
    foreach ($cruces as $cr) {
        $evidencias[] = [
            "tipo" => "cruce",
            "id" => (int)$cr["id"],
            "t_ini" => (string)$cr["instante"],
            "t_fin" => (string)$cr["instante"],
            "camara_id" => (int)$cr["camara_id"],
            "linea_id" => (int)$cr["linea_id"],
        ];
    }

    return rutas_sesiones_normalizar_evidencias($evidencias);
}

/* ------------------------------------------------------------------------- */
/* Reconstrucción del índice (transaccional e idempotente)                   */
/* ------------------------------------------------------------------------- */

/** ¿La fila existente ya coincide con la sesión calculada? */
function rutas_sesiones_sin_cambios(
    array $fila,
    array $eventos_existentes,
    array $resumen,
    array $eventos_nuevos
): bool {
    $iguales = ((string)$fila["fecha_ini"] === (string)$resumen["fecha_ini"])
        && ((string)$fila["fecha_fin_evidencia"] === (string)$resumen["fecha_fin_evidencia"])
        && ((int)$fila["num_estancias"] === (int)$resumen["num_estancias"])
        && ((int)$fila["num_cruces"] === (int)$resumen["num_cruces"])
        && ((int)$fila["num_camaras"] === (int)$resumen["num_camaras"])
        && ((string)$fila["primer_tipo"] === (string)$resumen["primer_tipo"])
        && ((int)$fila["primer_evidencia_id"] === (int)$resumen["primer_evidencia_id"])
        && ((string)$fila["ultimo_tipo"] === (string)$resumen["ultimo_tipo"])
        && ((int)$fila["ultimo_evidencia_id"] === (int)$resumen["ultimo_evidencia_id"])
        && ((int)$fila["version_calculo"] === RUTAS_SESION_VERSION);
    if (!$iguales) {
        return false;
    }
    return $eventos_existentes === $eventos_nuevos;
}

/** Sustituye las filas de `rutas_eventos` de una ruta por la lista dada. */
function rutas_sesiones_guardar_eventos(int $ruta_id, array $eventos): void
{
    DB::execute("DELETE FROM rutas_eventos WHERE ruta_id = ?", [$ruta_id]);
    $orden = 0;
    foreach ($eventos as $ev) {
        $tipo = (string)$ev["tipo"];
        DB::execute(
            "INSERT INTO rutas_eventos (ruta_id, tipo, estancia_id, cruce_id, orden)
             VALUES (?, ?, ?, ?, ?)",
            [
                $ruta_id,
                $tipo,
                $tipo === "estancia" ? (int)$ev["id"] : null,
                $tipo === "cruce" ? (int)$ev["id"] : null,
                $orden++,
            ]
        );
    }
}

/**
 * Reconstruye el índice de rutas de una persona en un local a partir de las
 * evidencias actuales. Conserva los ids existentes cuando la sesión comparte
 * evidencia; retira las sesiones que ya no corresponden a ninguna evidencia.
 *
 * Es IDEMPOTENTE: una segunda pasada devuelve todos los contadores a 0.
 * Transaccional cuando el llamador no tiene una transacción abierta.
 *
 * Opciones: `dry_run` => true calcula los contadores sin escribir.
 *
 * @return array{creadas:int,actualizadas:int,retiradas:int}
 */
function rutas_reconstruir_persona(int $local_id, int $persona_id, array $opciones = []): array
{
    $contadores = ["creadas" => 0, "actualizadas" => 0, "retiradas" => 0];
    if ($local_id <= 0 || $persona_id <= 0) {
        return $contadores;
    }
    $dryRun = !empty($opciones["dry_run"]);
    $umbral = rutas_config_inactividad_minutos($local_id);
    $evidencias = rutas_evidencias_persona($local_id, $persona_id);
    $sesiones = rutas_sesiones_agrupar($evidencias, $umbral);

    // Filas existentes y sus evidencias.
    $existentes = DB::select(
        "SELECT * FROM rutas_sesiones WHERE local_id = ? AND persona_id = ? ORDER BY id ASC",
        [$local_id, $persona_id]
    );
    $evPorRuta = [];
    if ($existentes) {
        $ids = array_map(static fn(array $r): int => (int)$r["id"], $existentes);
        $in = implode(",", array_fill(0, count($ids), "?"));
        $rows = DB::select(
            "SELECT ruta_id, tipo, estancia_id, cruce_id
               FROM rutas_eventos
              WHERE ruta_id IN ($in)
              ORDER BY ruta_id ASC, orden ASC, id ASC",
            $ids
        );
        foreach ($rows as $r) {
            $tipo = (string)$r["tipo"];
            $evId = $tipo === "estancia" ? (int)$r["estancia_id"] : (int)$r["cruce_id"];
            $evPorRuta[(int)$r["ruta_id"]][] = ["tipo" => $tipo, "id" => $evId];
        }
    }
    $exPlan = [];
    $filaPorId = [];
    foreach ($existentes as $fila) {
        $rid = (int)$fila["id"];
        $filaPorId[$rid] = $fila;
        $claves = [];
        foreach ($evPorRuta[$rid] ?? [] as $ev) {
            $claves[] = $ev["tipo"] . ":" . $ev["id"];
        }
        $exPlan[] = ["id" => $rid, "claves" => $claves];
    }
    $mapa = rutas_sesiones_emparejar($sesiones, $exPlan);

    $usados = [];
    foreach ($mapa as $rid) {
        if ($rid !== null) {
            $usados[$rid] = true;
        }
    }
    $retirar = [];
    foreach ($exPlan as $ex) {
        if (!isset($usados[(int)$ex["id"]])) {
            $retirar[] = (int)$ex["id"];
        }
    }

    if ($dryRun) {
        $contadores["retiradas"] = count($retirar);
        foreach ($sesiones as $i => $s) {
            $rid = $mapa[$i];
            if ($rid === null) {
                $contadores["creadas"]++;
                continue;
            }
            $nuevos = rutas_sesiones_evidencias_planas($s["eventos"]);
            if (!rutas_sesiones_sin_cambios(
                $filaPorId[$rid],
                $evPorRuta[$rid] ?? [],
                $s["resumen"],
                $nuevos
            )) {
                $contadores["actualizadas"]++;
            }
        }
        return $contadores;
    }

    $propiaTx = !DB::inTransaction();
    if ($propiaTx) {
        DB::beginTransaction();
    }
    try {
        // 1) Retirar las sesiones que ya no corresponden a ninguna evidencia.
        foreach ($retirar as $rid) {
            DB::execute("DELETE FROM rutas_eventos WHERE ruta_id = ?", [$rid]);
            DB::execute(
                "DELETE FROM rutas_sesiones WHERE id = ? AND local_id = ? AND persona_id = ?",
                [$rid, $local_id, $persona_id]
            );
            $contadores["retiradas"]++;
        }
        // 2) Actualizar las reutilizadas / crear las nuevas.
        foreach ($sesiones as $i => $s) {
            $res = $s["resumen"];
            $nuevos = rutas_sesiones_evidencias_planas($s["eventos"]);
            $rid = $mapa[$i];
            if ($rid !== null) {
                if (rutas_sesiones_sin_cambios(
                    $filaPorId[$rid],
                    $evPorRuta[$rid] ?? [],
                    $res,
                    $nuevos
                )) {
                    continue;
                }
                DB::execute(
                    "UPDATE rutas_sesiones
                        SET fecha_ini = ?, fecha_fin_evidencia = ?, num_estancias = ?,
                            num_cruces = ?, num_camaras = ?, primer_tipo = ?,
                            primer_evidencia_id = ?, ultimo_tipo = ?, ultimo_evidencia_id = ?,
                            version_calculo = ?
                      WHERE id = ? AND local_id = ?",
                    [
                        $res["fecha_ini"],
                        $res["fecha_fin_evidencia"],
                        (int)$res["num_estancias"],
                        (int)$res["num_cruces"],
                        (int)$res["num_camaras"],
                        (string)$res["primer_tipo"],
                        (int)$res["primer_evidencia_id"],
                        (string)$res["ultimo_tipo"],
                        (int)$res["ultimo_evidencia_id"],
                        RUTAS_SESION_VERSION,
                        $rid,
                        $local_id,
                    ]
                );
                rutas_sesiones_guardar_eventos($rid, $nuevos);
                $contadores["actualizadas"]++;
            } else {
                $nuevoId = DB::insert(
                    "INSERT INTO rutas_sesiones
                        (local_id, persona_id, fecha_ini, fecha_fin_evidencia, num_estancias,
                         num_cruces, num_camaras, primer_tipo, primer_evidencia_id,
                         ultimo_tipo, ultimo_evidencia_id, version_calculo)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        $local_id,
                        $persona_id,
                        $res["fecha_ini"],
                        $res["fecha_fin_evidencia"],
                        (int)$res["num_estancias"],
                        (int)$res["num_cruces"],
                        (int)$res["num_camaras"],
                        (string)$res["primer_tipo"],
                        (int)$res["primer_evidencia_id"],
                        (string)$res["ultimo_tipo"],
                        (int)$res["ultimo_evidencia_id"],
                        RUTAS_SESION_VERSION,
                    ]
                );
                rutas_sesiones_guardar_eventos($nuevoId, $nuevos);
                $contadores["creadas"]++;
            }
        }
        if ($propiaTx) {
            DB::commit();
        }
    } catch (Throwable $e) {
        if ($propiaTx && DB::inTransaction()) {
            DB::rollBack();
        }
        throw $e;
    }
    return $contadores;
}

/* ------------------------------------------------------------------------- */
/* Cola de recálculo                                                         */
/* ------------------------------------------------------------------------- */

/**
 * Encola (o actualiza) el recálculo de rutas de una persona. Idempotente por
 * (local_id, persona_id): conserva el MENOR `desde`. Nunca lanza hacia arriba:
 * si el índice aún no existe, solo deja constancia en el log.
 *
 * @param int|null $desde epoch (opcional) de la primera evidencia afectada
 */
function rutas_marcar_recalculo(int $local_id, int $persona_id, ?int $desde = null, string $motivo = ''): void
{
    if ($local_id <= 0 || $persona_id <= 0) {
        return;
    }
    $desdeDt = ($desde !== null && $desde > 0) ? date("Y-m-d H:i:s", $desde) : null;
    $motivo = substr(trim($motivo), 0, 255);
    try {
        DB::execute(
            "INSERT INTO rutas_recalculo_pendiente (local_id, persona_id, desde, motivo, solicitado_en)
             VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP(3))
             ON DUPLICATE KEY UPDATE
                desde = CASE
                    WHEN VALUES(desde) IS NULL THEN desde
                    WHEN desde IS NULL THEN VALUES(desde)
                    WHEN VALUES(desde) < desde THEN VALUES(desde)
                    ELSE desde END,
                motivo = VALUES(motivo),
                solicitado_en = CURRENT_TIMESTAMP(3)",
            [$local_id, $persona_id, $desdeDt, $motivo]
        );
    } catch (Throwable $e) {
        error_log("[rutas_sesiones] marcar recalculo local $local_id persona $persona_id: " . $e->getMessage());
    }
}

/** Local de una persona (personas.local_id o, si no, el de sus estancias). */
function rutas_local_de_persona(int $persona_id): int
{
    if ($persona_id <= 0) {
        return 0;
    }
    try {
        $p = DB::selectOne("SELECT local_id FROM personas WHERE id = ?", [$persona_id]);
        $local = $p && is_numeric($p["local_id"]) ? (int)$p["local_id"] : 0;
        if ($local > 0) {
            return $local;
        }
        $e = DB::selectOne(
            "SELECT c.local_id FROM estancias e JOIN camaras c ON c.id = e.camara_id
              WHERE e.persona_id = ? ORDER BY e.id DESC LIMIT 1",
            [$persona_id]
        );
        return $e ? (int)$e["local_id"] : 0;
    } catch (Throwable $e) {
        return 0;
    }
}

/** Marca recálculo de una persona resolviendo su local. */
function rutas_marcar_recalculo_persona(int $persona_id, ?int $desde = null, string $motivo = ''): void
{
    if ($persona_id <= 0) {
        return;
    }
    $local = rutas_local_de_persona($persona_id);
    if ($local > 0) {
        rutas_marcar_recalculo($local, $persona_id, $desde, $motivo);
    }
}

/**
 * Marca recálculo tras cambiar una estancia. Marca la persona actual de la
 * estancia y, si se conocen, la anterior y la nueva (cambio de persona).
 */
function rutas_marcar_recalculo_estancia(
    int $estancia_id,
    ?int $persona_antes = null,
    ?int $persona_nueva = null,
    string $motivo = ''
): void {
    if ($estancia_id <= 0) {
        return;
    }
    try {
        $row = DB::selectOne(
            "SELECT e.persona_id, c.local_id
               FROM estancias e JOIN camaras c ON c.id = e.camara_id
              WHERE e.id = ?",
            [$estancia_id]
        );
    } catch (Throwable $e) {
        return;
    }
    if (!$row) {
        return;
    }
    $local = (int)$row["local_id"];
    $pes = array_unique(array_filter([
        $persona_antes !== null ? (int)$persona_antes : 0,
        $persona_nueva !== null ? (int)$persona_nueva : 0,
        (int)$row["persona_id"],
    ], static fn(int $v): bool => $v > 0));
    foreach ($pes as $pid) {
        rutas_marcar_recalculo($local, $pid, null, $motivo);
    }
}

/**
 * Marca recálculo tras cambiar un cruce (persona, estado o asociación). Marca
 * la persona efectiva actual y las indicadas (anterior/nueva/avistamiento
 * anterior) para cubrir tanto altas como bajas de evidencia.
 */
function rutas_marcar_recalculo_cruce(
    int $cruce_id,
    ?int $persona_antes = null,
    ?int $persona_nueva = null,
    string $motivo = '',
    ?int $avistamiento_antes = null
): void {
    if ($cruce_id <= 0) {
        return;
    }
    try {
        $row = DB::selectOne(
            "SELECT c.local_id,
                    CASE WHEN cl.asociacion_bloqueada = 1 THEN cl.persona_id
                         ELSE COALESCE(av.persona_id, cl.persona_id) END AS persona_efectiva
               FROM cruces_lineas cl
               JOIN lineas l ON l.id = cl.linea_id
               JOIN camaras c ON c.id = l.camara_id
               LEFT JOIN avistamientos av ON av.id = cl.avistamiento_id
              WHERE cl.id = ?",
            [$cruce_id]
        );
    } catch (Throwable $e) {
        return;
    }
    if (!$row) {
        return;
    }
    $local = (int)$row["local_id"];
    $pes = [
        $persona_antes !== null ? (int)$persona_antes : 0,
        $persona_nueva !== null ? (int)$persona_nueva : 0,
        (int)$row["persona_efectiva"],
    ];
    if ($avistamiento_antes !== null && $avistamiento_antes > 0) {
        try {
            $av = DB::selectOne("SELECT persona_id FROM avistamientos WHERE id = ?", [(int)$avistamiento_antes]);
            if ($av && $av["persona_id"] !== null) {
                $pes[] = (int)$av["persona_id"];
            }
        } catch (Throwable $e) {
            // sin dato del avistamiento anterior
        }
    }
    $pes = array_unique(array_filter($pes, static fn(int $v): bool => $v > 0));
    foreach ($pes as $pid) {
        rutas_marcar_recalculo($local, $pid, null, $motivo);
    }
}

/**
 * Procesa la cola de recálculo del local: reconstruye cada persona pendiente y
 * vacía su fila (solo si no la han vuelto a marcar entretanto). Devuelve el
 * número de personas procesadas correctamente.
 */
function rutas_procesar_pendientes(int $local_id, ?int $limite = null): int
{
    if ($local_id <= 0) {
        return 0;
    }
    $sql = "SELECT persona_id, solicitado_en
              FROM rutas_recalculo_pendiente
             WHERE local_id = ?
             ORDER BY solicitado_en ASC, persona_id ASC";
    if ($limite !== null && $limite > 0) {
        $sql .= " LIMIT " . (int)$limite;
    }
    $rows = DB::select($sql, [$local_id]);
    $n = 0;
    foreach ($rows as $r) {
        $pid = (int)$r["persona_id"];
        try {
            rutas_reconstruir_persona($local_id, $pid, ["origen" => "pendiente"]);
            DB::execute(
                "DELETE FROM rutas_recalculo_pendiente
                  WHERE local_id = ? AND persona_id = ? AND solicitado_en = ?",
                [$local_id, $pid, (string)$r["solicitado_en"]]
            );
            $n++;
        } catch (Throwable $e) {
            error_log("[rutas_sesiones] procesar pendiente local $local_id persona $pid: " . $e->getMessage());
        }
    }
    return $n;
}

/* ------------------------------------------------------------------------- */
/* Fotos de evidencias (estancias y cruces)                                  */
/* ------------------------------------------------------------------------- */

/**
 * URL relativa a `admin/` del JPG de un cruce en
 * `motor/fotos_lineas/<linea_id>/<identificador>.jpg`, o "" si no existe.
 */
function rutas_foto_linea_url(int $linea_id, string $identificador): string
{
    $uid = preg_replace('/[^A-Za-z0-9._-]/', '', $identificador);
    if ($linea_id <= 0 || $uid === null || $uid === '' || $uid === '.' || $uid === '..') {
        return '';
    }
    $raiz = defined('RUTA_PROYECTO') ? (string)RUTA_PROYECTO : dirname(__DIR__);
    $path = rtrim($raiz, '/') . '/motor/fotos_lineas/' . $linea_id . '/' . $uid . '.jpg';
    if (!is_file($path)) {
        return '';
    }
    return '../motor/fotos_lineas/' . $linea_id . '/' . $uid . '.jpg';
}

/**
 * Fotos disponibles (fichero existente en disco) de una lista de estancias y
 * cruces del local, con su instante real de captura.
 *
 * Devuelve un mapa `'estancia:<id>'` / `'cruce:<id>'` => lista de fotos:
 *   ['id'=>?int, 'captured_at'=>string, 'url'=>string, 'original_url'=>string,
 *    'tipo'=>'estancia'|'cruce', 'estancia_id'=>?int, 'cruce_id'=>?int,
 *    'instante'=>'Y-m-d H:i:s', 'camara_id'=>int, 'camara_nombre'=>string]
 *
 * - Estancia: filas de `fotos` (estancia_id) por id; instante real =
 *   COALESCE(captured_at, estancia.fecha_ini).
 * - Cruce: foto del avistamiento del cruce (`fotos.avistamiento_id`, portada
 *   primero) y, si no hay, `motor/fotos_lineas/<linea_id>/<identificador>.jpg`.
 *   Instante real = COALESCE(foto.captured_at, COALESCE(cruce.capture_ts, cruce.fecha)).
 */
function rutas_fotos_de_evidencias(int $local_id, array $estancia_ids, array $cruce_ids): array
{
    $estIds = [];
    foreach ($estancia_ids as $id) {
        $id = (int)$id;
        if ($id > 0) {
            $estIds[$id] = true;
        }
    }
    $cruIds = [];
    foreach ($cruce_ids as $id) {
        $id = (int)$id;
        if ($id > 0) {
            $cruIds[$id] = true;
        }
    }
    $estIds = array_keys($estIds);
    $cruIds = array_keys($cruIds);
    $out = [];

    $camLabel = static function (string $desc, int $camId): string
    {
        return function_exists('camara_label') ? camara_label($desc, $camId) : $desc;
    };
    $instanteReal = static function ($valor, string $fallback): string
    {
        $ts = rutas_sesiones_instante($valor);
        if ($ts === null) {
            $ts = rutas_sesiones_instante($fallback);
        }
        return $ts !== null ? date('Y-m-d H:i:s', $ts) : $fallback;
    };

    if ($estIds) {
        $in = implode(',', array_fill(0, count($estIds), '?'));
        $params = $estIds;
        $whereLocal = '';
        if ($local_id > 0) {
            $whereLocal = ' AND c.local_id = ?';
            $params[] = $local_id;
        }
        $rows = DB::select(
            "SELECT f.id, f.estancia_id, f.captured_at, e.fecha_ini, e.camara_id,
                    c.descripcion AS camara_descripcion
               FROM fotos f
               JOIN estancias e ON e.id = f.estancia_id
               JOIN camaras c ON c.id = e.camara_id
              WHERE f.estancia_id IN ($in)$whereLocal
              ORDER BY f.estancia_id ASC, f.id ASC",
            $params
        );
        foreach ($rows as $r) {
            $fid = (int)$r['id'];
            if (!foto_existe($fid)) {
                continue;
            }
            $camId = (int)$r['camara_id'];
            $instante = $instanteReal($r['captured_at'] ?? null, (string)($r['fecha_ini'] ?? ''));
            $out['estancia:' . (int)$r['estancia_id']][] = [
                'id' => $fid,
                'captured_at' => $instante,
                'url' => foto_url($fid),
                'original_url' => function_exists('foto_original_url') ? foto_original_url($fid) : '',
                'tipo' => 'estancia',
                'estancia_id' => (int)$r['estancia_id'],
                'cruce_id' => null,
                'instante' => $instante,
                'camara_id' => $camId,
                'camara_nombre' => $camLabel((string)($r['camara_descripcion'] ?? ''), $camId),
            ];
        }
    }

    if ($cruIds) {
        $in = implode(',', array_fill(0, count($cruIds), '?'));
        $params = $cruIds;
        $whereLocal = '';
        if ($local_id > 0) {
            $whereLocal = ' AND c.local_id = ?';
            $params[] = $local_id;
        }
        $cruces = DB::select(
            "SELECT cl.id, cl.linea_id, cl.avistamiento_id, cl.identificador,
                    COALESCE(cl.capture_ts, cl.fecha) AS instante,
                    l.camara_id, c.descripcion AS camara_descripcion
               FROM cruces_lineas cl
               JOIN lineas l ON l.id = cl.linea_id
               JOIN camaras c ON c.id = l.camara_id
              WHERE cl.id IN ($in)$whereLocal",
            $params
        );

        // Foto del avistamiento de cada cruce (portada primero, luego id ASC).
        $avIds = [];
        foreach ($cruces as $cr) {
            $aid = $cr['avistamiento_id'] !== null ? (int)$cr['avistamiento_id'] : 0;
            if ($aid > 0) {
                $avIds[$aid] = true;
            }
        }
        $fotoAv = [];
        if ($avIds) {
            $avList = array_keys($avIds);
            $inAv = implode(',', array_fill(0, count($avList), '?'));
            $rows = DB::select(
                "SELECT id, avistamiento_id, captured_at
                   FROM fotos
                  WHERE avistamiento_id IN ($inAv)
                  ORDER BY es_portada DESC, id ASC",
                $avList
            );
            foreach ($rows as $f) {
                $aid = (int)$f['avistamiento_id'];
                if (isset($fotoAv[$aid])) {
                    continue;
                }
                $fid = (int)$f['id'];
                if (!foto_existe($fid)) {
                    continue;
                }
                $fotoAv[$aid] = $f;
            }
        }

        foreach ($cruces as $cr) {
            $cid = (int)$cr['id'];
            $instCruce = (string)($cr['instante'] ?? '');
            $camId = (int)$cr['camara_id'];
            $camDesc = (string)($cr['camara_descripcion'] ?? '');
            $aid = $cr['avistamiento_id'] !== null ? (int)$cr['avistamiento_id'] : 0;
            if ($aid > 0 && isset($fotoAv[$aid])) {
                $f = $fotoAv[$aid];
                $fid = (int)$f['id'];
                $instante = $instanteReal($f['captured_at'] ?? null, $instCruce);
                $out['cruce:' . $cid][] = [
                    'id' => $fid,
                    'captured_at' => $instante,
                    'url' => foto_url($fid),
                    'original_url' => function_exists('foto_original_url') ? foto_original_url($fid) : '',
                    'tipo' => 'cruce',
                    'estancia_id' => null,
                    'cruce_id' => $cid,
                    'instante' => $instante,
                    'camara_id' => $camId,
                    'camara_nombre' => $camLabel($camDesc, $camId),
                ];
                continue;
            }
            $urlLinea = rutas_foto_linea_url((int)$cr['linea_id'], (string)($cr['identificador'] ?? ''));
            if ($urlLinea !== '') {
                $instante = $instanteReal($instCruce, $instCruce);
                $out['cruce:' . $cid][] = [
                    'id' => null,
                    'captured_at' => $instante,
                    'url' => $urlLinea,
                    'original_url' => '',
                    'tipo' => 'cruce',
                    'estancia_id' => null,
                    'cruce_id' => $cid,
                    'instante' => $instante,
                    'camara_id' => $camId,
                    'camara_nombre' => $camLabel($camDesc, $camId),
                ];
            }
        }
    }

    return $out;
}

/**
 * Primera y última foto de cada ruta (de todas sus evidencias: estancias y
 * cruces, incluidos los anidados). Si un extremo temporal no tiene foto, se
 * devuelve la foto más cercana en el tiempo que sí exista. Lote por página
 * (evita N+1).
 *
 * @param int[] $ruta_ids
 * @return array<int,array{primera:?array,ultima:?array}>
 */
function rutas_fotos_extremos(int $local_id, array $ruta_ids): array
{
    $ids = [];
    foreach ($ruta_ids as $id) {
        $id = (int)$id;
        if ($id > 0) {
            $ids[$id] = true;
        }
    }
    $ids = array_keys($ids);
    $out = [];
    foreach ($ids as $id) {
        $out[$id] = ['primera' => null, 'ultima' => null];
    }
    if (!$ids) {
        return $out;
    }

    $in = implode(',', array_fill(0, count($ids), '?'));
    $rows = DB::select(
        "SELECT ruta_id, tipo, estancia_id, cruce_id
           FROM rutas_eventos
          WHERE ruta_id IN ($in)",
        $ids
    );
    $estDeRuta = [];
    $cruDeRuta = [];
    $todasEst = [];
    $todasCru = [];
    foreach ($rows as $r) {
        $rid = (int)$r['ruta_id'];
        if ((string)$r['tipo'] === 'estancia' && $r['estancia_id'] !== null) {
            $eid = (int)$r['estancia_id'];
            $estDeRuta[$rid][] = $eid;
            $todasEst[$eid] = true;
        } elseif ((string)$r['tipo'] === 'cruce' && $r['cruce_id'] !== null) {
            $cid = (int)$r['cruce_id'];
            $cruDeRuta[$rid][] = $cid;
            $todasCru[$cid] = true;
        }
    }

    $mapa = rutas_fotos_de_evidencias($local_id, array_keys($todasEst), array_keys($todasCru));
    $proyectar = static function (array $f): array
    {
        return [
            'id' => $f['id'],
            'url' => $f['url'],
            'captured_at' => $f['captured_at'],
            'instante' => $f['instante'],
            'camara_id' => $f['camara_id'],
            'camara_nombre' => $f['camara_nombre'],
            'tipo' => $f['tipo'],
        ];
    };

    foreach ($ids as $rid) {
        $candidatas = [];
        foreach (($estDeRuta[$rid] ?? []) as $eid) {
            foreach (($mapa['estancia:' . $eid] ?? []) as $foto) {
                $candidatas[] = $foto;
            }
        }
        foreach (($cruDeRuta[$rid] ?? []) as $cid) {
            foreach (($mapa['cruce:' . $cid] ?? []) as $foto) {
                $candidatas[] = $foto;
            }
        }
        if (!$candidatas) {
            continue;
        }
        usort($candidatas, static function (array $a, array $b): int
        {
            $ta = rutas_sesiones_instante($a['instante'] ?? null) ?? 0;
            $tb = rutas_sesiones_instante($b['instante'] ?? null) ?? 0;
            return [
                $ta,
                (int)($a['id'] ?? 0),
                (string)($a['url'] ?? ''),
            ] <=> [
                $tb,
                (int)($b['id'] ?? 0),
                (string)($b['url'] ?? ''),
            ];
        });
        $out[$rid] = [
            'primera' => $proyectar($candidatas[0]),
            'ultima' => $proyectar($candidatas[count($candidatas) - 1]),
        ];
    }
    return $out;
}

/* ------------------------------------------------------------------------- */
/* Lectura: detalle de una ruta (con payload 3D)                             */
/* ------------------------------------------------------------------------- */

/**
 * Detalle de una ruta del local (eventos + resumen + ruta3d), o null si no
 * existe / no es del local.
 *
 * @return array{id:int,persona:array,inicio:?string,fin:?string,estado:string,duracion_s:int,resumen:array,eventos:array,ruta3d:?array}|null
 */
function rutas_detalle(int $local_id, int $ruta_id): ?array
{
    if ($local_id <= 0 || $ruta_id <= 0) {
        return null;
    }
    $fila = DB::selectOne(
        "SELECT * FROM rutas_sesiones WHERE id = ? AND local_id = ?",
        [$ruta_id, $local_id]
    );
    if (!$fila) {
        return null;
    }
    $personaId = (int)$fila["persona_id"];

    $evs = DB::select(
        "SELECT tipo, estancia_id, cruce_id FROM rutas_eventos WHERE ruta_id = ? ORDER BY orden ASC, id ASC",
        [$ruta_id]
    );
    $estIds = [];
    $cruIds = [];
    foreach ($evs as $e) {
        if ((string)$e["tipo"] === "estancia" && $e["estancia_id"] !== null) {
            $estIds[(int)$e["estancia_id"]] = true;
        } elseif ((string)$e["tipo"] === "cruce" && $e["cruce_id"] !== null) {
            $cruIds[(int)$e["cruce_id"]] = true;
        }
    }
    $estIds = array_keys($estIds);
    $cruIds = array_keys($cruIds);

    $estPorId = [];
    if ($estIds) {
        $in = implode(",", array_fill(0, count($estIds), "?"));
        $rows = DB::select(
            "SELECT e.id, e.persona_id, e.camara_id, e.fecha_ini, e.fecha_fin,
                    e.video_id, c.descripcion AS camara_descripcion
               FROM estancias e
               JOIN camaras c ON c.id = e.camara_id
              WHERE e.id IN ($in) AND c.local_id = ?",
            array_merge($estIds, [$local_id])
        );
        foreach ($rows as $e) {
            $estPorId[(int)$e["id"]] = $e;
        }
    }
    $cruPorId = [];
    if ($cruIds) {
        $in = implode(",", array_fill(0, count($cruIds), "?"));
        $rows = DB::select(
            "SELECT cl.id, cl.linea_id, cl.direccion, COALESCE(cl.capture_ts, cl.fecha) AS instante,
                    l.camara_id, l.nombre AS linea_nombre, c.descripcion AS camara_descripcion
               FROM cruces_lineas cl
               JOIN lineas l ON l.id = cl.linea_id
               JOIN camaras c ON c.id = l.camara_id
              WHERE cl.id IN ($in) AND c.local_id = ?",
            array_merge($cruIds, [$local_id])
        );
        foreach ($rows as $cr) {
            $cruPorId[(int)$cr["id"]] = $cr;
        }
    }

    // Evidencias normalizadas (con anidamiento de cruces por cámara).
    $evidencias = [];
    foreach ($estPorId as $e) {
        $evidencias[] = [
            "tipo" => "estancia",
            "id" => (int)$e["id"],
            "t_ini" => (string)$e["fecha_ini"],
            "t_fin" => (string)$e["fecha_fin"],
            "camara_id" => (int)$e["camara_id"],
            "linea_id" => null,
            "video_id" => (int)($e["video_id"] ?? 0),
        ];
    }
    foreach ($cruPorId as $cr) {
        $evidencias[] = [
            "tipo" => "cruce",
            "id" => (int)$cr["id"],
            "t_ini" => (string)$cr["instante"],
            "t_fin" => (string)$cr["instante"],
            "camara_id" => (int)$cr["camara_id"],
            "linea_id" => (int)$cr["linea_id"],
        ];
    }
    $normalizados = rutas_sesiones_normalizar_evidencias($evidencias);

    // Fotos disponibles (existentes en disco) de estancias y cruces.
    $fotosMapa = rutas_fotos_de_evidencias($local_id, $estIds, $cruIds);
    $fotoDetalle = static function (array $f): array
    {
        return [
            "id" => $f["id"],
            "captured_at" => $f["captured_at"],
            "url" => $f["url"],
            "original_url" => $f["original_url"],
        ];
    };
    $fotosPorEst = [];
    foreach ($estIds as $eid) {
        foreach (($fotosMapa["estancia:" . $eid] ?? []) as $f) {
            $fotosPorEst[(int)$eid][] = $fotoDetalle($f);
        }
    }
    $fotosPorCruce = [];
    foreach ($cruIds as $cid) {
        foreach (($fotosMapa["cruce:" . $cid] ?? []) as $f) {
            $fotosPorCruce[(int)$cid][] = $fotoDetalle($f);
        }
    }

    $camaraNombre = static function (string $desc, int $camId): string
    {
        return function_exists("camara_label") ? camara_label($desc, $camId) : $desc;
    };
    $eventoCruce = static function (array $cr) use ($camaraNombre, $fotosPorCruce): array
    {
        $camId = (int)$cr["camara_id"];
        return [
            "tipo" => "cruce",
            "id" => (int)$cr["id"],
            "instante" => (string)$cr["instante"],
            "linea" => ["id" => (int)$cr["linea_id"], "nombre" => (string)($cr["linea_nombre"] ?? "")],
            "camara" => ["id" => $camId, "nombre" => $camaraNombre((string)($cr["camara_descripcion"] ?? ""), $camId)],
            "direccion" => (int)($cr["direccion"] ?? 0),
            "fotos" => $fotosPorCruce[(int)$cr["id"]] ?? [],
        ];
    };

    $eventosOut = [];
    foreach ($normalizados as $ev) {
        if ($ev["tipo"] === "estancia") {
            $e = $estPorId[(int)$ev["id"]] ?? null;
            if (!$e) {
                continue;
            }
            $camId = (int)$e["camara_id"];
            $anidados = [];
            foreach (($ev["anidados"] ?? []) as $a) {
                $cr = $cruPorId[(int)$a["id"]] ?? null;
                if ($cr) {
                    $anidados[] = $eventoCruce($cr);
                }
            }
            $eventosOut[] = [
                "tipo" => "estancia",
                "id" => (int)$e["id"],
                "inicio" => (string)$e["fecha_ini"],
                "fin" => (string)$e["fecha_fin"],
                "duracion_s" => max(0, (int)$ev["t_fin"] - (int)$ev["t_ini"]),
                "camara" => [
                    "id" => $camId,
                    "nombre" => $camaraNombre((string)($e["camara_descripcion"] ?? ""), $camId),
                ],
                "fotos" => $fotosPorEst[(int)$e["id"]] ?? [],
                "cruces_anidados" => $anidados,
            ];
        } else {
            $cr = $cruPorId[(int)$ev["id"]] ?? null;
            if ($cr) {
                $eventosOut[] = $eventoCruce($cr);
            }
        }
    }

    $resumen = rutas_sesiones_resumen($normalizados);
    $umbral = rutas_config_inactividad_minutos($local_id);

    $pers = DB::selectOne("SELECT id, nombre, cod_interno FROM personas WHERE id = ?", [$personaId]);
    $etiqueta = $pers
        ? persona_label((string)($pers["nombre"] ?? ""), (string)($pers["cod_interno"] ?? ""), (string)$personaId)
        : (string)$personaId;

    return [
        "id" => $ruta_id,
        "local_id" => $local_id,
        "persona" => [
            "id" => $personaId,
            "nombre" => $etiqueta,
            "cod_interno" => (string)($pers["cod_interno"] ?? ""),
        ],
        "inicio" => $resumen["fecha_ini"],
        "fin" => $resumen["fecha_fin_evidencia"],
        "estado" => rutas_sesiones_estado($resumen, $umbral),
        "duracion_s" => (int)$resumen["duracion_s"],
        "resumen" => $resumen,
        "eventos" => $eventosOut,
        "ruta3d" => rutas3d_desde_eventos($local_id, $normalizados),
    ];
}

/**
 * Ruta (detalle completo) a la que pertenece una evidencia del local, o null.
 * El tipo es 'estancia' | 'cruce'.
 */
function rutas_sesion_de_evidencia(int $local_id, string $tipo, int $evidencia_id): ?array
{
    if ($local_id <= 0 || $evidencia_id <= 0 || !in_array($tipo, ["estancia", "cruce"], true)) {
        return null;
    }
    $col = $tipo === "estancia" ? "re.estancia_id" : "re.cruce_id";
    $r = DB::selectOne(
        "SELECT rs.id
           FROM rutas_eventos re
           JOIN rutas_sesiones rs ON rs.id = re.ruta_id
          WHERE rs.local_id = ? AND re.tipo = ? AND $col = ?
          ORDER BY rs.id ASC LIMIT 1",
        [$local_id, $tipo, $evidencia_id]
    );
    return $r ? rutas_detalle($local_id, (int)$r["id"]) : null;
}

/* ------------------------------------------------------------------------- */
/* Listado y conteo (filtros server-side)                                    */
/* ------------------------------------------------------------------------- */

/** Normaliza un filtro de fecha (epoch o datetime) a 'Y-m-d H:i:s'; null si vacío. */
function rutas_filtro_fecha($valor): ?string
{
    if ($valor === null || $valor === "") {
        return null;
    }
    if (is_int($valor) || is_float($valor)) {
        return (int)$valor > 0 ? date("Y-m-d H:i:s", (int)$valor) : null;
    }
    $v = trim((string)$valor);
    if ($v === "") {
        return null;
    }
    if (is_numeric($v)) {
        return (int)$v > 0 ? date("Y-m-d H:i:s", (int)$v) : null;
    }
    return str_starts_with($v, "0000-00-00") ? null : $v;
}

/**
 * Construye WHERE y parámetros comunes de listar/contar.
 *
 * @return array{where:string[],params:array,umbral:int,ahora:int}
 */
function rutas_filtro_sql(int $local_id, array $filtros): array
{
    $where = ["rs.local_id = ?"];
    $params = [$local_id];
    $umbral = rutas_config_inactividad_minutos($local_id);
    $ahora = isset($filtros["ahora"]) && (int)$filtros["ahora"] > 0
        ? (int)$filtros["ahora"]
        : time();

    if (!empty($filtros["persona_id"])) {
        $where[] = "rs.persona_id = ?";
        $params[] = (int)$filtros["persona_id"];
    }
    // Solape con el rango [desde, hasta]: fecha_ini <= hasta AND fin >= desde.
    $desde = rutas_filtro_fecha($filtros["desde"] ?? null);
    if ($desde !== null) {
        $where[] = "rs.fecha_fin_evidencia >= ?";
        $params[] = $desde;
    }
    $hasta = rutas_filtro_fecha($filtros["hasta"] ?? null);
    if ($hasta !== null) {
        $where[] = "rs.fecha_ini <= ?";
        $params[] = $hasta;
    }
    if (!empty($filtros["camara_id"])) {
        $where[] = "EXISTS (SELECT 1 FROM rutas_eventos re
                             JOIN estancias e ON e.id = re.estancia_id
                            WHERE re.ruta_id = rs.id AND re.tipo = 'estancia' AND e.camara_id = ?)";
        $params[] = (int)$filtros["camara_id"];
    }
    $estado = trim((string)($filtros["estado"] ?? ""));
    if ($estado === "en_curso" || $estado === "cerrada") {
        $limite = date("Y-m-d H:i:s", $ahora - $umbral * 60);
        $where[] = $estado === "en_curso"
            ? "rs.fecha_fin_evidencia >= ?"
            : "rs.fecha_fin_evidencia < ?";
        $params[] = $limite;
    }
    if (isset($filtros["duracion_min"]) && is_numeric($filtros["duracion_min"])
        && (int)$filtros["duracion_min"] > 0) {
        $where[] = "TIMESTAMPDIFF(SECOND, rs.fecha_ini, rs.fecha_fin_evidencia) >= ?";
        $params[] = (int)$filtros["duracion_min"];
    }
    if (array_key_exists("con_cruces", $filtros) && $filtros["con_cruces"] !== null
        && $filtros["con_cruces"] !== "") {
        $con = filter_var($filtros["con_cruces"], FILTER_VALIDATE_BOOLEAN, FILTER_NULL_ON_FAILURE);
        if ($con !== null) {
            $where[] = $con ? "rs.num_cruces > 0" : "rs.num_cruces = 0";
        }
    }
    $texto = trim((string)($filtros["texto"] ?? ""));
    if ($texto !== "") {
        $where[] = "EXISTS (SELECT 1 FROM personas p2
                            WHERE p2.id = rs.persona_id
                              AND (p2.nombre LIKE ? OR p2.cod_interno LIKE ?))";
        $like = "%" . $texto . "%";
        $params[] = $like;
        $params[] = $like;
    }
    return ["where" => $where, "params" => $params, "umbral" => $umbral, "ahora" => $ahora];
}

/**
 * Lista paginada de rutas del local (orden: fecha_ini DESC, id DESC).
 * Cada fila incluye el estado derivado y la etiqueta de la persona.
 */
function rutas_listar(int $local_id, array $filtros, int $limit, int $offset): array
{
    if ($local_id <= 0) {
        return [];
    }
    $f = rutas_filtro_sql($local_id, $filtros);
    $lim = max(1, min(1000, $limit > 0 ? $limit : 50));
    $off = max(0, $offset);
    $sql = "SELECT rs.*, p.nombre AS persona_nombre, p.cod_interno AS persona_cod
              FROM rutas_sesiones rs
              LEFT JOIN personas p ON p.id = rs.persona_id
             WHERE " . implode(" AND ", $f["where"]) . "
             ORDER BY rs.fecha_ini DESC, rs.id DESC
             LIMIT $lim OFFSET $off";
    $rows = DB::select($sql, $f["params"]);
    $out = [];
    foreach ($rows as $r) {
        $tIni = strtotime((string)$r["fecha_ini"]);
        $tFin = strtotime((string)$r["fecha_fin_evidencia"]);
        $estado = rutas_sesiones_estado(
            ["t_fin" => $tFin !== false ? $tFin : null],
            $f["umbral"],
            $f["ahora"]
        );
        $out[] = [
            "id" => (int)$r["id"],
            "local_id" => (int)$r["local_id"],
            "persona_id" => (int)$r["persona_id"],
            "persona" => [
                "id" => (int)$r["persona_id"],
                "nombre" => persona_label(
                    (string)($r["persona_nombre"] ?? ""),
                    (string)($r["persona_cod"] ?? ""),
                    (string)$r["persona_id"]
                ),
                "cod_interno" => (string)($r["persona_cod"] ?? ""),
            ],
            "fecha_ini" => (string)$r["fecha_ini"],
            "fecha_fin_evidencia" => (string)$r["fecha_fin_evidencia"],
            "num_estancias" => (int)$r["num_estancias"],
            "num_cruces" => (int)$r["num_cruces"],
            "num_camaras" => (int)$r["num_camaras"],
            "primer_tipo" => (string)$r["primer_tipo"],
            "primer_evidencia_id" => (int)$r["primer_evidencia_id"],
            "ultimo_tipo" => (string)$r["ultimo_tipo"],
            "ultimo_evidencia_id" => (int)$r["ultimo_evidencia_id"],
            "estado" => $estado,
            "duracion_s" => ($tIni !== false && $tFin !== false) ? max(0, $tFin - $tIni) : 0,
        ];
    }
    if ($out) {
        $ids = array_map(static fn(array $fila): int => (int)$fila["id"], $out);
        $extremos = rutas_fotos_extremos($local_id, $ids);
        foreach ($out as &$fila) {
            $ex = $extremos[(int)$fila["id"]] ?? ["primera" => null, "ultima" => null];
            $fila["foto_primera"] = $ex["primera"];
            $fila["foto_ultima"] = $ex["ultima"];
        }
        unset($fila);
    }
    return $out;
}

/** Nº total de rutas del local que cumplen los filtros (para paginación). */
function rutas_contar(int $local_id, array $filtros): int
{
    if ($local_id <= 0) {
        return 0;
    }
    $f = rutas_filtro_sql($local_id, $filtros);
    $r = DB::selectOne(
        "SELECT COUNT(*) AS n FROM rutas_sesiones rs WHERE " . implode(" AND ", $f["where"]),
        $f["params"]
    );
    return $r ? (int)$r["n"] : 0;
}
