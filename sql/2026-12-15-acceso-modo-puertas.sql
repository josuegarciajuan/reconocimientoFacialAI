-- Migración 2026-12-15: modo de acceso por local (cámaras o líneas).
--
-- Sustituye el uso de camaras.puerta / camaras.salida por una configuración por
-- local:
--   * modo 'camaras': cada cámara tiene UN sentido (entrada|salida); un
--     avistamiento/estancia en ella es un evento de acceso.
--   * modo 'lineas' : varias líneas de cruce; cada una declara qué dirección
--     (1|2) representa ENTRADA; la contraria es SALIDA.
--
-- Todo se consulta mediante la vista v_acceso_eventos (libs/accesos.php).
--
-- Reglas: ADITIVA (no borra camaras.puerta/salida) e IDEMPOTENTE.
--   mysql -uroot reconocimientofacial < sql/2026-12-15-acceso-modo-puertas.sql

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

-- 1. Configuración en el local.
CALL rf_add_column_if_missing('locales', 'modo_acceso',
  "`modo_acceso` ENUM('camaras','lineas') NOT NULL DEFAULT 'camaras' COMMENT 'cómo se detectan entradas/salidas'");
CALL rf_add_column_if_missing('locales', 'acceso_recalc_pendiente',
  "`acceso_recalc_pendiente` TINYINT NOT NULL DEFAULT 0 COMMENT '1 = el conciliador debe regenerar fichajes'");

-- 2. Cruces y fichajes.
CALL rf_add_column_if_missing('cruces_lineas', 'notificacion_vista',
  "`notificacion_vista` TINYINT NOT NULL DEFAULT 0");
CALL rf_add_column_if_missing('fichajes', 'entrada_cruce_id',
  "`entrada_cruce_id` INT UNSIGNED DEFAULT NULL");
CALL rf_add_column_if_missing('fichajes', 'salida_cruce_id',
  "`salida_cruce_id` INT UNSIGNED DEFAULT NULL");

DROP PROCEDURE IF EXISTS `rf_add_column_if_missing`;

-- 3. Asignación de sentido por cámara (modo 'camaras').
CREATE TABLE IF NOT EXISTS `acceso_camaras` (
  `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `local_id` INT NOT NULL,
  `camara_id` INT NOT NULL,
  `sentido` ENUM('entrada','salida') NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_acceso_camara` (`camara_id`),
  KEY `idx_acceso_camaras_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 4. Dirección que representa ENTRADA por línea (modo 'lineas').
CREATE TABLE IF NOT EXISTS `acceso_lineas` (
  `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `local_id` INT NOT NULL,
  `linea_id` INT NOT NULL,
  `direccion_entrada` TINYINT NOT NULL COMMENT '1 | 2: dirección de cruce que cuenta como ENTRADA',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_acceso_linea` (`linea_id`),
  KEY `idx_acceso_lineas_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 5. Backfill desde camaras.puerta / camaras.salida (INSERT IGNORE: idempotente).
--    Solo una de las dos marcas => sentido; ambas o ninguna => sin asignar.
INSERT IGNORE INTO `acceso_camaras` (`local_id`, `camara_id`, `sentido`)
SELECT c.`local_id`, c.`id`, 'entrada'
  FROM `camaras` c
 WHERE c.`puerta` = 1 AND COALESCE(c.`salida`, 0) = 0 AND c.`local_id` > 0;

INSERT IGNORE INTO `acceso_camaras` (`local_id`, `camara_id`, `sentido`)
SELECT c.`local_id`, c.`id`, 'salida'
  FROM `camaras` c
 WHERE c.`salida` = 1 AND COALESCE(c.`puerta`, 0) = 0 AND c.`local_id` > 0;

-- 6. Vista unificada de eventos de acceso según el modo del local.
--    persona efectiva del cruce = misma regla que cruces_persona_efectiva_sql().
CREATE OR REPLACE VIEW `v_acceso_eventos` AS
SELECT c.`local_id` AS `local_id`,
       'estancia' AS `fuente`,
       e.`id` AS `fuente_id`,
       e.`camara_id` AS `camara_id`,
       NULL AS `linea_id`,
       NULLIF(e.`persona_id`, 0) AS `persona_id`,
       e.`fecha_ini` AS `instante`,
       ac.`sentido` AS `sentido`,
       e.`notificacion_vista` AS `notificacion_vista`
  FROM `estancias` e
  JOIN `camaras` c ON c.`id` = e.`camara_id`
  JOIN `locales` lo ON lo.`id` = c.`local_id` AND lo.`modo_acceso` = 'camaras'
  JOIN `acceso_camaras` ac ON ac.`camara_id` = e.`camara_id` AND ac.`local_id` = c.`local_id`
UNION ALL
SELECT c.`local_id` AS `local_id`,
       'cruce' AS `fuente`,
       cl.`id` AS `fuente_id`,
       l.`camara_id` AS `camara_id`,
       cl.`linea_id` AS `linea_id`,
       CASE WHEN cl.`asociacion_bloqueada` = 1 THEN cl.`persona_id`
            ELSE COALESCE(av.`persona_id`, cl.`persona_id`) END AS `persona_id`,
       COALESCE(cl.`capture_ts`, cl.`fecha`) AS `instante`,
       CASE WHEN cl.`direccion` = al.`direccion_entrada` THEN 'entrada' ELSE 'salida' END AS `sentido`,
       cl.`notificacion_vista` AS `notificacion_vista`
  FROM `cruces_lineas` cl
  JOIN `lineas` l ON l.`id` = cl.`linea_id`
  JOIN `camaras` c ON c.`id` = l.`camara_id`
  JOIN `locales` lo ON lo.`id` = c.`local_id` AND lo.`modo_acceso` = 'lineas'
  JOIN `acceso_lineas` al ON al.`linea_id` = cl.`linea_id` AND al.`local_id` = c.`local_id`
  LEFT JOIN `avistamientos` av ON av.`id` = cl.`avistamiento_id`
 WHERE cl.`direccion` IN (1, 2);
