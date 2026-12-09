-- Migración 2026-12-09: asociación de cruces de línea con personas.
--
-- Objetivo: cada cruce conoce a qué PERSONA pertenece (o queda marcado como no
-- identificable). La relación principal es:
--
--     cruce -> avistamiento (pase) -> persona actual
--
-- Así, si un avistamiento se identifica más tarde, se fusiona o se corrige, el
-- cruce lo refleja sin reescribir historia. Las asociaciones MANUALES se
-- bloquean y no las sobrescribe la reconciliación automática.
--
-- Reglas de la migración:
--   * ADITIVA: no borra ni renombra nada existente.
--   * IDEMPOTENTE: se puede ejecutar dos veces sin error (deploy_prod.sh aplica
--     cada fichero sql/ nuevo una sola vez; un reset puede repetirlo).
--   * Compatible MySQL/MariaDB: ALTER condicional vía procedimiento temporal.
--
--   mysql -uroot reconocimientofacial < sql/2026-12-09-cruces-personas.sql

-- ---------------------------------------------------------------------------
-- 1. Columnas de asociación en cruces_lineas.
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

-- Compatibilidad: instalaciones sin la migración de vínculos (2026-08-19).
CALL rf_add_column_if_missing('cruces_lineas', 'video_id',
  "`video_id` INT UNSIGNED DEFAULT NULL COMMENT 'vídeo de movimiento donde se detectó el cruce'");
CALL rf_add_column_if_missing('cruces_lineas', 'persona_id',
  "`persona_id` INT UNSIGNED DEFAULT NULL COMMENT 'persona efectiva (caché) del cruce'");
-- Pase (avistamiento) relacionado con el cruce.
CALL rf_add_column_if_missing('cruces_lineas', 'avistamiento_id',
  "`avistamiento_id` INT(11) DEFAULT NULL COMMENT 'avistamiento (pase) asociado al cruce'");
-- Instante preciso del cruce (epoch con ms); `fecha` es solo soporte heredado.
CALL rf_add_column_if_missing('cruces_lineas', 'capture_ts',
  "`capture_ts` DATETIME(3) DEFAULT NULL COMMENT 'instante exacto del cruce'");
-- Contexto del evento de movimiento donde ocurrió el cruce.
CALL rf_add_column_if_missing('cruces_lineas', 'event_id',
  "`event_id` VARCHAR(191) DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'frame_idx',
  "`frame_idx` INT(11) DEFAULT NULL");
-- Identificador estable de la pista corporal que cruzó (cámara:gen:track).
CALL rf_add_column_if_missing('cruces_lineas', 'body_track_key',
  "`body_track_key` VARCHAR(191) DEFAULT NULL");
-- Caja corporal normalizada (0..1) en el instante del cruce.
CALL rf_add_column_if_missing('cruces_lineas', 'body_x1_norm', "`body_x1_norm` FLOAT DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'body_y1_norm', "`body_y1_norm` FLOAT DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'body_x2_norm', "`body_x2_norm` FLOAT DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'body_y2_norm', "`body_y2_norm` FLOAT DEFAULT NULL");
-- Estado explícito de la asociación. `persona_id` se conserva como caché de la
-- persona efectiva (compatibilidad con el panel y con código histórico).
CALL rf_add_column_if_missing('cruces_lineas', 'estado_asociacion',
  "`estado_asociacion` ENUM('pendiente','identificado_auto','no_identificado','ambiguo','identificado_manual','no_identificado_manual','legacy_sin_verificar') NOT NULL DEFAULT 'pendiente'");
CALL rf_add_column_if_missing('cruces_lineas', 'metodo_asociacion',
  "`metodo_asociacion` ENUM('body_track','espacio_temporal','manual','legacy_temporal') DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'confianza_asociacion',
  "`confianza_asociacion` FLOAT DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'motivo_asociacion',
  "`motivo_asociacion` VARCHAR(255) DEFAULT NULL");
CALL rf_add_column_if_missing('cruces_lineas', 'asociacion_bloqueada',
  "`asociacion_bloqueada` TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1 = decisión manual; no la sobrescribe la reconciliación'");
CALL rf_add_column_if_missing('cruces_lineas', 'asociado_en',
  "`asociado_en` DATETIME(3) DEFAULT NULL");

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;

-- ---------------------------------------------------------------------------
-- 2. Observaciones espaciales de cada avistamiento.
--    Guarda, por fotograma con cara, la caja facial y la pista/caja corporal que
--    se le asocia. Permite relacionar un cruce (pista corporal) con la cara del
--    mismo cuerpo aunque la identificación llegue antes o después.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `avistamiento_observaciones` (
  `id` BIGINT(20) NOT NULL AUTO_INCREMENT,
  `avistamiento_id` INT(11) NOT NULL,
  `camara_id` VARCHAR(64) NOT NULL DEFAULT '',
  `clave_obs` VARCHAR(191) DEFAULT NULL COMMENT 'clave idempotente observación (avistamiento+pista+frame)',
  `capture_ts` DATETIME(3) DEFAULT NULL,
  `event_id` VARCHAR(191) DEFAULT NULL,
  `frame_idx` INT(11) DEFAULT NULL,
  `body_track_key` VARCHAR(191) DEFAULT NULL,
  `face_x1_norm` FLOAT DEFAULT NULL,
  `face_y1_norm` FLOAT DEFAULT NULL,
  `face_x2_norm` FLOAT DEFAULT NULL,
  `face_y2_norm` FLOAT DEFAULT NULL,
  `body_x1_norm` FLOAT DEFAULT NULL,
  `body_y1_norm` FLOAT DEFAULT NULL,
  `body_x2_norm` FLOAT DEFAULT NULL,
  `body_y2_norm` FLOAT DEFAULT NULL,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_avistobs_clave` (`clave_obs`),
  KEY `idx_avistobs_avist` (`avistamiento_id`),
  KEY `idx_avistobs_track_ts` (`body_track_key`, `capture_ts`),
  KEY `idx_avistobs_cam_ts` (`camara_id`, `capture_ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- 3. Historial de asociaciones cruce <-> avistamiento/persona.
--    Toda decisión (auto, reconciliación, manual, migración) deja rastro y
--    permite auditar y deshacer.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `cruce_asignaciones_historial` (
  `id` BIGINT(20) NOT NULL AUTO_INCREMENT,
  `cruce_id` INT(11) NOT NULL,
  `avistamiento_antes` INT(11) DEFAULT NULL,
  `avistamiento_despues` INT(11) DEFAULT NULL,
  `persona_antes` INT(11) DEFAULT NULL,
  `persona_despues` INT(11) DEFAULT NULL,
  `estado_antes` VARCHAR(32) DEFAULT NULL,
  `estado_despues` VARCHAR(32) DEFAULT NULL,
  `origen` ENUM('auto','reconciliacion','manual','migracion') NOT NULL DEFAULT 'auto',
  `actor` VARCHAR(64) DEFAULT NULL,
  `motivo` VARCHAR(255) DEFAULT NULL,
  `ts` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_crucehist_cruce` (`cruce_id`),
  KEY `idx_crucehist_personas` (`persona_antes`, `persona_despues`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- 4. Índices de apoyo (idempotentes).
-- ---------------------------------------------------------------------------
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

CALL rf_add_index_if_missing('cruces_lineas', 'idx_cruces_avist', 'KEY `idx_cruces_avist` (`avistamiento_id`)');
CALL rf_add_index_if_missing('cruces_lineas', 'idx_cruces_estado_asoc', 'KEY `idx_cruces_estado_asoc` (`estado_asociacion`)');
CALL rf_add_index_if_missing('cruces_lineas', 'idx_cruces_track', 'KEY `idx_cruces_track` (`body_track_key`)');

DROP PROCEDURE IF EXISTS `rf_add_index_if_missing`;

-- ---------------------------------------------------------------------------
-- 5. Marcar asociaciones históricas como "sin verificar".
--    Las personas atribuidas por proximidad temporal (margen 30 s) no son
--    evidencia suficiente; se conservan pero dejan de presentarse como ciertas.
--    Idempotente: solo actúa sobre filas aún 'pendiente' con persona ya puesta.
-- ---------------------------------------------------------------------------
UPDATE `cruces_lineas`
   SET `estado_asociacion` = 'legacy_sin_verificar',
       `metodo_asociacion` = COALESCE(`metodo_asociacion`, 'legacy_temporal')
 WHERE `estado_asociacion` = 'pendiente'
   AND `persona_id` IS NOT NULL
   AND `avistamiento_id` IS NULL;
