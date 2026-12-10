<?php

/* 
 * Capa de acceso a datos PDO — libs/db.php (Fase 4).
 * Sustituye a `mysql.class.php` (concatenación de strings → SQL injection, B9).
 * API: prepared statements con placeholders `?`.
 */

require_once __DIR__ . "/../config/rutas.php";

final class DB
{
    private static ?PDO $pdo = null;

    /** Reintentos ante deadlock de InnoDB (SQLSTATE 40001 / error 1213). */
    public const DEADLOCK_RETRIES = 4;

    /**
     * Errores que indican que la conexión TCP se perdió y hay que reconectar
     * (el PDO cacheado queda inservible hasta crear uno nuevo):
     *  - 2006 MySQL server has gone away (p. ej. tras `wait_timeout`)
     *  - 2013 Lost connection to MySQL server during query
     */
    public const RECONNECT_ERRORS = [2006, 2013];

    /** Nº máximo de reconexiones por operación (no consumen DEADLOCK_RETRIES). */
    public const RECONNECT_RETRIES = 2;

    private static function conn(): PDO
    {
        if (self::$pdo === null) {
            $dsn = "mysql:host=" . BD_HOST . ";dbname=" . BD_BBDD . ";charset=latin1";
            self::$pdo = new PDO($dsn, BD_USUARIO, BD_PASS, [
                PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
                PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
                PDO::ATTR_EMULATE_PREPARES => false,
            ]);
        }
        return self::$pdo;
    }

    /** SELECT → array de filas asociativas. */
    public static function select(string $sql, array $params = []): array
    {
        return self::conReintento(static function () use ($sql, $params): array {
            $st = self::conn()->prepare($sql);
            $st->execute($params);
            return $st->fetchAll();
        });
    }

    /** SELECT → primera fila o null. (Hereda el reintento/reconexión de select().) */
    public static function selectOne(string $sql, array $params = []): ?array
    {
        $rows = self::select($sql, $params);
        return $rows ? $rows[0] : null;
    }

    /**
     * ¿Es un deadlock transitorio de InnoDB (recuperable con un reintento)?
     * MySQL devuelve SQLSTATE 40001 ("Serialization failure") y error 1213.
     */
    public static function esReintentable(?array $errorInfo): bool
    {
        if (!$errorInfo) {
            return false;
        }
        $sqlstate = (string) ($errorInfo[0] ?? "");
        $code = (int) ($errorInfo[1] ?? 0);
        return $sqlstate === "40001" || $code === 1213;
    }

    /**
     * ¿El error indica que la conexión se perdió y hace falta reconectar?
     * Revisa el código de error de MySQL (errorInfo[1]): 2006 / 2013.
     */
    public static function esReconexionable(?array $errorInfo): bool
    {
        if (!$errorInfo) {
            return false;
        }
        $code = (int) ($errorInfo[1] ?? 0);
        return in_array($code, self::RECONNECT_ERRORS, true);
    }

    /**
     * Descarta el PDO cacheado para forzar una conexión nueva en el próximo
     * `conn()`. NO se descarta si hay una transacción abierta: se perdería el
     * estado y el llamador no podría hacer rollback (misma cautela que en
     * `conReintento` con los deadlocks).
     */
    public static function reset(): void
    {
        if (self::enTransaccion()) {
            return;
        }
        self::$pdo = null;
    }

    /**
     * Ejecuta `$fn` reintentando ante:
     *  - deadlock de InnoDB (40001 / 1213): backoff aleatorio;
     *  - conexión perdida (2006 / 2013): descarta el PDO y reintenta.
     *
     * No reintenta dentro de una transacción explícita: el deadlock deja la
     * transacción abortada y una reconexión perdería el contexto de la
     * transacción, así que el llamador debe capturar y decidir. Fuera de
     * transacción (autocommit, como escriben los daemons) es seguro.
     */
    public static function conReintento(callable $fn)
    {
        $intento = 0;
        $reconexiones = 0;
        while (true) {
            try {
                return $fn();
            } catch (PDOException $e) {
                if (self::enTransaccion()) {
                    throw $e;
                }
                // Conexión perdida: reconectar y reintentar sin gastar el
                // presupuesto de deadlocks (son fallos independientes).
                if (self::esReconexionable($e->errorInfo)) {
                    if ($reconexiones >= self::RECONNECT_RETRIES) {
                        throw $e;
                    }
                    $reconexiones++;
                    self::reset();
                    continue;
                }
                $intento++;
                if (!self::esReintentable($e->errorInfo) || $intento >= self::DEADLOCK_RETRIES) {
                    throw $e;
                }
                // Backoff exponencial suave con jitter (20-100 ms).
                usleep((int) (20000 * $intento) + random_int(0, 20000));
            }
        }
    }

    /** INSERT → devuelve el último id insertado. */
    public static function insert(string $sql, array $params = []): int
    {
        self::conReintento(static function () use ($sql, $params): void {
            $st = self::conn()->prepare($sql);
            $st->execute($params);
        });
        return (int) self::conn()->lastInsertId();
    }

    /** UPDATE/DELETE → número de filas afectadas. */
    public static function execute(string $sql, array $params = []): int
    {
        return (int) self::conReintento(static function () use ($sql, $params): int {
            $st = self::conn()->prepare($sql);
            $st->execute($params);
            return $st->rowCount();
        });
    }

    /**
     * Inicia una transacción (para escrituras atómicas en lote).
     *
     * Si la conexión cacheada murió (2006/2013), `beginTransaction()` falla y el
     * PDO inservible quedaría cacheado: todas las operaciones siguientes
     * fallarían igual hasta reiniciar el proceso. Como aquí todavía no hay
     * transacción abierta, descartar el PDO y reconectar es seguro, así que se
     * reintenta una vez.
     */
    public static function beginTransaction(): void
    {
        $reconexiones = 0;
        while (true) {
            try {
                self::conn()->beginTransaction();
                return;
            } catch (PDOException $e) {
                if (!self::esReconexionable($e->errorInfo) || $reconexiones >= self::RECONNECT_RETRIES) {
                    throw $e;
                }
                $reconexiones++;
                self::abortarConexion();
            }
        }
    }

    /** Confirma la transacción en curso (no-op si no hay ninguna abierta). */
    public static function commit(): void
    {
        if (!self::enTransaccion()) {
            return;
        }
        self::conn()->commit();
    }

    /**
     * Revierte la transacción en curso (no-op si no hay ninguna abierta).
     *
     * Tras una conexión perdida el PDO ya puede haberse descartado con
     * `abortarConexion()`; en ese caso no hay nada que revertir y un `rollBack`
     * sobre una conexión nueva lanzaría "There is no active transaction".
     */
    public static function rollBack(): void
    {
        if (!self::enTransaccion()) {
            return;
        }
        self::conn()->rollBack();
    }

    /**
     * Descarta el PDO cacheado aunque haya una transacción abierta.
     *
     * Solo para conexiones conocidas como muertas (2006/2013): una transacción
     * sobre una conexión perdida ya no puede commitearse, así que conservar el
     * PDO no preserva nada y sí bloquea la recuperación (`reset()` se niega a
     * descartar mientras `inTransaction()` siga devolviendo true).
     */
    public static function abortarConexion(): void
    {
        self::$pdo = null;
    }

    /** ¿Hay conexión abierta con transacción explícita en curso? (no conecta) */
    private static function enTransaccion(): bool
    {
        return self::$pdo !== null && self::$pdo->inTransaction();
    }

    /** ¿Hay una transacción explícita en curso? (no abre conexión nueva) */
    public static function inTransaction(): bool { return self::enTransaccion(); }
}
