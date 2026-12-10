-- Migración 2026-12-10: trayectos en coordenadas de la maqueta (metros).
--
-- Contexto: los `senderos` / `senderos_puntos` se dibujaban SOLO en píxeles del
-- lienzo 2D (750x562). Para poder reproducir rutas sobre la maqueta 3D y dibujar
-- trayectos en ella, se añaden columnas métricas (x_m, z_m, planta_id). NO se
-- tocan las columnas en píxeles: el editor 2D sigue funcionando igual.
--
-- IDEMPOTENTE: comprueba information_schema antes de cada ALTER, para poder
-- reejecutarse sin error (lo requieren deploy_prod.sh y deploy_ojos.sh).
-- Aditiva y no destructiva. Aplicar en reconocimientofacial:
--   mysql -uroot reconocimientofacial < sql/2026-12-10-trayectos-3d.sql

DROP PROCEDURE IF EXISTS rf_trayectos_3d_cols;
DELIMITER $$
CREATE PROCEDURE rf_trayectos_3d_cols()
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos_puntos'
                     AND column_name = 'x_m') THEN
        ALTER TABLE `senderos_puntos` ADD COLUMN `x_m` DECIMAL(10,3) DEFAULT NULL
            COMMENT 'X en metros (maqueta)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos_puntos'
                     AND column_name = 'z_m') THEN
        ALTER TABLE `senderos_puntos` ADD COLUMN `z_m` DECIMAL(10,3) DEFAULT NULL
            COMMENT 'Z en metros (maqueta)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos_puntos'
                     AND column_name = 'planta_id') THEN
        ALTER TABLE `senderos_puntos` ADD COLUMN `planta_id` INT DEFAULT NULL
            COMMENT 'Planta de la maqueta';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND column_name = 'origen') THEN
        ALTER TABLE `senderos` ADD COLUMN `origen` VARCHAR(16) NOT NULL DEFAULT 'manual'
            COMMENT 'manual | migrado_2d | manual_3d';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND column_name = 'lote_migracion') THEN
        ALTER TABLE `senderos` ADD COLUMN `lote_migracion` VARCHAR(40) DEFAULT NULL
            COMMENT 'Identificador del lote de migración (para poder borrarlo)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND column_name = 'longitud_m') THEN
        ALTER TABLE `senderos` ADD COLUMN `longitud_m` DECIMAL(10,3) DEFAULT NULL
            COMMENT 'Longitud de la polilínea en metros';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND column_name = 'planta_ini') THEN
        ALTER TABLE `senderos` ADD COLUMN `planta_ini` INT DEFAULT NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND column_name = 'planta_fin') THEN
        ALTER TABLE `senderos` ADD COLUMN `planta_fin` INT DEFAULT NULL;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM information_schema.statistics
                   WHERE table_schema = DATABASE() AND table_name = 'senderos'
                     AND index_name = 'idx_senderos_lote') THEN
        ALTER TABLE `senderos` ADD KEY `idx_senderos_lote` (`lote_migracion`);
    END IF;
END$$
DELIMITER ;

CALL rf_trayectos_3d_cols();
DROP PROCEDURE IF EXISTS rf_trayectos_3d_cols;
