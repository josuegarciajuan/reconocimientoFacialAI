-- 2026-12-04 · Parámetros de reconocimiento POR CÁMARA.
--
-- Los umbrales de tamaño de cara, pose (pitch/yaw), nitidez y pistas dependen
-- de la instalación física (altura, inclinación, distancia, óptica, fps). Se
-- guardan por cámara en `camaras.calib` (JSON) y el motor los resuelve con
-- `Config.for_camera()` (override de cámara > .env global > default del código).
--
-- Aditiva y reversible: si la columna es NULL o el JSON está vacío, el motor
-- usa exactamente la configuración global de siempre.
--
-- Portable MariaDB/MySQL (MySQL 8 no admite ADD COLUMN IF NOT EXISTS).
--
-- Aplicar en las dos instancias:
--   mysql reconocimientofacial      < sql/2026-12-04-camaras-calib.sql
--   mysql reconocimientofacial_ojos < sql/2026-12-04-camaras-calib.sql

SET @existe := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'camaras'
    AND COLUMN_NAME = 'calib'
);
SET @ddl := IF(@existe = 0,
  'ALTER TABLE camaras ADD COLUMN calib json DEFAULT NULL COMMENT ''overrides de reconocimiento por cámara (docs/specs/31)''',
  'DO 0');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
