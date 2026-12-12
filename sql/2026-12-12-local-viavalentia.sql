-- 2026-12-12-local-viavalentia.sql — Alta del local `viavalentia` (spec 47)
--
-- Idempotente: si el local ya existe no hace nada. Lo aplica `deploy_prod.sh`
-- automáticamente en producción al ser un `sql/*.sql` nuevo.
--
-- NOTA: las cámaras del local NO se siembran aquí. Sus URLs RTSP llevan
-- credenciales y se dan de alta con `tools/import_cerraduras_cameras.php`
-- (descifra la BD de cerraduras y escribe solo en la BD de producción). Nunca
-- se versionan URLs con credenciales.
--
-- Rollback (manual, nunca automático): ver
-- `docs/specs/47-local-viavalentia.md` (sección «Rollback»).

INSERT INTO `locales`
    (`nombre`, `url_logo`, `aforo_max`, `aforo_actual`, `usuario`, `passw`,
     `directorio`, `jornada_partida`, `margen_fichaje_min`)
SELECT 'viavalentia', NULL, NULL, 0, NULL, NULL, NULL, 0, 30
WHERE NOT EXISTS (
    SELECT 1 FROM `locales` WHERE `nombre` = 'viavalentia'
);
