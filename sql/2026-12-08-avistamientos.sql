-- Migración 2026-12-08: avistamientos, estado de persona y fotos no destructivas.
--
-- Contexto: docs/specs/34-cero-perdidas-cero-errores.md (F4) y el plan
-- /root/.opencode/plan/2026-12-07-rf-f4-f5-f6-definitivo.md.
--
-- Reglas:
--   * ADITIVA: no borra ni renombra nada de lo existente.
--   * IDEMPOTENTE: se puede ejecutar dos veces sin error (deploy_prod.sh aplica
--     cada fichero sql/ nuevo una sola vez, pero un rehearsal o un reset puede
--     repetirlo).
--   * Las BD son MySQL/MariaDB. Se usa un procedimiento temporal para los ALTER
--     condicionales porque `ADD COLUMN IF NOT EXISTS` no existe en todas las
--     versiones.
--
--   mysql -uroot reconocimientofacial < sql/2026-12-08-avistamientos.sql

-- ---------------------------------------------------------------------------
-- 1. Avistamientos: un pase de una persona por una cámara.
--    Es la unidad que NUNCA se pierde; la identidad es una asignación encima.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `avistamientos` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `local_id` INT(11) NOT NULL DEFAULT 1,
  `camara_id` VARCHAR(64) NOT NULL DEFAULT '',
  -- Idempotencia de la ingesta: generation + session_key del stream.
  `clave` VARCHAR(191) NOT NULL,
  `event_id` VARCHAR(191) DEFAULT NULL,
  `track_key` VARCHAR(191) DEFAULT NULL,
  `ts_ini` DATETIME(3) DEFAULT NULL,
  `ts_fin` DATETIME(3) DEFAULT NULL,
  `n_frames` INT(11) NOT NULL DEFAULT 0,
  `n_caras` INT(11) NOT NULL DEFAULT 0,
  `mejor_lado_px` FLOAT DEFAULT NULL,
  `mejor_nitidez` FLOAT DEFAULT NULL,
  `mejor_faceness` FLOAT DEFAULT NULL,
  `pose_mejor` VARCHAR(16) DEFAULT NULL,
  `calidad` FLOAT DEFAULT NULL,
  -- asignado    = tiene persona con evidencia clara
  -- tentativo   = nació como persona tentativa (posible duplicado)
  -- sin_rostro  = pase real sin cara identificable (cuenta para aforo)
  `estado` ENUM('asignado','tentativo','sin_rostro') NOT NULL DEFAULT 'asignado',
  `persona_id` INT(11) DEFAULT NULL,
  `confianza` FLOAT DEFAULT NULL,
  `metodo` VARCHAR(32) DEFAULT NULL,
  `segunda_persona_id` INT(11) DEFAULT NULL,
  `segundo_score` FLOAT DEFAULT NULL,
  `embedding_ref` VARCHAR(255) DEFAULT NULL,
  `decidido_en` DATETIME(3) DEFAULT NULL,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_avist_clave` (`clave`),
  KEY `idx_avist_persona` (`persona_id`),
  KEY `idx_avist_cam_ts` (`camara_id`, `ts_ini`),
  KEY `idx_avist_estado` (`estado`),
  KEY `idx_avist_local_ts` (`local_id`, `ts_ini`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- 2. Historial de asignaciones: toda decisión (auto, consolidación, juez o
--    humano) deja rastro para poder deshacer y auditar.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `asignaciones_historial` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `avistamiento_id` INT(11) DEFAULT NULL,
  `persona_antes` INT(11) DEFAULT NULL,
  `persona_despues` INT(11) DEFAULT NULL,
  `fuente` ENUM('auto','consolidacion','qwen','humano') NOT NULL DEFAULT 'auto',
  `score` FLOAT DEFAULT NULL,
  `detalle` VARCHAR(255) DEFAULT NULL,
  `ts` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_hist_avist` (`avistamiento_id`),
  KEY `idx_hist_personas` (`persona_antes`, `persona_despues`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- 3. Restricciones de identidad: pares que NUNCA deben fusionarse (dos caras en
--    el mismo frame, separación manual, tránsito imposible) y pares que SIEMPRE
--    van juntos (misma pista, continuidad verificada).
--    `fuerza` permite que la consolidación automática añada vetos débiles.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `restricciones_identidad` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `local_id` INT(11) NOT NULL DEFAULT 1,
  `tipo` ENUM('nunca_unir','siempre_unir') NOT NULL,
  `a_tipo` ENUM('persona','avistamiento') NOT NULL,
  `a_id` INT(11) NOT NULL,
  `b_tipo` ENUM('persona','avistamiento') NOT NULL,
  `b_id` INT(11) NOT NULL,
  `origen` ENUM('coocurrencia','pista','continuidad','topologia','qwen','humano')
          NOT NULL DEFAULT 'coocurrencia',
  `fuerza` ENUM('dura','debil') NOT NULL DEFAULT 'dura',
  `ts` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_restr_par` (`local_id`, `tipo`, `a_tipo`, `a_id`, `b_tipo`, `b_id`),
  KEY `idx_restr_a` (`a_tipo`, `a_id`),
  KEY `idx_restr_b` (`b_tipo`, `b_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- 4. Columnas nuevas (idempotentes) en personas, fotos y estancias.
-- ---------------------------------------------------------------------------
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

-- personas: la identidad deja de ser "todo o nada".
CALL rf_add_column_if_missing('personas', 'estado',
  "`estado` ENUM('tentativa','confirmada','fusionada') NOT NULL DEFAULT 'confirmada'");
CALL rf_add_column_if_missing('personas', 'fusionada_en', "`fusionada_en` INT(11) DEFAULT NULL");
CALL rf_add_column_if_missing('personas', 'posible_duplicado_de',
  "`posible_duplicado_de` INT(11) DEFAULT NULL");
CALL rf_add_column_if_missing('personas', 'confirmada_en',
  "`confirmada_en` DATETIME DEFAULT NULL");

-- fotos: se conservan todas; una es la portada de la estancia.
CALL rf_add_column_if_missing('fotos', 'avistamiento_id', "`avistamiento_id` INT(11) DEFAULT NULL");
CALL rf_add_column_if_missing('fotos', 'es_portada',
  "`es_portada` TINYINT(1) NOT NULL DEFAULT 0");

-- estancias: enlace con el avistamiento que la originó.
CALL rf_add_column_if_missing('estancias', 'avistamiento_id',
  "`avistamiento_id` INT(11) DEFAULT NULL");

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;

-- Índices nuevos (idempotentes por comprobación previa).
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

CALL rf_add_index_if_missing('personas', 'idx_personas_estado', 'KEY `idx_personas_estado` (`estado`)');
CALL rf_add_index_if_missing('fotos', 'idx_fotos_avist', 'KEY `idx_fotos_avist` (`avistamiento_id`)');

DROP PROCEDURE IF EXISTS `rf_add_index_if_missing`;
