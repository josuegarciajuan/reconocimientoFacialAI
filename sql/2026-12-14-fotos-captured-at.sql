-- Migración 2026-12-14: instante real de captura por foto (`fotos.captured_at`).
--
-- Contexto: la ficha del visitante ordenaba las caras por `estancias.id` /
-- `fotos.id` (antiguas -> nuevas). Para mostrarlas de más reciente a más
-- antigua hace falta el instante REAL de detección, distinto de `fotos.created`
-- (momento de procesado/ingesta).
--
-- IDEMPOTENTE (deploy_prod.sh / deploy_ojos.sh reejecutan la migración).
-- Aditiva y no destructiva: no modifica columnas existentes.
--
-- Backfill:
--   1. aquí se rellena desde `avistamientos.ts_ini` (sidecar F4), exacto;
--   2. `php tools/backfill_fotos_captured_at.php` completa el resto parseando
--      `nombre_real_antesconversion` y, si no hay fecha válida, `estancias.fecha_ini`.

DROP PROCEDURE IF EXISTS rf_fotos_captured_at;
DELIMITER $$
CREATE PROCEDURE rf_fotos_captured_at()
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'fotos'
                     AND column_name = 'captured_at') THEN
        ALTER TABLE `fotos` ADD COLUMN `captured_at` DATETIME(3) DEFAULT NULL
            COMMENT 'instante real de captura/detección de la cara (no es created)';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM information_schema.statistics
                   WHERE table_schema = DATABASE() AND table_name = 'fotos'
                     AND index_name = 'idx_fotos_estancia_captured') THEN
        ALTER TABLE `fotos` ADD KEY `idx_fotos_estancia_captured` (`estancia_id`, `captured_at`);
    END IF;
END$$
DELIMITER ;
CALL rf_fotos_captured_at();
DROP PROCEDURE IF EXISTS rf_fotos_captured_at;

-- 1) Sidecar F4: ts_ini del avistamiento es la captura exacta.
UPDATE `fotos` f
JOIN `avistamientos` a ON a.id = f.avistamiento_id
SET f.captured_at = a.ts_ini
WHERE f.captured_at IS NULL
  AND a.ts_ini IS NOT NULL;
