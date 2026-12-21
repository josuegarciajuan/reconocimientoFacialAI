-- Migración 2026-12-21: cruces continuos por persona y línea.
--
-- Objetivo: la misma persona oscilando junto a una línea (o un track que se
-- pierde y se recrea) no genera un cruce con foto cada pocos segundos.
-- Equivalente para líneas de la estancia continua + cuota de fotos (spec 53/54),
-- pero la identidad del cruce llega después: la regla se aplica al reconciliar.
--
-- `continuacion_de` = id del cruce PRINCIPAL de esa presencia continua (misma
-- persona + misma línea, huecos <= RF_CRUCE_CONTINUO_S). NULL = cruce principal.
-- La fila del cruce se conserva (aforo y fichajes no cambian); solo se archiva
-- su foto si sobra respecto a RF_CRUCE_MAX_FOTOS.
--
-- Reglas: ADITIVA, IDEMPOTENTE, compatible MySQL/MariaDB.
--
--   mysql -uroot reconocimientofacial < sql/2026-12-21-cruces-continuos.sql

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;
DELIMITER $$
CREATE PROCEDURE `rf_add_column_if_missing`(
  IN p_table VARCHAR(64), IN p_column VARCHAR(64), IN p_ddl TEXT)
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table
      AND COLUMN_NAME = p_column
  ) THEN
    SET @rf_sql = CONCAT('ALTER TABLE `', p_table, '` ADD COLUMN ', p_ddl);
    PREPARE rf_stmt FROM @rf_sql;
    EXECUTE rf_stmt;
    DEALLOCATE PREPARE rf_stmt;
  END IF;
END$$
DELIMITER ;

CALL rf_add_column_if_missing('cruces_lineas', 'continuacion_de',
  "`continuacion_de` INT(11) DEFAULT NULL COMMENT 'id del cruce principal si este es continuacion de la misma presencia'");

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;

DROP PROCEDURE IF EXISTS `rf_add_index_if_missing`;
DELIMITER $$
CREATE PROCEDURE `rf_add_index_if_missing`(
  IN p_table VARCHAR(64), IN p_index VARCHAR(64), IN p_ddl TEXT)
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table
      AND INDEX_NAME = p_index
  ) THEN
    SET @rf_sql = CONCAT('ALTER TABLE `', p_table, '` ADD ', p_ddl);
    PREPARE rf_stmt FROM @rf_sql;
    EXECUTE rf_stmt;
    DEALLOCATE PREPARE rf_stmt;
  END IF;
END$$
DELIMITER ;

CALL rf_add_index_if_missing('cruces_lineas', 'idx_cruces_continuacion',
  'KEY `idx_cruces_continuacion` (`continuacion_de`)');
CALL rf_add_index_if_missing('cruces_lineas', 'idx_cruces_linea_persona_ts',
  'KEY `idx_cruces_linea_persona_ts` (`linea_id`, `persona_id`, `capture_ts`)');

DROP PROCEDURE IF EXISTS `rf_add_index_if_missing`;
