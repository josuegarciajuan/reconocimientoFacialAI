-- 2026-12-09 (v2) · Mejora del trazado de líneas en el plano 3D.
--
-- Cambios ADITIVOS sobre las tablas de `2026-12-09-plano3d-lineas.sql`:
--
--   plano3d_camara_calib:
--     + homografia        JSON con la homografía suelo->imagen (calibración
--                         asistida por 4+ correspondencias).
--     + algoritmo_version versión del algoritmo que produjo la calibración.
--
--   plano3d_lineas:
--     + puntos            JSON con la polilínea [[x,z],...] recortada a la
--                         superficie transitable (suelos/escaleras).
--     + algoritmo_version versión del algoritmo que produjo la geometría.
--
-- Las filas antiguas quedan con algoritmo_version = 0 y se recalculan solas la
-- próxima vez que se pulse «Ver líneas».
--
-- Portátil MariaDB/MySQL (no usa ADD COLUMN IF NOT EXISTS).
-- Aplicar en las dos instancias:
--   mysql reconocimientofacial      < sql/2026-12-09-plano3d-lineas-v2.sql
--   mysql reconocimientofacial_ojos < sql/2026-12-09-plano3d-lineas-v2.sql

SET @db := DATABASE();

-- plano3d_camara_calib.homografia
SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'homografia');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN homografia text DEFAULT NULL COMMENT ''homografía suelo->imagen (JSON, 9 valores)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- plano3d_camara_calib.algoritmo_version
SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'algoritmo_version');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN algoritmo_version int NOT NULL DEFAULT 0 COMMENT ''versión del algoritmo de calibración''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- plano3d_lineas.puntos
SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_lineas' AND COLUMN_NAME = 'puntos');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_lineas ADD COLUMN puntos text DEFAULT NULL COMMENT ''polilínea [[x,z],...] sobre superficie transitable (JSON)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- plano3d_lineas.algoritmo_version
SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_lineas' AND COLUMN_NAME = 'algoritmo_version');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_lineas ADD COLUMN algoritmo_version int NOT NULL DEFAULT 0 COMMENT ''versión del algoritmo de geometría''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;
