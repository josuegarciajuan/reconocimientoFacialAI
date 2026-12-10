-- 2026-12-11 · Pares de la calibración manual cámara↔maqueta 3D.
--
-- ADITIVA e idempotente. Guarda los pares {img:[u,v], world:[x,y,z]} con los
-- que se calibró una cámara, para poder reabrir y editar la calibración y para
-- auditar de dónde sale cada pose.
--
-- Aplicar en las dos instancias:
--   mysql reconocimientofacial      < sql/2026-12-11-plano3d-calib-puntos.sql
--   mysql reconocimientofacial_ojos < sql/2026-12-11-plano3d-calib-puntos.sql

SET @db := DATABASE();

SET @existe := (SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = @db AND TABLE_NAME = 'plano3d_camara_calib' AND COLUMN_NAME = 'puntos');
SET @ddl := IF(@existe = 0,
  'ALTER TABLE plano3d_camara_calib ADD COLUMN puntos text DEFAULT NULL COMMENT ''pares imagen<->mundo de la calibración manual (JSON)''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;
