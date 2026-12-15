-- 2026-12-15-camaras-captura-hotel.sql — disparador de movimiento del hotel
-- Idempotente. Las cámaras de viavalentia se dieron de alta con los defaults
-- antiguos (segundos_analizar=3, porcentaje_mov=80, dontCare=220) y con un
-- fps nominal de 15 que el worker no procesa (max_fps=8). Eso exigía ~36
-- fotogramas con movimiento (~4,5 s continuos) y perdía los pases cortos.
-- Solo se ajustan las cámaras que siguen exactamente en esos defaults; una
-- calibración manual previa no se pisa.

UPDATE camaras c
JOIN locales l ON l.id = c.local_id
SET c.segundos_analizar = 2,
    c.porcentaje_mov = 35,
    c.dontCare = 120
WHERE l.nombre = 'viavalentia'
  AND c.segundos_analizar = 3
  AND c.porcentaje_mov = 80
  AND c.dontCare = 220;
