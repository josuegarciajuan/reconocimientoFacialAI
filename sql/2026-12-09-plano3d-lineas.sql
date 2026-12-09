-- 2026-12-09 · Líneas de vigilancia dibujadas sobre el plano 3D.
--
-- Dos tablas ADITIVAS y reversibles:
--
--   1) plano3d_camara_calib — calibración ÓPTICA por cámara para el visor 3D
--      (inclinación vertical, FOV horizontal/vertical, roll y una foto de la
--      colocación de la cámara en la maqueta). Es independiente de
--      `camaras.calib` (esa columna son umbrales de reconocimiento facial).
--
--   2) plano3d_lineas — posición 3D de cada línea de vigilancia (`lineas.id`)
--      sobre la maqueta, con su confianza y estado de verificación. El vínculo
--      con la línea del plano 2D sigue viviendo en `lineas_plano.linea_id`.
--
-- Portátil MariaDB/MySQL (no usa ADD COLUMN IF NOT EXISTS).
-- Aplicar en las dos instancias:
--   mysql reconocimientofacial      < sql/2026-12-09-plano3d-lineas.sql
--   mysql reconocimientofacial_ojos < sql/2026-12-09-plano3d-lineas.sql

CREATE TABLE IF NOT EXISTS `plano3d_camara_calib` (
  `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `camara_id` INT NOT NULL,
  `local_id` INT NOT NULL DEFAULT 0,
  `planta_id` INT NOT NULL DEFAULT 0,
  `pitch` DOUBLE NOT NULL DEFAULT 0
      COMMENT 'inclinación vertical (grados; positivo = mira hacia abajo)',
  `fov_h` DOUBLE NOT NULL DEFAULT 68 COMMENT 'FOV horizontal (grados)',
  `fov_v` DOUBLE NOT NULL DEFAULT 43 COMMENT 'FOV vertical (grados)',
  `roll` DOUBLE NOT NULL DEFAULT 0,
  `cam_x` DOUBLE NOT NULL DEFAULT 0 COMMENT 'posición de la cámara en la maqueta (m)',
  `cam_z` DOUBLE NOT NULL DEFAULT 0,
  `cam_alto` DOUBLE NOT NULL DEFAULT 2.4,
  `cam_rumbo` DOUBLE NOT NULL DEFAULT 0,
  `maqueta_hash` VARCHAR(64) NOT NULL DEFAULT ''
      COMMENT 'huella de la maqueta con la que se calculó; si cambia, baja la confianza',
  `confianza` DOUBLE NOT NULL DEFAULT 0,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_plano3d_calib_camara` (`camara_id`),
  KEY `idx_plano3d_calib_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COMMENT='Calibración óptica por cámara para el plano 3D';

CREATE TABLE IF NOT EXISTS `plano3d_lineas` (
  `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `linea_id` INT NOT NULL,
  `camara_id` INT NOT NULL DEFAULT 0,
  `local_id` INT NOT NULL DEFAULT 0,
  `planta_id` INT NOT NULL DEFAULT 0,
  `ax` DOUBLE NOT NULL DEFAULT 0 COMMENT 'extremo A (x, m)',
  `az` DOUBLE NOT NULL DEFAULT 0 COMMENT 'extremo A (z, m)',
  `bx` DOUBLE NOT NULL DEFAULT 0 COMMENT 'extremo B (x, m)',
  `bz` DOUBLE NOT NULL DEFAULT 0 COMMENT 'extremo B (z, m)',
  `cota` DOUBLE NOT NULL DEFAULT 0 COMMENT 'altura del suelo de la planta (m)',
  `alto` DOUBLE NOT NULL DEFAULT 2.0 COMMENT 'altura de la cortina vertical (m)',
  `confianza` DOUBLE NOT NULL DEFAULT 0,
  `estado` VARCHAR(16) NOT NULL DEFAULT 'pendiente'
      COMMENT 'verificada | sin_verificar | pendiente | deriva',
  `origen` VARCHAR(16) NOT NULL DEFAULT 'auto'
      COMMENT 'auto | plano2d | manual',
  `verificada_en` TIMESTAMP NULL DEFAULT NULL,
  `created` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_plano3d_linea` (`linea_id`),
  KEY `idx_plano3d_linea_camara` (`camara_id`),
  KEY `idx_plano3d_linea_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COMMENT='Posición 3D de las líneas de vigilancia sobre la maqueta';
