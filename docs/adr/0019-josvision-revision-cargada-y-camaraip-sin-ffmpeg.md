# ADR-0019: Revisión realmente cargada y `camaraip` sin `ffmpeg` en último fotograma

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Relacionado:** ADR-0015, `deploy/rf_deploy_marker.sh`.

## Contexto
1. En un despliegue anterior el workflow publicado no reinició `rf-labui`: el proceso
   seguía sirviendo 42 tarjetas (código viejo). `git` estaba actualizado y `systemctl`
   decía `active`. Comparar HEAD antes/después del `pull` produjo diff vacío.
2. `live/mjpeg-stream.js` lanzaba `ffmpeg` en `/live/latest` incluso para cámaras
   `camaraip` que ya entregan JPEG (reencode + filtro `fps=25`), aunque `/live` sí hacía
   proxy directo.
3. `X-Frame-Replaced` contaba todos los fotogramas producidos como descartados.

## Decisión
1. El laboratorio captura al ARRANCAR el proceso `loaded = {revision, fingerprint, files,
   pid, started_at}` (`versioning.py`) y lo publica en `/api/status` (`env.loaded`,
   `env.loaded_check`). No se relee HEAD por petición. Obsoleto = huella del componente
   distinta (avance de HEAD sin cambiar el componente no fuerza reinicio).
2. `tools/verify_loaded_revision.py` consulta el estado y recalcula contra el checkout;
   códigos 0/1/2/3.
3. `deploy/ojos/deploy_ojos.sh` reinicia `rf-labui` si cambian `deploy/labui/`,
   `labs/josvision/`, `packages/josvision/` o `packages/josvision-runtime/` y, tras el
   reinicio, **aborta el despliegue (exit 5)** si la revisión cargada está obsoleta.
4. `/live/latest` para `camaraip` lee la instantánea del bridge (`/camaraip/latest.jpg`)
   sin `ffmpeg`; expone `X-Frame-Generation`, `X-Frame-Skipped` (por consumidor),
   `X-Frame-Same`; si `after` > secuencia actual o cambia la generación responde de
   inmediato; limpia waiters al cancelar el cliente; `/status` muestra waiters/generación.
5. El runtime de laboratorio se añade al `PYTHONPATH` de `rf-labui` y queda desactivado
   por defecto (`JOSVISION_LABUI_REALTIME=0`).

## Consecuencias
- El despliegue falla de forma visible si el proceso no carga el código nuevo.
- `camaraip` no paga decodificación/recodificación; una fuente estática se marca
  `X-Frame-Same` (no se declara congelación por píxeles iguales).
- **Riesgo/finding:** las fuentes MJPEG/camaraip no aportan timestamp de captura, por lo
  que el perfil que certifica tiempo real queda en `SOURCE_TIMING_UNKNOWN` hasta que el
  bridge/emisor lo añada.
- Pruebas: `tests/test_realtime_lat01.py` (versionado), `tests/test_live_latest_endpoint.py`
  (camaraip sin ffmpeg, generación, abort).
