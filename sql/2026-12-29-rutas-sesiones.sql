-- Migración 2026-12-29: RUTA = sesión de actividad de una persona en un local.
--
-- Contexto: docs/specs/04-spec-rutas.md + 45-trayectos-3d.md.
-- Una ruta empieza con la primera evidencia fiable (estancia o cruce) y se
-- cierra cuando pasan MÁS de N minutos sin evidencias (N configurable por local
-- en `locales.ruta_inactividad_minutos`, por defecto 30). El índice que crea
-- este fichero es REGENERABLE: la fuente de verdad son `estancias` y
-- `cruces_lineas` (lo reconstruye libs/rutas_sesiones.php).
--
-- Reglas: ADITIVA e IDEMPOTENTE (se puede ejecutar varias veces sin error).
--   mysql -uroot reconocimientofacial < sql/2026-12-29-rutas-sesiones.sql
--   (en ojos: reconocimientofacial_ojos)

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

-- 1. Configuración por local: minutos de inactividad que cierran una ruta.
CALL rf_add_column_if_missing('locales', 'ruta_inactividad_minutos',
  "`ruta_inactividad_minutos` INT NOT NULL DEFAULT 30 COMMENT 'minutos sin evidencias que cierran una ruta (1..1440)'");

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;

-- 2. Índice de sesiones de actividad (una fila por ruta de persona+local).
CREATE TABLE IF NOT EXISTS `rutas_sesiones` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `local_id` INT(11) NOT NULL,
  `persona_id` INT(11) NOT NULL,
  `fecha_ini` DATETIME NOT NULL,
  `fecha_fin_evidencia` DATETIME NOT NULL,
  `num_estancias` INT(11) NOT NULL DEFAULT 0,
  `num_cruces` INT(11) NOT NULL DEFAULT 0,
  `num_camaras` INT(11) NOT NULL DEFAULT 0,
  `primer_tipo` ENUM('estancia','cruce') NOT NULL DEFAULT 'estancia',
  `primer_evidencia_id` INT(11) NOT NULL DEFAULT 0,
  `ultimo_tipo` ENUM('estancia','cruce') NOT NULL DEFAULT 'estancia',
  `ultimo_evidencia_id` INT(11) NOT NULL DEFAULT 0,
  `version_calculo` INT(11) NOT NULL DEFAULT 1,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_rutas_sesion_persona` (`local_id`, `persona_id`, `fecha_ini`),
  KEY `idx_rutas_sesion_fin` (`local_id`, `fecha_fin_evidencia`),
  KEY `idx_rutas_sesion_ini` (`local_id`, `fecha_ini`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 3. Evidencias de cada ruta (un evento pertenece a una única ruta). Se guardan
--    también los cruces anidados dentro de una estancia de su misma cámara.
--    `evidencia_id` generada = COALESCE(estancia_id, cruce_id) para que el
--    UNIQUE sea válido con columnas NULL.
CREATE TABLE IF NOT EXISTS `rutas_eventos` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `ruta_id` INT(11) NOT NULL,
  `tipo` ENUM('estancia','cruce') NOT NULL,
  `estancia_id` INT(11) DEFAULT NULL,
  `cruce_id` INT(11) DEFAULT NULL,
  `orden` INT(11) NOT NULL DEFAULT 0,
  `evidencia_id` INT(11) GENERATED ALWAYS AS (COALESCE(`estancia_id`, `cruce_id`)) STORED,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_ruta_evidencia` (`ruta_id`, `tipo`, `evidencia_id`),
  KEY `idx_ruta_ev_ruta` (`ruta_id`, `orden`),
  KEY `idx_ruta_ev_estancia` (`estancia_id`),
  KEY `idx_ruta_ev_cruce` (`cruce_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 4. Cola de recálculo pendiente (idempotente por local+persona; conserva el
--    menor `desde`).
CREATE TABLE IF NOT EXISTS `rutas_recalculo_pendiente` (
  `id` INT(11) NOT NULL AUTO_INCREMENT,
  `local_id` INT(11) NOT NULL,
  `persona_id` INT(11) NOT NULL,
  `desde` DATETIME DEFAULT NULL,
  `motivo` VARCHAR(255) NOT NULL DEFAULT '',
  `solicitado_en` DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_ruta_recalc_persona` (`local_id`, `persona_id`),
  KEY `idx_ruta_recalc_cola` (`local_id`, `solicitado_en`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
