<?php

/*
 * conciliador.php — daemon (p6) de conciliación de fichajes con horario.
 * Consume libs/conciliador.php y escribe en la tabla `fichajes`.
 *
 * Ciclo (cada CONFIG_CONCILIADOR_LOOP segundos, def. 60):
 *   - Hoy            => fichajes provisionales (la salida se actualiza en vivo).
 *   - Ayer (+días abiertos anteriores) => conciliados (salida definitiva).
 *   - 1ª vez por local => backfill de CONFIG_CONCILIADOR_BACKFILL_DIAS días.
 *
 * Despliegue: systemd rf-conciliador (deploy/systemd/rf-conciliador.service).
 * Logs: stdout -> journalctl -u rf-conciliador -f.
 */

require_once("config/rutas.php");
require_once("libs/db.php");
require_once("libs/conciliador.php");

$loop = max(1, (int)CONFIG_CONCILIADOR_LOOP);
$backfill_dias = (int)CONFIG_CONCILIADOR_BACKFILL_DIAS;

while (true) {
    $locales = DB::select("SELECT id FROM locales ORDER BY id ASC");
    foreach ($locales as $l) {
        $local_id = (int)$l["id"];

        // Cambio de configuración de acceso (o de persona de un cruce):
        // regenerar los fichajes del rango con la configuración vigente.
        recalcular_local_si_pendiente($local_id, $backfill_dias);

        // Backfill histórico solo si el local aún no tiene ningún fichaje.
        $n = DB::selectOne("SELECT COUNT(*) AS n FROM fichajes WHERE local_id = ?", [$local_id]);
        if ($n && (int)$n["n"] === 0) {
            for ($i = $backfill_dias; $i >= 1; $i--) {
                conciliar_local_dia($local_id, date("Y-m-d", strtotime("-" . $i . " day")), true);
            }
        }

        // Días abiertos anteriores (p. ej. tras un corte del servicio) => cerrar.
        $abiertos = DB::select(
            "SELECT DISTINCT fecha FROM fichajes
             WHERE local_id = ? AND estado = 'provisional' AND fecha < ?",
            [$local_id, date("Y-m-d")]
        );
        foreach ($abiertos as $a) {
            conciliar_local_dia($local_id, $a["fecha"], true);
        }

        // Ayer cerrado + hoy provisional.
        conciliar_local_dia($local_id, date("Y-m-d", strtotime("-1 day")), true);
        conciliar_local_dia($local_id, date("Y-m-d"), false);
    }
    sleep($loop);
}

/**
 * Concilia todos los trabajadores del local con actividad de puerta en $fecha.
 */
function conciliar_local_dia(int $local_id, string $fecha, bool $finalizado): void {
    $fin = date("Y-m-d H:i:s", strtotime($fecha . " +1 day"));
    $personas = DB::select(
        "SELECT DISTINCT v.persona_id
         FROM v_acceso_eventos v
         JOIN personas p ON p.id = v.persona_id
         WHERE v.local_id = ? AND p.trabajador = 1
           AND v.instante >= ? AND v.instante < ?",
        [$local_id, $fecha . " 00:00:00", $fin]
    );
    foreach ($personas as $p) {
        conciliar_dia($local_id, (int)$p["persona_id"], $fecha, $finalizado);
    }
}

/**
 * Si el local tiene `acceso_recalc_pendiente`, borra y regenera sus fichajes
 * de los últimos $dias días con la configuración de acceso vigente.
 * El flag se limpia ANTES de empezar: una marca nueva durante el recálculo
 * provoca otra pasada.
 */
function recalcular_local_si_pendiente(int $local_id, int $dias): void {
    $r = DB::selectOne("SELECT acceso_recalc_pendiente AS p FROM locales WHERE id = ?", [$local_id]);
    if (!$r || (int)$r["p"] !== 1) {
        return;
    }
    DB::execute("UPDATE locales SET acceso_recalc_pendiente = 0 WHERE id = ?", [$local_id]);
    $dias = max(1, $dias);
    DB::execute(
        "DELETE FROM fichajes WHERE local_id = ? AND fecha >= ?",
        [$local_id, date("Y-m-d", strtotime("-" . $dias . " day"))]
    );
    for ($i = $dias; $i >= 1; $i--) {
        conciliar_local_dia($local_id, date("Y-m-d", strtotime("-" . $i . " day")), true);
    }
    conciliar_local_dia($local_id, date("Y-m-d"), false);
    echo "[conciliador] local $local_id: fichajes regenerados tras cambio de acceso\n";
}
