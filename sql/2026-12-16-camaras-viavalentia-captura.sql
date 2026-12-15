-- 2026-12-16-camaras-viavalentia-captura.sql
-- Corrige las cámaras de viavalentia creadas tras la migración del 15/12:
--   * 50-65 seguían con los defaults antiguos 3/80/220 (disparador lento).
--   * 50-65 entraban por el stream principal 2560x1440 del NVR :557, lo que
--     saturaba los 2 núcleos asignados al proceso de viavalentia.
-- También deja los defaults de la tabla en los valores sensibles para futuras
-- altas. Idempotente.

-- 1) Sensibilidad de captura: solo cámaras que siguen con el default antiguo.
UPDATE camaras c
JOIN locales l ON l.id = c.local_id
SET c.segundos_analizar = 2,
    c.porcentaje_mov = 35,
    c.dontCare = 120
WHERE l.nombre = 'viavalentia'
  AND c.segundos_analizar = 3
  AND c.porcentaje_mov = 80
  AND c.dontCare = 220;

-- 2) Las cámaras del NVR :557 pasan al substream (352x288) para no decodificar
--    16 streams 2560x1440 en el proceso de captura. El stream principal sigue
--    disponible para instantáneas del panel (dofoto) y futuras capturas bajo
--    demanda.
UPDATE camaras c
JOIN locales l ON l.id = c.local_id
SET c.url_conexion = REPLACE(c.url_conexion, 'streamType=main', 'streamType=sub'),
    c.url_desdeserver = REPLACE(c.url_desdeserver, 'streamType=main', 'streamType=sub')
WHERE l.nombre = 'viavalentia'
  AND c.url_conexion LIKE '%:557/%'
  AND c.url_conexion LIKE '%streamType=main%';

-- 3) Defaults para futuras cámaras (mismo valor que la migración del 15/12).
ALTER TABLE camaras
    MODIFY COLUMN segundos_analizar INT DEFAULT 2,
    MODIFY COLUMN porcentaje_mov INT DEFAULT 35,
    MODIFY COLUMN dontCare INT DEFAULT 120;
