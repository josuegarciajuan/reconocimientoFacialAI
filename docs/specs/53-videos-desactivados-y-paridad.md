# 53 — Vídeos desactivados y paridad entre instancias

Estado: **implementado** (2026-12-21). Mismo repo y mismo `main` para laboral
(`mail`) y ojos (`liveyourdre2`). Las diferencias de comportamiento observadas
no eran dos forks de código, sino modos de pipeline y copias de runtime distintas.

## Interruptor global de vídeos: `RF_VIDEOS_ENABLED=0`

Por falta de almacenamiento, **no se graban vídeos por captura en ninguna
instancia**. El interruptor es único y compartido por PHP y Python:

- `config/config.php`: `CONFIG_VIDEOS_HABILITADOS` (lee `RF_VIDEOS_ENABLED`,
  por defecto `0`) y helper `videos_habilitados()`.
- `motor/stream_runner.py`: si `RF_VIDEOS_ENABLED=0` no se instancia
  `ClipWriter`; no se crea `motor/stream_clips/` ni se codifica ningún clip.
- `detector.php` (pipeline clásico, ojos): con el interruptor apagado no lanza
  `archiva_video.py`; el clip se analiza y `procesa_video.py` lo borra al
  terminar, sin copia en `motor/videos_archivo` ni fila nueva en `videos`.
- Panel: con el interruptor apagado se ocultan la sección “Vídeos de
  movimiento” de la ficha de persona, la métrica de vídeos, la columna/acción
  de vídeo en Accesos/Líneas/Alarmas, los botones de vídeo de Rutas, el listado
  de Sin clasificar y `video.php` responde 404. Los ficheros históricos no se
  borran.
- `deploy/ojos/deploy_ojos.sh` y `deploy_prod.sh` excluyen `rf-capturador` y
  `rf-detector` cuando `rf-stream` está activo en `authority`.

Reactivación futura: poner `RF_VIDEOS_ENABLED=1` en el `.env` de ambas instancias
(el `.env.example` está protegido por el hook pre-commit y no se versiona aquí).
Si se quiere que los clips de stream aparezcan en el panel,
habrá que publicarlos/enlazarlos en `videos`; hoy los clips de stream no se
publican en BD.

## `rf-stream` con fuentes HTTP/MJPEG

`motor/stream_runner.py` acepta `rtsp://`, `http://` y `https://`
(`is_supported_stream_url`) para poder leer las cámaras MJPEG del bridge
`camaraip` de ojos. `motor/core/stream_capture.py` no aplica `rtsp_transport`
a fuentes HTTP. La migración de ojos a `authority` es controlada:
shadow → authority → parar/deshabilitar productores legacy.

## Evidencia nativa y runtime de workers

El “Foto completa” de ojos mostraba el crop porque los workers de SuperServer
ejecutan `/opt/taildeck/reconocimientoFacial/motor`, una copia fuera del repo:

- `deploy/docker/sync_motor_code.sh`: sincroniza `motor/**/*.py` a los nodos.
  `deploy_all.sh` lo ejecuta si se define `RF_WORKER_NODES`.
- `deploy/docker/distribute_runtime.sh`: genera `.env.worker` desde el `.env` de
  la casa excluyendo claves de instancia (auth, marca, URLs, modo de pipeline,
  proyecto SuperServer…). Debe incluir `RF_SAVE_ORIGINAL_FRAME=1`.
- Para recuperar frames de fotos históricas de ojos:
  `php tools/backfill_frames.php --dry-run` y luego `--apply` (hacerlo antes de
  retirar los vídeos clásicos).

## Snapshot SQL de ojos

`deploy/ojos/schema.sql` se regeneró desde el esquema real (31 tablas + vista
`v_acceso_eventos`, triggers incluidos). `deploy/ojos/schema.applied.txt` lista
las migraciones incluidas en el snapshot; `init_ojos.sh` marca solo esas como
aplicadas. Las migraciones nuevas futuras las aplicará `deploy_ojos.sh`.

## Comprobación

- `motor/venv/bin/python -m pytest motor/tests/test_stream_runner.py motor/tests/test_stream_capture.py -q`
- `php -l` sobre los PHP tocados.
- Con `RF_VIDEOS_ENABLED=0`: no aparece `motor/stream_clips/` tras arrancar
  `rf-stream`; el panel no muestra secciones de vídeo.
