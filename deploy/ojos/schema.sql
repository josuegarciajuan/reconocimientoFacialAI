
/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET @OLD_CHARACTER_SET_RESULTS=@@CHARACTER_SET_RESULTS */;
/*!40101 SET @OLD_COLLATION_CONNECTION=@@COLLATION_CONNECTION */;
/*!40101 SET NAMES utf8mb4 */;
/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */;
/*!40103 SET TIME_ZONE='+00:00' */;
/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;
/*!40014 SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;
DROP TABLE IF EXISTS `acceso_camaras`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `acceso_camaras` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL,
  `camara_id` int(11) NOT NULL,
  `sentido` enum('entrada','salida') NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_acceso_camara` (`camara_id`),
  KEY `idx_acceso_camaras_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `acceso_lineas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `acceso_lineas` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL,
  `linea_id` int(11) NOT NULL,
  `direccion_entrada` tinyint(4) NOT NULL COMMENT '1 | 2: dirección de cruce que cuenta como ENTRADA',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_acceso_linea` (`linea_id`),
  KEY `idx_acceso_lineas_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `alarmas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `alarmas` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(10) unsigned NOT NULL DEFAULT 0,
  `camara_id` int(10) unsigned DEFAULT NULL COMMENT 'cámara que detectó el movimiento (NULL = alarma a nivel de local)',
  `video_id` int(10) unsigned DEFAULT NULL COMMENT 'vídeo de movimiento asociado (lo rellena el vinculador)',
  `fecha` datetime NOT NULL,
  `severidad` enum('aviso','asedio') NOT NULL DEFAULT 'aviso' COMMENT 'aviso = primer movimiento; asedio = actividad sostenida/repetición',
  `eventos` int(10) unsigned NOT NULL DEFAULT 1 COMMENT 'disparos agrupados por cooldown; al superar el umbral escala a asedio',
  `origen` enum('camara','local') NOT NULL DEFAULT 'camara',
  `mensaje` varchar(1024) DEFAULT NULL,
  `notificacion_vista` tinyint(4) NOT NULL DEFAULT 0,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_alarmas_local_fecha` (`local_id`,`fecha`),
  KEY `idx_alarmas_camara` (`camara_id`),
  KEY `idx_alarmas_video` (`video_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Alarmas de inactividad disparadas (La Almenara)';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `alarmas_telefonos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `alarmas_telefonos` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(10) unsigned NOT NULL DEFAULT 0,
  `nombre` varchar(255) DEFAULT NULL,
  `telefono` varchar(32) NOT NULL,
  `activo` tinyint(4) NOT NULL DEFAULT 1,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_alarmas_telefonos_local` (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Teléfonos de recepción de alarmas (WhatsApp futuro)';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `asignaciones_historial`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `asignaciones_historial` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `avistamiento_id` int(11) DEFAULT NULL,
  `persona_antes` int(11) DEFAULT NULL,
  `persona_despues` int(11) DEFAULT NULL,
  `fuente` enum('auto','consolidacion','qwen','humano') NOT NULL DEFAULT 'auto',
  `score` float DEFAULT NULL,
  `detalle` varchar(255) DEFAULT NULL,
  `ts` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_hist_avist` (`avistamiento_id`),
  KEY `idx_hist_personas` (`persona_antes`,`persona_despues`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `avistamiento_observaciones`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `avistamiento_observaciones` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `avistamiento_id` int(11) NOT NULL,
  `camara_id` varchar(64) NOT NULL DEFAULT '',
  `clave_obs` varchar(191) DEFAULT NULL COMMENT 'clave idempotente observación (avistamiento+pista+frame)',
  `capture_ts` datetime(3) DEFAULT NULL,
  `event_id` varchar(191) DEFAULT NULL,
  `frame_idx` int(11) DEFAULT NULL,
  `body_track_key` varchar(191) DEFAULT NULL,
  `face_x1_norm` float DEFAULT NULL,
  `face_y1_norm` float DEFAULT NULL,
  `face_x2_norm` float DEFAULT NULL,
  `face_y2_norm` float DEFAULT NULL,
  `body_x1_norm` float DEFAULT NULL,
  `body_y1_norm` float DEFAULT NULL,
  `body_x2_norm` float DEFAULT NULL,
  `body_y2_norm` float DEFAULT NULL,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_avistobs_clave` (`clave_obs`),
  KEY `idx_avistobs_avist` (`avistamiento_id`),
  KEY `idx_avistobs_track_ts` (`body_track_key`,`capture_ts`),
  KEY `idx_avistobs_cam_ts` (`camara_id`,`capture_ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `avistamientos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `avistamientos` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL DEFAULT 1,
  `camara_id` varchar(64) NOT NULL DEFAULT '',
  `clave` varchar(191) NOT NULL,
  `event_id` varchar(191) DEFAULT NULL,
  `track_key` varchar(191) DEFAULT NULL,
  `ts_ini` datetime(3) DEFAULT NULL,
  `ts_fin` datetime(3) DEFAULT NULL,
  `n_frames` int(11) NOT NULL DEFAULT 0,
  `n_caras` int(11) NOT NULL DEFAULT 0,
  `mejor_lado_px` float DEFAULT NULL,
  `mejor_nitidez` float DEFAULT NULL,
  `mejor_faceness` float DEFAULT NULL,
  `pose_mejor` varchar(16) DEFAULT NULL,
  `calidad` float DEFAULT NULL,
  `estado` enum('asignado','tentativo','sin_rostro') NOT NULL DEFAULT 'asignado',
  `persona_id` int(11) DEFAULT NULL,
  `confianza` float DEFAULT NULL,
  `metodo` varchar(32) DEFAULT NULL,
  `segunda_persona_id` int(11) DEFAULT NULL,
  `segundo_score` float DEFAULT NULL,
  `embedding_ref` varchar(255) DEFAULT NULL,
  `decidido_en` datetime(3) DEFAULT NULL,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_avist_clave` (`clave`),
  KEY `idx_avist_persona` (`persona_id`),
  KEY `idx_avist_cam_ts` (`camara_id`,`ts_ini`),
  KEY `idx_avist_estado` (`estado`),
  KEY `idx_avist_local_ts` (`local_id`,`ts_ini`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `calibraciones`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `calibraciones` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL DEFAULT 0,
  `camara_id` int(11) NOT NULL DEFAULT 0,
  `ambito` varchar(16) NOT NULL DEFAULT 'camara',
  `parametro` varchar(64) NOT NULL,
  `antes` varchar(255) DEFAULT NULL,
  `despues` varchar(255) DEFAULT NULL,
  `aplicado` tinyint(1) NOT NULL DEFAULT 1,
  `fecha` timestamp NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_calib_camara` (`camara_id`,`parametro`),
  KEY `idx_calib_fecha` (`fecha`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `camaras`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `camaras` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `local_id` int(11) DEFAULT 0,
  `descripcion` varchar(1024) DEFAULT NULL,
  `directorio` varchar(255) DEFAULT NULL,
  `url_conexion` varchar(255) DEFAULT NULL,
  `sistema` int(11) DEFAULT 0,
  `x` int(11) DEFAULT 0,
  `y` int(11) DEFAULT 0,
  `puerta` int(11) DEFAULT 0,
  `salida` int(11) DEFAULT 0,
  `encendida` int(11) DEFAULT 0,
  `ipcamlive_alias` varchar(255) DEFAULT NULL,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `segundos_analizar` int(11) DEFAULT 2,
  `porcentaje_mov` int(11) DEFAULT 35,
  `dontCare` int(11) DEFAULT 120,
  `fps` int(11) DEFAULT 15,
  `maximo_videos` int(11) DEFAULT 60,
  `redimesionframe` int(11) DEFAULT 60,
  `sensibilidad` int(11) DEFAULT 1,
  `url_desdeserver` varchar(255) DEFAULT NULL,
  `orden` int(11) NOT NULL DEFAULT 0 COMMENT 'posición en la rejilla de El Ojo en Vivo (arrastrar y soltar)',
  `colocada` tinyint(4) NOT NULL DEFAULT 0 COMMENT '1 si la cámara ya se ha arrastrado al plano en El Yunque',
  `alarma_heredar` tinyint(4) NOT NULL DEFAULT 1 COMMENT '1 = hereda el horario de inactividad del local, 0 = horario propio',
  `alarma_hora_inicio` time DEFAULT NULL COMMENT 'inicio de inactividad propio (solo si alarma_heredar=0)',
  `alarma_hora_fin` time DEFAULT NULL COMMENT 'fin de inactividad propio (solo si alarma_heredar=0)',
  `alarma_24h` tinyint(4) NOT NULL DEFAULT 0 COMMENT '1 = actividad 24h: esta cámara nunca alarma',
  `threshold` int(11) DEFAULT NULL,
  `blur` int(11) DEFAULT NULL,
  `dilate` int(11) DEFAULT NULL,
  `seg_antes` int(11) DEFAULT NULL,
  `seg_despues` int(11) DEFAULT NULL,
  `calib` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT 'overrides de reconocimiento por cámara (docs/specs/31)' CHECK (json_valid(`calib`)),
  PRIMARY KEY (`id`),
  KEY `idx_camaras_local_orden` (`local_id`,`orden`)
) ENGINE=InnoDB AUTO_INCREMENT=41 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `cruce_asignaciones_historial`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `cruce_asignaciones_historial` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `cruce_id` int(11) NOT NULL,
  `avistamiento_antes` int(11) DEFAULT NULL,
  `avistamiento_despues` int(11) DEFAULT NULL,
  `persona_antes` int(11) DEFAULT NULL,
  `persona_despues` int(11) DEFAULT NULL,
  `estado_antes` varchar(32) DEFAULT NULL,
  `estado_despues` varchar(32) DEFAULT NULL,
  `origen` enum('auto','reconciliacion','manual','migracion') NOT NULL DEFAULT 'auto',
  `actor` varchar(64) DEFAULT NULL,
  `motivo` varchar(255) DEFAULT NULL,
  `ts` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_crucehist_cruce` (`cruce_id`),
  KEY `idx_crucehist_personas` (`persona_antes`,`persona_despues`)
) ENGINE=InnoDB AUTO_INCREMENT=39 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `cruces_lineas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `cruces_lineas` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `linea_id` int(11) DEFAULT 0,
  `video_id` int(10) unsigned DEFAULT NULL COMMENT 'vídeo de movimiento (tabla videos) donde se detectó el cruce',
  `persona_id` int(10) unsigned DEFAULT NULL COMMENT 'persona a la que se atribuye el cruce (estancia del mismo vídeo que cubre la fecha)',
  `fecha` timestamp NULL DEFAULT current_timestamp(),
  `direccion` int(11) DEFAULT 0,
  `x_cruce` int(11) DEFAULT 0,
  `y_cruce` int(11) DEFAULT 0,
  `identificador` varchar(255) DEFAULT NULL,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `avistamiento_id` int(11) DEFAULT NULL COMMENT 'avistamiento (pase) asociado al cruce',
  `capture_ts` datetime(3) DEFAULT NULL COMMENT 'instante exacto del cruce',
  `event_id` varchar(191) DEFAULT NULL,
  `frame_idx` int(11) DEFAULT NULL,
  `body_track_key` varchar(191) DEFAULT NULL,
  `body_x1_norm` float DEFAULT NULL,
  `body_y1_norm` float DEFAULT NULL,
  `body_x2_norm` float DEFAULT NULL,
  `body_y2_norm` float DEFAULT NULL,
  `estado_asociacion` enum('pendiente','identificado_auto','no_identificado','ambiguo','identificado_manual','no_identificado_manual','legacy_sin_verificar') NOT NULL DEFAULT 'pendiente',
  `metodo_asociacion` enum('body_track','espacio_temporal','manual','legacy_temporal') DEFAULT NULL,
  `confianza_asociacion` float DEFAULT NULL,
  `motivo_asociacion` varchar(255) DEFAULT NULL,
  `asociacion_bloqueada` tinyint(1) NOT NULL DEFAULT 0 COMMENT '1 = decisión manual; no la sobrescribe la reconciliación',
  `asociado_en` datetime(3) DEFAULT NULL,
  `notificacion_vista` tinyint(4) NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  KEY `idx_cruces_video` (`video_id`),
  KEY `idx_cruces_persona` (`persona_id`),
  KEY `idx_cruces_fecha` (`fecha`),
  KEY `idx_cruces_avist` (`avistamiento_id`),
  KEY `idx_cruces_estado_asoc` (`estado_asociacion`),
  KEY `idx_cruces_track` (`body_track_key`)
) ENGINE=InnoDB AUTO_INCREMENT=39 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `dispositivos_autologin`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `dispositivos_autologin` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `token_hash` char(64) NOT NULL COMMENT 'sha256 del token aleatorio del dispositivo',
  `ip` varchar(45) NOT NULL COMMENT 'IP desde la que se matriculó el dispositivo',
  `local_id` int(10) unsigned NOT NULL DEFAULT 1,
  `admin` tinyint(1) NOT NULL DEFAULT 1,
  `activo` tinyint(1) NOT NULL DEFAULT 1,
  `creado_en` datetime NOT NULL,
  `ultimo_uso` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=10 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='Matrícula única de auto-login por dispositivo';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `estancias`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `estancias` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `persona_id` int(11) DEFAULT 0,
  `camara_id` int(11) DEFAULT 0,
  `video_id` int(10) unsigned DEFAULT NULL COMMENT 'vídeo de movimiento (tabla videos) del que derivan las fotos de esta estancia',
  `fecha_ini` timestamp NULL DEFAULT current_timestamp(),
  `fecha_fin` timestamp NULL DEFAULT current_timestamp(),
  `notificacion_vista` int(11) DEFAULT 0,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `avistamiento_id` int(11) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_estancias_video` (`video_id`),
  KEY `idx_estancias_fecha_ini` (`fecha_ini`),
  KEY `idx_estancias_camara` (`camara_id`),
  KEY `idx_estancias_persona` (`persona_id`),
  KEY `idx_estancias_cam_fecha` (`camara_id`,`fecha_fin`)
) ENGINE=InnoDB AUTO_INCREMENT=900 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `fichajes`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `fichajes` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(10) unsigned NOT NULL DEFAULT 0,
  `persona_id` int(10) unsigned NOT NULL DEFAULT 0,
  `fecha` date NOT NULL,
  `bloque` tinyint(3) unsigned NOT NULL DEFAULT 1 COMMENT '1 = mañana, 2 = tarde (solo si jornada partida)',
  `entrada_estancia_id` int(10) unsigned DEFAULT NULL,
  `entrada_hora` datetime DEFAULT NULL,
  `entrada_camara_id` int(10) unsigned DEFAULT NULL,
  `salida_estancia_id` int(10) unsigned DEFAULT NULL,
  `salida_hora` datetime DEFAULT NULL,
  `salida_camara_id` int(10) unsigned DEFAULT NULL,
  `estado` enum('provisional','conciliado') NOT NULL DEFAULT 'provisional',
  `creado` timestamp NOT NULL DEFAULT current_timestamp(),
  `actualizado` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `entrada_cruce_id` int(10) unsigned DEFAULT NULL,
  `salida_cruce_id` int(10) unsigned DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_persona_dia_bloque` (`persona_id`,`fecha`,`bloque`),
  KEY `idx_fichajes_local_fecha` (`local_id`,`fecha`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Fichajes conciliados por trabajador, día y bloque';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `foto_audit_events`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `foto_audit_events` (
  `id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,
  `foto_id` int(11) NOT NULL,
  `event_key` varchar(160) NOT NULL,
  `event_type` varchar(32) NOT NULL,
  `camera_id` varchar(64) NOT NULL,
  `from_person_code` varchar(255) DEFAULT NULL,
  `to_person_code` varchar(255) DEFAULT NULL,
  `event_at` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_foto_audit_event_key` (`event_key`),
  KEY `idx_foto_audit_events_foto` (`foto_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
/*!50003 SET @saved_cs_client      = @@character_set_client */ ;
/*!50003 SET @saved_cs_results     = @@character_set_results */ ;
/*!50003 SET @saved_col_connection = @@collation_connection */ ;
/*!50003 SET character_set_client  = utf8mb4 */ ;
/*!50003 SET character_set_results = utf8mb4 */ ;
/*!50003 SET collation_connection  = utf8mb4_general_ci */ ;
/*!50003 SET @saved_sql_mode       = @@sql_mode */ ;
/*!50003 SET sql_mode              = 'ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION' */ ;
DELIMITER ;;
/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER `foto_audit_events_no_mutation` BEFORE UPDATE ON `foto_audit_events` FOR EACH ROW BEGIN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'foto_audit_events is append-only'; END */;;
DELIMITER ;
/*!50003 SET sql_mode              = @saved_sql_mode */ ;
/*!50003 SET character_set_client  = @saved_cs_client */ ;
/*!50003 SET character_set_results = @saved_cs_results */ ;
/*!50003 SET collation_connection  = @saved_col_connection */ ;
/*!50003 SET @saved_cs_client      = @@character_set_client */ ;
/*!50003 SET @saved_cs_results     = @@character_set_results */ ;
/*!50003 SET @saved_col_connection = @@collation_connection */ ;
/*!50003 SET character_set_client  = utf8mb4 */ ;
/*!50003 SET character_set_results = utf8mb4 */ ;
/*!50003 SET collation_connection  = utf8mb4_general_ci */ ;
/*!50003 SET @saved_sql_mode       = @@sql_mode */ ;
/*!50003 SET sql_mode              = 'ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION' */ ;
DELIMITER ;;
/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER `foto_audit_events_no_delete` BEFORE DELETE ON `foto_audit_events` FOR EACH ROW BEGIN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'foto_audit_events is append-only'; END */;;
DELIMITER ;
/*!50003 SET sql_mode              = @saved_sql_mode */ ;
/*!50003 SET character_set_client  = @saved_cs_client */ ;
/*!50003 SET character_set_results = @saved_cs_results */ ;
/*!50003 SET collation_connection  = @saved_col_connection */ ;
DROP TABLE IF EXISTS `foto_audits`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `foto_audits` (
  `id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,
  `foto_id` int(11) DEFAULT NULL,
  `correlation_id` varchar(255) NOT NULL,
  `schema_version` varchar(32) NOT NULL,
  `local_id` varchar(64) NOT NULL,
  `camera_id` varchar(64) NOT NULL,
  `classification` varchar(16) NOT NULL,
  `classification_phase` varchar(16) NOT NULL DEFAULT 'initial',
  `person_code` varchar(255) DEFAULT NULL,
  `layers_json` text NOT NULL,
  `attributes_json` text DEFAULT NULL,
  `classified_at` double NOT NULL,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_foto_audit_correlation` (`correlation_id`),
  KEY `idx_foto_audit_foto` (`foto_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1226 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
/*!50003 SET @saved_cs_client      = @@character_set_client */ ;
/*!50003 SET @saved_cs_results     = @@character_set_results */ ;
/*!50003 SET @saved_col_connection = @@collation_connection */ ;
/*!50003 SET character_set_client  = utf8mb4 */ ;
/*!50003 SET character_set_results = utf8mb4 */ ;
/*!50003 SET collation_connection  = utf8mb4_general_ci */ ;
/*!50003 SET @saved_sql_mode       = @@sql_mode */ ;
/*!50003 SET sql_mode              = 'ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION' */ ;
DELIMITER ;;
/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER `foto_audits_no_mutation` BEFORE UPDATE ON `foto_audits` FOR EACH ROW BEGIN
  IF NOT (OLD.foto_id IS NULL AND NEW.foto_id IS NOT NULL
    AND OLD.correlation_id = NEW.correlation_id AND OLD.schema_version = NEW.schema_version
    AND OLD.local_id = NEW.local_id AND OLD.camera_id = NEW.camera_id
    AND OLD.classification = NEW.classification AND OLD.classification_phase = NEW.classification_phase
    AND (OLD.person_code <=> NEW.person_code) AND OLD.layers_json = NEW.layers_json
    AND (OLD.attributes_json <=> NEW.attributes_json) AND OLD.classified_at = NEW.classified_at) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'foto_audits is append-only';
  END IF;
END */;;
DELIMITER ;
/*!50003 SET sql_mode              = @saved_sql_mode */ ;
/*!50003 SET character_set_client  = @saved_cs_client */ ;
/*!50003 SET character_set_results = @saved_cs_results */ ;
/*!50003 SET collation_connection  = @saved_col_connection */ ;
/*!50003 SET @saved_cs_client      = @@character_set_client */ ;
/*!50003 SET @saved_cs_results     = @@character_set_results */ ;
/*!50003 SET @saved_col_connection = @@collation_connection */ ;
/*!50003 SET character_set_client  = utf8mb4 */ ;
/*!50003 SET character_set_results = utf8mb4 */ ;
/*!50003 SET collation_connection  = utf8mb4_general_ci */ ;
/*!50003 SET @saved_sql_mode       = @@sql_mode */ ;
/*!50003 SET sql_mode              = 'ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION' */ ;
DELIMITER ;;
/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER `foto_audits_no_delete` BEFORE DELETE ON `foto_audits` FOR EACH ROW BEGIN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'foto_audits is append-only'; END */;;
DELIMITER ;
/*!50003 SET sql_mode              = @saved_sql_mode */ ;
/*!50003 SET character_set_client  = @saved_cs_client */ ;
/*!50003 SET character_set_results = @saved_cs_results */ ;
/*!50003 SET collation_connection  = @saved_col_connection */ ;
DROP TABLE IF EXISTS `fotos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `fotos` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `estancia_id` int(11) DEFAULT 0,
  `nombre_real_antesconversion` varchar(255) DEFAULT NULL,
  `identificador_unico` varchar(255) DEFAULT NULL,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `generada_hq` tinyint(1) NOT NULL DEFAULT 0,
  `original_width` int(10) unsigned DEFAULT NULL,
  `original_height` int(10) unsigned DEFAULT NULL,
  `processed_width` int(10) unsigned DEFAULT NULL,
  `processed_height` int(10) unsigned DEFAULT NULL,
  `original_face_width` int(10) unsigned DEFAULT NULL,
  `original_face_height` int(10) unsigned DEFAULT NULL,
  `original_sharpness` decimal(12,3) DEFAULT NULL,
  `quality_label` varchar(16) DEFAULT NULL,
  `sr_applied` tinyint(1) NOT NULL DEFAULT 0,
  `display_upscaled` tinyint(1) NOT NULL DEFAULT 0,
  `avistamiento_id` int(11) DEFAULT NULL,
  `es_portada` tinyint(1) NOT NULL DEFAULT 0,
  `captured_at` datetime(3) DEFAULT NULL COMMENT 'instante real de captura/detección de la cara (no es created)',
  PRIMARY KEY (`id`),
  KEY `idx_fotos_estancia` (`estancia_id`),
  KEY `idx_fotos_nombre` (`nombre_real_antesconversion`(191)),
  KEY `idx_fotos_avist` (`avistamiento_id`),
  KEY `idx_fotos_estancia_captured` (`estancia_id`,`captured_at`)
) ENGINE=InnoDB AUTO_INCREMENT=1226 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `lineas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `lineas` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `camara_id` int(11) DEFAULT 0,
  `nombre` varchar(255) DEFAULT NULL,
  `x1` float DEFAULT 0,
  `y1` float DEFAULT 0,
  `x2` float DEFAULT 0,
  `y2` float DEFAULT 0,
  `eliminada` int(11) DEFAULT 0,
  `created` timestamp NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=36 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `lineas_plano`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `lineas_plano` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `camara_id` int(11) NOT NULL DEFAULT 0 COMMENT 'cámara a la que se asigna la línea (solo identificativa)',
  `linea_id` int(10) unsigned DEFAULT NULL COMMENT 'FK a lineas: la misma línea representada en la foto de cámara',
  `nombre` varchar(255) DEFAULT NULL,
  `x1` int(11) NOT NULL DEFAULT 0,
  `y1` int(11) NOT NULL DEFAULT 0,
  `x2` int(11) NOT NULL DEFAULT 0,
  `y2` int(11) NOT NULL DEFAULT 0,
  `eliminada` tinyint(4) NOT NULL DEFAULT 0,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_lineas_plano_linea` (`linea_id`),
  KEY `idx_lineas_plano_camara` (`camara_id`)
) ENGINE=InnoDB AUTO_INCREMENT=28 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Líneas dibujadas sobre el plano del local';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `locales`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `locales` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `nombre` varchar(255) DEFAULT NULL,
  `url_logo` varchar(255) DEFAULT NULL,
  `aforo_max` int(11) DEFAULT NULL,
  `aforo_actual` int(11) DEFAULT 0,
  `usuario` varchar(255) DEFAULT NULL,
  `passw` varchar(255) DEFAULT NULL,
  `directorio` varchar(255) DEFAULT NULL,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `jornada_partida` tinyint(4) NOT NULL DEFAULT 0 COMMENT '0 = jornada continua, 1 = jornada partida (2 bloques)',
  `hora_entrada1` time DEFAULT NULL COMMENT 'hora habitual de entrada (bloque 1)',
  `hora_salida1` time DEFAULT NULL COMMENT 'hora habitual de salida (bloque 1)',
  `hora_entrada2` time DEFAULT NULL COMMENT 'hora habitual de entrada (bloque 2, jornada partida)',
  `hora_salida2` time DEFAULT NULL COMMENT 'hora habitual de salida (bloque 2, jornada partida)',
  `margen_fichaje_min` int(11) NOT NULL DEFAULT 30 COMMENT 'margen en minutos para las ventanas de horario',
  `plano_activo` enum('subida','dibujo') NOT NULL DEFAULT 'subida' COMMENT 'plano usado como fondo: subida (imagen) o dibujo (croquis)',
  `alarma_activa` tinyint(4) NOT NULL DEFAULT 0 COMMENT 'interruptor maestro del sistema de alarmas del local',
  `alarma_hora_inicio` time DEFAULT NULL COMMENT 'inicio de la ventana de inactividad (cruce de medianoche permitido)',
  `alarma_hora_fin` time DEFAULT NULL COMMENT 'fin de la ventana de inactividad',
  `alarma_24h` tinyint(4) NOT NULL DEFAULT 0 COMMENT '1 = actividad 24h: el local nunca alarma',
  `alarma_margen_min` int(11) NOT NULL DEFAULT 0 COMMENT 'minutos de gracia tras el inicio de la inactividad (último en salir)',
  `alarma_boost_hasta` datetime DEFAULT NULL COMMENT 'hasta cuándo las cámaras del local graban en continuo (modo asedio)',
  `modo_acceso` enum('camaras','lineas') NOT NULL DEFAULT 'camaras' COMMENT 'cómo se detectan entradas/salidas',
  `acceso_recalc_pendiente` tinyint(4) NOT NULL DEFAULT 0 COMMENT '1 = el conciliador debe regenerar fichajes',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=4 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `nodos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `nodos` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `camara_id1` int(11) DEFAULT 0,
  `camara_id2` int(11) DEFAULT 0,
  `x` int(11) DEFAULT 0,
  `y` int(11) DEFAULT 0,
  `orden` int(11) DEFAULT 0,
  `camino` tinyint(4) NOT NULL DEFAULT 0 COMMENT 'camino entre el par de cámaras: 0=principal, 1..N=alternativos',
  `created` timestamp NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=9 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `personas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `personas` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `local_id` varchar(255) DEFAULT NULL,
  `nombre` varchar(1024) DEFAULT '',
  `cod_interno` varchar(255) DEFAULT NULL,
  `trabajador` int(11) DEFAULT 0,
  `created` timestamp NULL DEFAULT current_timestamp(),
  `estado` enum('tentativa','confirmada','fusionada') NOT NULL DEFAULT 'confirmada',
  `fusionada_en` int(11) DEFAULT NULL,
  `posible_duplicado_de` int(11) DEFAULT NULL,
  `confirmada_en` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_personas_estado` (`estado`)
) ENGINE=InnoDB AUTO_INCREMENT=83 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `personas_avatar`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `personas_avatar` (
  `persona_id` int(11) NOT NULL,
  `foto_id` int(11) NOT NULL DEFAULT 0,
  `png` varchar(255) NOT NULL DEFAULT '',
  `updated` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`persona_id`),
  KEY `idx_avatar_foto` (`foto_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Avatar recortado (cabeza transparente) por persona';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `plano3d_ajustes`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `plano3d_ajustes` (
  `local_id` int(11) NOT NULL,
  `autocalib_modo` varchar(16) NOT NULL DEFAULT 'revisar' COMMENT 'revisar | auto | avisar',
  `umbrales` text DEFAULT NULL COMMENT 'JSON con umbrales de auto-aplicación',
  `updated` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`local_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Ajustes del plano 3D por local';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `plano3d_autocalib`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `plano3d_autocalib` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL DEFAULT 0,
  `camara_id` int(11) NOT NULL,
  `planta_id` int(11) NOT NULL DEFAULT 0,
  `estado` varchar(16) NOT NULL DEFAULT 'borrador' COMMENT 'borrador | aplicada | descartada | revertida | auto | error',
  `pose` text DEFAULT NULL COMMENT 'pose propuesta (JSON: x,z,alto,rumbo,pitch,roll,fov,aspecto)',
  `lente` varchar(16) NOT NULL DEFAULT 'rectilinea',
  `k1` double NOT NULL DEFAULT 0,
  `k2` double NOT NULL DEFAULT 0,
  `residuo_px` double NOT NULL DEFAULT 0,
  `cobertura` double NOT NULL DEFAULT 0,
  `ambiguedad` double NOT NULL DEFAULT 0,
  `confianza` double NOT NULL DEFAULT 0,
  `maqueta_hash` varchar(64) NOT NULL DEFAULT '',
  `imagenes` text DEFAULT NULL COMMENT 'JSON {actual, propuesta} rutas runtime',
  `pose_anterior` text DEFAULT NULL COMMENT 'JSON de la calibración previa (para revertir)',
  `lineas_antes` text DEFAULT NULL COMMENT 'JSON de plano3d_lineas antes de aplicar',
  `lineas_despues` text DEFAULT NULL COMMENT 'JSON de plano3d_lineas tras aplicar',
  `mensaje` varchar(255) NOT NULL DEFAULT '',
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  `decidida_en` timestamp NULL DEFAULT NULL,
  `decidida_por` varchar(64) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  KEY `idx_p3d_auto_local` (`local_id`,`estado`),
  KEY `idx_p3d_auto_camara` (`camara_id`)
) ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Borradores y auditoría de la autoubicación de cámaras del plano 3D';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `plano3d_camara_calib`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `plano3d_camara_calib` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `camara_id` int(11) NOT NULL,
  `local_id` int(11) NOT NULL DEFAULT 0,
  `planta_id` int(11) NOT NULL DEFAULT 0,
  `pitch` double NOT NULL DEFAULT 0 COMMENT 'inclinación vertical (grados; positivo = mira hacia abajo)',
  `fov_h` double NOT NULL DEFAULT 68 COMMENT 'FOV horizontal (grados)',
  `fov_v` double NOT NULL DEFAULT 43 COMMENT 'FOV vertical (grados)',
  `roll` double NOT NULL DEFAULT 0,
  `cam_x` double NOT NULL DEFAULT 0 COMMENT 'posición de la cámara en la maqueta (m)',
  `cam_z` double NOT NULL DEFAULT 0,
  `cam_alto` double NOT NULL DEFAULT 2.4,
  `cam_rumbo` double NOT NULL DEFAULT 0,
  `maqueta_hash` varchar(64) NOT NULL DEFAULT '' COMMENT 'huella de la maqueta con la que se calculó; si cambia, baja la confianza',
  `confianza` double NOT NULL DEFAULT 0,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  `updated` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `homografia` text DEFAULT NULL COMMENT 'homografía suelo->imagen (JSON, 9 valores)',
  `algoritmo_version` int(11) NOT NULL DEFAULT 0 COMMENT 'versión del algoritmo de calibración',
  `lente` varchar(16) NOT NULL DEFAULT 'rectilinea' COMMENT 'modelo de lente (rectilinea|gran_angular|ojo_de_pez|equisolida)',
  `k1` double NOT NULL DEFAULT 0 COMMENT 'distorsión radial k1 (gran angular)',
  `k2` double NOT NULL DEFAULT 0 COMMENT 'distorsión radial k2 (gran angular)',
  `aspecto` double NOT NULL DEFAULT 0 COMMENT 'ancho/alto real del fotograma',
  `residuo_px` double NOT NULL DEFAULT 0 COMMENT 'error medio del ajuste (px)',
  `cobertura` double NOT NULL DEFAULT 0 COMMENT 'fracción de borde sintético con soporte real (0..1)',
  `metodo` varchar(16) NOT NULL DEFAULT '' COMMENT 'manual|plano2d|auto|homografia',
  `pose_auto` tinyint(1) NOT NULL DEFAULT 0 COMMENT '1 si la pose viene de la autocalibración',
  `autocalib_en` timestamp NULL DEFAULT NULL COMMENT 'última autoubicación aplicada',
  `puntos` text DEFAULT NULL COMMENT 'pares imagen<->mundo de la calibración manual (JSON)',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_plano3d_calib_camara` (`camara_id`),
  KEY `idx_plano3d_calib_local` (`local_id`)
) ENGINE=InnoDB AUTO_INCREMENT=5 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Calibración óptica por cámara para el plano 3D';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `plano3d_lineas`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `plano3d_lineas` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `linea_id` int(11) NOT NULL,
  `camara_id` int(11) NOT NULL DEFAULT 0,
  `local_id` int(11) NOT NULL DEFAULT 0,
  `planta_id` int(11) NOT NULL DEFAULT 0,
  `ax` double NOT NULL DEFAULT 0 COMMENT 'extremo A (x, m)',
  `az` double NOT NULL DEFAULT 0 COMMENT 'extremo A (z, m)',
  `bx` double NOT NULL DEFAULT 0 COMMENT 'extremo B (x, m)',
  `bz` double NOT NULL DEFAULT 0 COMMENT 'extremo B (z, m)',
  `cota` double NOT NULL DEFAULT 0 COMMENT 'altura del suelo de la planta (m)',
  `alto` double NOT NULL DEFAULT 2 COMMENT 'altura de la cortina vertical (m)',
  `confianza` double NOT NULL DEFAULT 0,
  `estado` varchar(16) NOT NULL DEFAULT 'pendiente' COMMENT 'verificada | sin_verificar | pendiente | deriva',
  `origen` varchar(16) NOT NULL DEFAULT 'auto' COMMENT 'auto | plano2d | manual',
  `verificada_en` timestamp NULL DEFAULT NULL,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  `updated` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `puntos` text DEFAULT NULL COMMENT 'polilínea [[x,z],...] sobre superficie transitable (JSON)',
  `algoritmo_version` int(11) NOT NULL DEFAULT 0 COMMENT 'versión del algoritmo de geometría',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_plano3d_linea` (`linea_id`),
  KEY `idx_plano3d_linea_camara` (`camara_id`),
  KEY `idx_plano3d_linea_local` (`local_id`)
) ENGINE=InnoDB AUTO_INCREMENT=5 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Posición 3D de las líneas de vigilancia sobre la maqueta';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `restricciones_identidad`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `restricciones_identidad` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL DEFAULT 1,
  `tipo` enum('nunca_unir','siempre_unir') NOT NULL,
  `a_tipo` enum('persona','avistamiento') NOT NULL,
  `a_id` int(11) NOT NULL,
  `b_tipo` enum('persona','avistamiento') NOT NULL,
  `b_id` int(11) NOT NULL,
  `origen` enum('coocurrencia','pista','continuidad','topologia','qwen','humano') NOT NULL DEFAULT 'coocurrencia',
  `fuerza` enum('dura','debil') NOT NULL DEFAULT 'dura',
  `ts` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_restr_par` (`local_id`,`tipo`,`a_tipo`,`a_id`,`b_tipo`,`b_id`),
  KEY `idx_restr_a` (`a_tipo`,`a_id`),
  KEY `idx_restr_b` (`b_tipo`,`b_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `senderos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `senderos` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(11) NOT NULL DEFAULT 0,
  `origen_tipo` enum('camara','linea_plano') NOT NULL,
  `origen_id` int(11) NOT NULL,
  `destino_tipo` enum('camara','linea_plano') NOT NULL,
  `destino_id` int(11) NOT NULL,
  `estilo` enum('recto','ortogonal','curvo') NOT NULL DEFAULT 'recto',
  `nombre` varchar(255) DEFAULT NULL,
  `created` timestamp NOT NULL DEFAULT current_timestamp(),
  `origen` varchar(16) NOT NULL DEFAULT 'manual' COMMENT 'manual | migrado_2d | manual_3d',
  `lote_migracion` varchar(40) DEFAULT NULL COMMENT 'Identificador del lote de migración (para poder borrarlo)',
  `longitud_m` decimal(10,3) DEFAULT NULL COMMENT 'Longitud de la polilínea en metros',
  `planta_ini` int(11) DEFAULT NULL,
  `planta_fin` int(11) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_senderos_local` (`local_id`),
  KEY `idx_senderos_lote` (`lote_migracion`)
) ENGINE=InnoDB AUTO_INCREMENT=2 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Aristas del grafo de senderos (nodos = cámaras sin líneas o líneas de plano)';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `senderos_puntos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `senderos_puntos` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `sendero_id` int(10) unsigned NOT NULL,
  `x` int(11) NOT NULL,
  `y` int(11) NOT NULL,
  `orden` int(11) NOT NULL DEFAULT 0,
  `x_m` decimal(10,3) DEFAULT NULL COMMENT 'X en metros (maqueta)',
  `z_m` decimal(10,3) DEFAULT NULL COMMENT 'Z en metros (maqueta)',
  `planta_id` int(11) DEFAULT NULL COMMENT 'Planta de la maqueta',
  PRIMARY KEY (`id`),
  KEY `idx_senderos_puntos_sendero` (`sendero_id`,`orden`)
) ENGINE=InnoDB AUTO_INCREMENT=3 DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci COMMENT='Puntos intermedios de cada sendero (extremos derivados de los nodos)';
/*!40101 SET character_set_client = @saved_cs_client */;
DROP TABLE IF EXISTS `v_acceso_eventos`;
/*!50001 DROP VIEW IF EXISTS `v_acceso_eventos`*/;
SET @saved_cs_client     = @@character_set_client;
SET character_set_client = utf8;
/*!50001 CREATE VIEW `v_acceso_eventos` AS SELECT
 1 AS `local_id`,
  1 AS `fuente`,
  1 AS `fuente_id`,
  1 AS `camara_id`,
  1 AS `linea_id`,
  1 AS `persona_id`,
  1 AS `instante`,
  1 AS `sentido`,
  1 AS `notificacion_vista` */;
SET character_set_client = @saved_cs_client;
DROP TABLE IF EXISTS `videos`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8 */;
CREATE TABLE `videos` (
  `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `local_id` int(10) unsigned NOT NULL DEFAULT 0,
  `camara_id` int(10) unsigned NOT NULL DEFAULT 0,
  `nombre` varchar(255) NOT NULL COMMENT 'nombre del fichero .mp4',
  `ruta` varchar(1024) NOT NULL COMMENT 'ruta relativa a la raíz (motor/videos_archivo/...)',
  `poster` varchar(1024) DEFAULT NULL COMMENT 'ruta relativa del JPG miniatura (motor/videos_archivo/...)',
  `fecha_ini` datetime NOT NULL COMMENT 'inicio del movimiento (del nombre del AVI)',
  `fecha_fin` datetime DEFAULT NULL,
  `duracion` float NOT NULL DEFAULT 0 COMMENT 'segundos',
  `peso` bigint(20) unsigned NOT NULL DEFAULT 0 COMMENT 'bytes del MP4',
  `fps` float NOT NULL DEFAULT 10,
  `ancho` int(10) unsigned NOT NULL DEFAULT 0,
  `alto` int(10) unsigned NOT NULL DEFAULT 0,
  `creado` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_videos_local_fecha` (`local_id`,`camara_id`,`fecha_ini`),
  KEY `idx_videos_fecha_ini` (`fecha_ini`),
  KEY `idx_videos_camara` (`camara_id`)
) ENGINE=InnoDB AUTO_INCREMENT=727 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='Vídeos de movimiento comprimidos (H.264)';
/*!40101 SET character_set_client = @saved_cs_client */;
/*!50001 DROP VIEW IF EXISTS `v_acceso_eventos`*/;
/*!50001 SET @saved_cs_client          = @@character_set_client */;
/*!50001 SET @saved_cs_results         = @@character_set_results */;
/*!50001 SET @saved_col_connection     = @@collation_connection */;
/*!50001 SET character_set_client      = utf8mb3 */;
/*!50001 SET character_set_results     = utf8mb3 */;
/*!50001 SET collation_connection      = utf8mb3_general_ci */;
/*!50001 CREATE ALGORITHM=UNDEFINED */
/*!50013 DEFINER=`rf_ojos`@`localhost` SQL SECURITY DEFINER */
/*!50001 VIEW `v_acceso_eventos` AS select `c`.`local_id` AS `local_id`,'estancia' AS `fuente`,`e`.`id` AS `fuente_id`,`e`.`camara_id` AS `camara_id`,NULL AS `linea_id`,nullif(`e`.`persona_id`,0) AS `persona_id`,`e`.`fecha_ini` AS `instante`,`ac`.`sentido` AS `sentido`,`e`.`notificacion_vista` AS `notificacion_vista` from (((`estancias` `e` join `camaras` `c` on(`c`.`id` = `e`.`camara_id`)) join `locales` `lo` on(`lo`.`id` = `c`.`local_id` and `lo`.`modo_acceso` = 'camaras')) join `acceso_camaras` `ac` on(`ac`.`camara_id` = `e`.`camara_id` and `ac`.`local_id` = `c`.`local_id`)) union all select `c`.`local_id` AS `local_id`,'cruce' AS `fuente`,`cl`.`id` AS `fuente_id`,`l`.`camara_id` AS `camara_id`,`cl`.`linea_id` AS `linea_id`,case when `cl`.`asociacion_bloqueada` = 1 then `cl`.`persona_id` else coalesce(`av`.`persona_id`,`cl`.`persona_id`) end AS `persona_id`,coalesce(`cl`.`capture_ts`,`cl`.`fecha`) AS `instante`,case when `cl`.`direccion` = `al`.`direccion_entrada` then 'entrada' else 'salida' end AS `sentido`,`cl`.`notificacion_vista` AS `notificacion_vista` from (((((`cruces_lineas` `cl` join `lineas` `l` on(`l`.`id` = `cl`.`linea_id`)) join `camaras` `c` on(`c`.`id` = `l`.`camara_id`)) join `locales` `lo` on(`lo`.`id` = `c`.`local_id` and `lo`.`modo_acceso` = 'lineas')) join `acceso_lineas` `al` on(`al`.`linea_id` = `cl`.`linea_id` and `al`.`local_id` = `c`.`local_id`)) left join `avistamientos` `av` on(`av`.`id` = `cl`.`avistamiento_id`)) where `cl`.`direccion` in (1,2) */;
/*!50001 SET character_set_client      = @saved_cs_client */;
/*!50001 SET character_set_results     = @saved_cs_results */;
/*!50001 SET collation_connection      = @saved_col_connection */;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
/*!40111 SET SQL_NOTES=@OLD_SQL_NOTES */;

