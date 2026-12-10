-- Migración 2026-12-10: trayectos en coordenadas de la maqueta (metros).
--
-- Contexto: los `senderos` / `senderos_puntos` se dibujaban SOLO en píxeles del
-- lienzo 2D (750x562). Para poder reproducir rutas sobre la maqueta 3D y dibujar
-- trayectos en ella, se añaden columnas métricas (x_m, z_m, planta_id). NO se
-- tocan las columnas en píxeles: el editor 2D sigue funcionando igual.
--
-- Aditiva y no destructiva. Aplicar en reconocimientofacial:
--   mysql -uroot reconocimientofacial < sql/2026-12-10-trayectos-3d.sql
-- Idempotente vía deploy/scripts; aquí sentencias ALTER puras.

-- Puntos de sendero en metros (coordenadas de la maqueta).
ALTER TABLE `senderos_puntos`
    ADD COLUMN `x_m` DECIMAL(10,3) DEFAULT NULL COMMENT 'X en metros (maqueta)',
    ADD COLUMN `z_m` DECIMAL(10,3) DEFAULT NULL COMMENT 'Z en metros (maqueta)',
    ADD COLUMN `planta_id` INT DEFAULT NULL COMMENT 'Planta de la maqueta';

-- Metadatos del sendero: origen, lote de migración y longitud calculada.
ALTER TABLE `senderos`
    ADD COLUMN `origen` VARCHAR(16) NOT NULL DEFAULT 'manual'
        COMMENT 'manual | migrado_2d | manual_3d',
    ADD COLUMN `lote_migracion` VARCHAR(40) DEFAULT NULL
        COMMENT 'Identificador del lote de migración (para poder borrarlo)',
    ADD COLUMN `longitud_m` DECIMAL(10,3) DEFAULT NULL
        COMMENT 'Longitud de la polilínea en metros',
    ADD COLUMN `planta_ini` INT DEFAULT NULL,
    ADD COLUMN `planta_fin` INT DEFAULT NULL,
    ADD KEY `idx_senderos_lote` (`lote_migracion`);
