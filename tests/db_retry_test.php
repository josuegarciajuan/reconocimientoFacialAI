<?php
declare(strict_types=1);

/*
 * Contrato del reintento de libs/db.php:
 *  - deadlock de InnoDB (40001 / 1213) -> reintento con backoff;
 *  - conexión perdida (2006 / 2013)    -> reset() + reconexión + reintento.
 *
 * Importante: NO se conecta a la BD. `esReintentable()`, `esReconexionable()` y
 * `conReintento()` con $pdo sin inicializar son puros, así que el test corre
 * sin MySQL.
 *
 * Caso NO cubierto aquí (por imposibilidad sin BD): "reconexión DENTRO de una
 * transacción activa" (código 2006 con `inTransaction()`=true). Requiere un PDO
 * real; crear un mock de PDO con inTransaction()=true sería frágil. Lo que sí se
 * prueba es el contrato sin conexión: `inTransaction()` es puro y
 * `commit()`/`rollBack()`/`abortarConexion()` no abren conexión ni lanzan.
 */
require_once __DIR__ . '/../libs/db.php';

// --- esReintentable ---
$casos = [
    [['40001', 1213, 'Deadlock found when trying to get lock'], true],
    [['HY000', 1213, 'Deadlock'], true],
    [['23000', 1062, 'Duplicate entry'], false],
    [['40001', 0, 'Serialization failure'], true],
    [null, false],
];
foreach ($casos as $i => [$info, $esperado]) {
    if (DB::esReintentable($info) !== $esperado) {
        throw new RuntimeException("esReintentable incorrecto en caso {$i}: " . json_encode($info));
    }
}

// --- esReconexionable (2006 gone away / 2013 lost connection) ---
$casosRecon = [
    [['HY000', 2006, 'MySQL server has gone away'], true],
    [['HY000', 2013, 'Lost connection to MySQL server during query'], true],
    [['40001', 1213, 'Deadlock'], false],
    [['23000', 1062, 'Duplicate entry'], false],
    [null, false],
];
foreach ($casosRecon as $i => [$info, $esperado]) {
    if (DB::esReconexionable($info) !== $esperado) {
        throw new RuntimeException("esReconexionable incorrecto en caso {$i}: " . json_encode($info));
    }
}

// --- conReintento: ante 2006 reconecta (reset) y reintenta, devolviendo el valor ---
$llamadasRecon = 0;
$outRecon = DB::conReintento(function () use (&$llamadasRecon) {
    $llamadasRecon++;
    if ($llamadasRecon < 2) {
        $e = new PDOException('SQLSTATE[HY000]: General error: 2006 MySQL server has gone away');
        $e->errorInfo = ['HY000', 2006, 'MySQL server has gone away'];
        throw $e;
    }
    return 'reconectado';
});
if ($outRecon !== 'reconectado' || $llamadasRecon !== 2) {
    throw new RuntimeException("conReintento no reconectó bien (out={$outRecon}, llamadas={$llamadasRecon})");
}

// --- conReintento: agotar las reconexiones (2006 persistente) propaga el error ---
$llamadasRecon2 = 0;
try {
    DB::conReintento(function () use (&$llamadasRecon2) {
        $llamadasRecon2++;
        $e = new PDOException('MySQL server has gone away');
        $e->errorInfo = ['HY000', 2006, 'MySQL server has gone away'];
        throw $e;
    });
    throw new RuntimeException('debería haber propagado tras agotar reconexiones');
} catch (PDOException $e) {
    if ($llamadasRecon2 !== DB::RECONNECT_RETRIES + 1) {
        throw new RuntimeException(
            "reconexiones inesperadas: {$llamadasRecon2} (esperado " . (DB::RECONNECT_RETRIES + 1) . ")"
        );
    }
}

// --- conReintento: dos deadlocks y luego exito ---
$llamadas = 0;
$out = DB::conReintento(function () use (&$llamadas) {
    $llamadas++;
    if ($llamadas < 3) {
        $e = new PDOException('Deadlock found when trying to get lock');
        $e->errorInfo = ['40001', 1213, 'Deadlock found when trying to get lock'];
        throw $e;
    }
    return 'ok';
});
if ($out !== 'ok' || $llamadas !== 3) {
    throw new RuntimeException("conReintento no reintentó bien (out={$out}, llamadas={$llamadas})");
}

// --- conReintento: un error NO reintentable se propaga a la primera ---
$llamadas2 = 0;
try {
    DB::conReintento(function () use (&$llamadas2) {
        $llamadas2++;
        $e = new PDOException('Duplicate entry');
        $e->errorInfo = ['23000', 1062, 'Duplicate entry'];
        throw $e;
    });
    throw new RuntimeException('debería haber propagado el error no reintentable');
} catch (PDOException $e) {
    if ($llamadas2 !== 1) {
        throw new RuntimeException("no debía reintentar un error no reintentable (llamadas={$llamadas2})");
    }
}

// --- conReintento: agotar reintentos propaga el deadlock ---
$llamadas3 = 0;
try {
    DB::conReintento(function () use (&$llamadas3) {
        $llamadas3++;
        $e = new PDOException('Deadlock');
        $e->errorInfo = ['40001', 1213, 'Deadlock'];
        throw $e;
    });
    throw new RuntimeException('debería haber propagado tras agotar reintentos');
} catch (PDOException $e) {
    if ($llamadas3 !== DB::DEADLOCK_RETRIES) {
        throw new RuntimeException("reintentos inesperados: {$llamadas3} (esperado " . DB::DEADLOCK_RETRIES . ")");
    }
}

// --- Transacciones sin conexión: no deben intentar conectar ni lanzar ---
// inTransaction() con el PDO sin inicializar es puro (no abre conexión), y
// commit()/rollBack() son no-op, así que no hay que tocar MySQL para probarlo.
if (DB::inTransaction() !== false) {
    throw new RuntimeException('inTransaction() sin conexión debe ser false');
}
DB::commit();
DB::rollBack();
DB::abortarConexion(); // idempotente con el PDO ya nulo
if (DB::inTransaction() !== false) {
    throw new RuntimeException('inTransaction() debe seguir false tras abortarConexion()');
}
foreach (['beginTransaction', 'commit', 'rollBack', 'abortarConexion', 'reset', 'esReconexionable'] as $metodo) {
    if (!method_exists(DB::class, $metodo)) {
        throw new RuntimeException("falta el método DB::{$metodo}()");
    }
}

echo "db_retry_test.php: OK\n";
