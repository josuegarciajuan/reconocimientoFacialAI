-- 2026-12-10 · Autoubicación de cámaras del plano 3D (calibración desde el directo).
--
-- ADITIVA e idempotente sobre `plano3d_camara_calib` y `plano3d_lineas`:
--
--   plano3d_camara_calib (v3):
--     + lente        rectilinea | gran_angular | ojo_de_pez | equisolida
--     + k1, k2       distorsión radial (solo gran_angular)
--     + aspecto      ancho/alto real del fotograma con el que se calibró
--     + residuo_px   error medio del ajuste contra el directo
--     + cobertura    fracción de borde sintético con soporte real (0..1)
--     + metodo       manual | plano2d | auto | homografia
--     + pose_auto    1 si la pose viene de la autocalibración (no de la maqueta)
--     + autocalib_en fecha de la última autoubicación aplicada
--
--   plano3d_autocalib (nueva): borradores de pose con sus métricas, las líneas
--     antes/después y las imágenes de previsualización. Es el registro de
--     auditoría de todo lo que la autocalibración propone o aplica.
--
--   plano3d_ajustes (nueva): modo de aplicación por local
--     (revisar | auto | avisar) y umbrales opcionales en JSON.
--
-- Portátil MariaDB/MySQL (no usa ADD COLUMN IF NOT EXISTS).
-- Aplicar en las dos instancias:
--   mysql reconocimientofacial      < sql/2026-12-10-plano3d-autocalib.sql
--   mysql reconocimientofacial_ojos < sql/2026-12-10-plano3d-autocalib.sql

SET @db := DATABASE();

-- --------------------------------------------------------------------------
-- plano3d_camara_calib: columnas de la v3
-- --------------------------------------------------------------------------

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'lente');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN lente varchar(16) NOT NULL DEFAULT ''rectilinea'' COMMENT ''modelo de lente (rectilinea|gran_angular|ojo_de_pez|equisolida)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'k1');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN k1 double NOT NULL DEFAULT 0 COMMENT ''distorsión radial k1 (gran angular)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'k2');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN k2 double NOT NULL DEFAULT 0 COMMENT ''distorsión radial k2 (gran angular)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'aspecto');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN aspecto double NOT NULL DEFAULT 0 COMMENT ''ancho/alto real del fotograma''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'residuo_px');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN residuo_px double NOT NULL DEFAULT 0 COMMENT ''error medio del ajuste (px)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'cobertura');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN cobertura double NOT NULL DEFAULT 0 COMMENT ''fracción de borde sintético con soporte real (0..1)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'metodo');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN metodo varchar(16) NOT NULL DEFAULT '''' COMMENT ''manual|plano2d|auto|homografia''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'pose_auto');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN pose_auto tinyint(1) NOT NULL DEFAULT 0 COMMENT ''1 si la pose viene de la autocalibración''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'autocalib_en');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN autocalib_en timestamp NULL DEFAULT NULL COMMENT ''última autoubicación aplicada''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- --------------------------------------------------------------------------
-- plano3d_autocalib: borradores, aplicadas y descartadas
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS `plano3d_autocalib` (
  `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `local_id` INT NOT NULL DEFAULT 0,
  `camara_id` INT NOT NULL,
  `planta_id` INT NOT NULL DEFAULT 0,
  `estado` VARCHAR(16) NOT NULL DEFAULT 'borrador'
      COMMENT 'borrador | aplicada | descartada | revertida | auto | error',
  `pose` TEXT DEFAULT NULL COMMENT 'pose propuesta (JSON: x,z,alto,rumbo,pitch,roll,fov,aspecto)',
  `lente` VARCHAR(16) NOT NULL DEFAULT 'rectilinea',
  `k1` DOUBLE NOT NULL DEFAULT 0,
  `k2` DOUBLE NOT NULL DEFAULT 0,
  `residuo_px` DOUBLE NOT NULL DEFAULT 0,
  `cobertura` DOUBLE NOT NULL DEFAULT 0,
  `ambiguedad` DOUBLE NOT NULL DEFAULT 0,
  `confianza` DOUBLE NOT NULL DEFAULT 0,
  `maqueta_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `imagenes` TEXT DEFAULT NULL COMMENT 'JSON {actual, propuesta} rutas runtime',
  `pose_anterior` TEXT DEFAULT NULL COMMENT 'JSON de la calibración previa (para revertir)',
  `lineas_antes` TEXT DEFAULT NULL COMMENT 'JSON de plano3d_lineas antes de aplicar',
  `lineas_despues` TEXT DEFAULT NULL COMMENT 'JSON de plano3d_lineas tras aplicar',
  `mensaje` VARCHAR(255) NOT NULL DEFAULT '',
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `decidida_en` TIMESTAMP NULL DEFAULT NULL,
  `decidida_por` VARCHAR(64) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  KEY `idx_p3d_auto_local` (`local_id`, `estado`),
  KEY `idx_p3d_auto_camara` (`camara_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COMMENT='Borradores y auditoría de la autoubicación de cámaras del plano 3D';

-- --------------------------------------------------------------------------
-- plano3d_ajustes: modo de aplicación por local
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS `plano3d_ajustes` (
  `local_id` INT NOT NULL,
  `autocalib_modo` VARCHAR(16) NOT NULL DEFAULT 'revisar'
      COMMENT 'revisar | auto | avisar',
  `umbrales` TEXT DEFAULT NULL COMMENT 'JSON con umbrales de auto-aplicación',
  `updated` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COMMENT='Ajustes del plano 3D por local';
