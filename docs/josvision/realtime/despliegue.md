# Despliegue, compatibilidad y verificación (RT-12)

## 1. Principios de despliegue

- El runtime es **opcional y aislado**: no sustituye el pipeline facial, no cambia la
  captura de cámaras de producción ni activa IA en todas las cámaras.
- No se usa `motor/venv` para el runtime; los extras pesados viven en un venv propio
  (`josvision-runtime[pose-mediapipe]`) o en un entorno del operador.
- El laboratorio `rf-labui` sigue siendo una unit propia en `127.0.0.1:8790`, pero ya
  **no aloja motor**: es cliente/proxy loopback del servicio autónomo
  `rf-josvision-runtime` (`127.0.0.1:8795`).
- El runtime de laboratorio está activado en la unit
  (`Environment=JOSVISION_LABUI_REALTIME=1` en `deploy/labui/rf-labui.service`) y la UI
  apunta al servicio con `JOSVISION_RUNTIME_URL` (por defecto `http://127.0.0.1:8795`).

## 2. Unidades y rutas

| Elemento | Ruta | Notas |
|---|---|---|
| Laboratorio visual | `deploy/labui/rf-labui.service` + `deploy/labui/install.sh` | proxy cliente de leases (`JOSVISION_RUNTIME_URL`); `JOSVISION_LABUI_REALTIME=1`; `--out-root /var/lib/josvision-labui` persistente; sin motor propio |
| Runtime de laboratorio | `deploy/systemd/rf-josvision-runtime.service` + `deploy/runtime/install.sh` | `127.0.0.1:8795` (`--manager`); `CPUQuota=200%`, `MemoryMax=1G`, `TasksMax=64`, `NoNewPrivileges`, `PrivateTmp`; **propietario único** de fuente/captura/engine/transporte; `deploy_ojos.sh` lo instala/actualiza |
| Despliegue de instancias | `deploy/deploy_prod.sh` (mail) + `deploy/ojos/deploy_ojos.sh` (ojos) | `deploy_all.sh` encadena ambos; disparado por `workflow_finish` |

## 3. Activación y API de leases

```bash
# 1) Verificar sin activar (no toca systemd)
bash deploy/runtime/install.sh
# 2) Activar el runtime con venv propio y modelo autorizado
bash deploy/runtime/install.sh --enable \
     --python /root/.venvs/josvision-runtime/bin/python \
     --model labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task
```

- `install.sh` comprueba aislamiento (paquete presente, no `motor/venv`), importa el
  núcleo sin extras y, si se pasa `--python`, informa de disponibilidad/hash del
  proveedor real. `--dry-run` muestra lo que haría.
- El runtime autónomo usa `--manager`: API loopback `/v1/leases` (crear, heartbeat cada
  2 s, ticket, liberar idempotente) con TTL 6 s y gracia 5 s (`JOSVISION_LEASE_TTL_S`,
  `JOSVISION_LEASE_HEARTBEAT_S`, `JOSVISION_LEASE_GRACE_S`).
- LabUI crea/consulta/renueva/cierra leases y proxia `/rf/lab/ws` al transporte
  autorizado en loopback. Si el servicio no está disponible la UI responde
  `503 RUNTIME_UNAVAILABLE`; con `JOSVISION_LABUI_REALTIME=0` → `409 REALTIME_DISABLED`.
- Verificación desplegada: `GET http://127.0.0.1:8795/healthz|readyz|status`; una sesión
  creada desde LabUI debe aparecer en `/status` de `rf-josvision-runtime` (runtimes/leases).
- Ticket y WebSocket están ligados a la lease exacta (`channel + lease_id + runtime_id +
  ventana`). Liberar o expirar una lease cierra solo sus conexiones (`4004`) e invalida
  sus tickets de reconexión (403) aunque otra lease siga activa en el mismo channel.
  El proxy `/rf/lab/ws` exige `lease_id` + `channel` vigentes; nunca autoriza por canal
  suelto. La decisión de cerrar un runtime sin leases y su transición `closing` son
  atómicas respecto de la adquisición.

## 3.1 Prueba de estabilidad de 10 minutos por ruta desplegada

La prueba de estabilidad puede ejecutarse por la ruta desplegada (LabUI —y Apache por
`/rf/lab`— hasta el runtime autónomo real), sin usar un `SessionManager` in-process:

```bash
# Por LabUI local (127.0.0.1:8790)
python3 labs/josvision/tools/lease_stability.py --target labui \
  --base-url http://127.0.0.1:8790/rf/lab --seconds 600 \
  --out docs/josvision/evidencia/realtime/lease-stability-600s.json

# Atravesando Apache (ruta pública /rf/lab)
python3 labs/josvision/tools/lease_stability.py --target labui \
  --base-url https://josue.ink/rf/lab --seconds 600 \
  --out docs/josvision/evidencia/realtime/lease-stability-apache-600s.json

# Variante in-process solo diagnostica
python3 labs/josvision/tools/lease_stability.py --target service --seconds 600
```

Usa solo fuente sintética diagnóstica y proveedor simulado, no persiste imágenes
humanas, declara `physical=false` y comprueba al terminar ausencia de leases/runtimes
(esperando de forma acotada la gracia del runtime), frescura, reconexión e hilos/RSS.

## 4. Health check y readiness

`GET /healthz` (200: servicio vivo) y `GET /readyz` (`200/503` con motivos):

```
ready            = provider_available && source_connected && model_loaded (si mediapipe) && profile_satisfied
service_active   = true (el proceso responde)
provider_available, provider_name, provider_is_real, model_loaded, model_hash,
source_connected, source_state, profile_satisfied, profile_id, profile_version, revision
```

Se distingue servicio activo / proveedor disponible / cámara conectada / modelo cargado /
perfil satisfecho. La marca de revisión (`--revision-file`) **solo** se escribe tras
arrancar correctamente; un arranque fallido no deja marca de despliegue válido
(T-RT12-04).

## 5. Revisión realmente cargada (defecto detectado anteriormente)

Problema histórico: el workflow publicaba y `rf-labui` seguía mostrando 42 tarjetas hasta
reiniciarlo; `git` y `systemctl active` no lo detectaban.

Solución implementada:
1. `josvision_lab/versioning.py`: al **arrancar** el proceso se captura `loaded =
   {revision, fingerprint, files, pid, started_at}` (no se relee por petición).
   `/api/status` expone `env.loaded` y `env.loaded_check` (comparación con disco).
   Heurística: **obsoleto = huella del componente distinta** (que HEAD avance sin tocar el
   componente no obliga a reiniciar).
2. `labs/josvision/tools/verify_loaded_revision.py` consulta `/api/status` y **recalcula**
   contra el checkout (no confía en el `loaded_check` guardado). Códigos: 0 ok, 1 obsoleto,
   2 inaccesible, 3 sin marca.
3. `deploy/ojos/deploy_ojos.sh`: reinicia `rf-labui` si cambian `deploy/labui/`,
   `labs/josvision/`, `packages/josvision/` o `packages/josvision-runtime/`; después
   ejecuta el verificador y **aborta el despliegue (exit 5)** si el proceso sirve código
   anterior (con pista de reinicio).
4. `deploy/labui/rf-labui.service`: `PYTHONPATH` con el paquete runtime; `JOSVISION_LABUI_REALTIME=0`.

Pruebas: `tests/test_realtime_lat01.py` (`test_loaded_revision_detects_stale_process…`,
`test_verify_loaded_revision_tool_exit_codes`, `test_status_reports_loaded_revision_not_head_per_request`).

## 6. Caché de assets (T-RT12-12)

- `/rf/lab` (HTML) y las APIs se sirven con `Cache-Control: no-store`.
- `bench.js` y assets de pose se sirven con `max-age=3600` desde el mismo servidor; el
  contenido cambia con el checkout y el proceso reiniciado sirve el nuevo. No hay service
  worker ni CDN. La verificación de revisión cargada cubre el caso de proceso antiguo.

## 7. Compatibilidad con `rf-live` y el panel «En Directo»

- `/live` (MJPEG del panel) no cambia: proxy `camaraip` sin ffmpeg y fan-out ffmpeg para
  RTSP.
- `/live/latest` cambia cabeceras (`X-Frame-Skipped`, `X-Frame-Generation`,
  `X-Frame-Same`; se elimina `X-Frame-Replaced`) y evita ffmpeg en `camaraip`.
- Las aprobaciones G1 (PER-01..03) y el estado del laboratorio viven en
  `/var/lib/josvision-labui/lab-state.json`; el despliegue no los toca.

## 8. Evidencia de despliegue en esta sesión

- La publicación la ejecuta `workflow_finish` (gate) → `deploy_all.sh` →
  `deploy_prod.sh` + `deploy_ojos.sh` → `deploy/labui/install.sh` + verificación de
  revisión cargada → `deploy/smoke_v44.sh`.
- En la evidencia `rt12-deployment.json` el resultado es `NOT_RUN` hasta que el workflow
  termine; tras el despliegue, comprobar:

```bash
python3 labs/josvision/tools/verify_loaded_revision.py \
  --url http://127.0.0.1:8790/rf/lab/api/status --repo-root /root/reconocimientoFacial
```
