# 20 — Instancia personal `ojos` (multi-instancia sobre el mismo código)

Estado: **implementado** (2026-10-21). `ojos` es una segunda ejecución del mismo
sistema, no un fork. Código compartido; BD, datos, PWA y SuperServer propios.

## Topología

| Instancia | Host | URL | BD | Datos |
|---|---|---|---|---|
| Laboral | `mail` | `https://josue.ink/rf/` | `reconocimientofacial` | `mail` |
| Personal `ojos` | `liveyourdre2` | `https://josue.ink/ojos/` | `reconocimientofacial_ojos` | `liveyourdre2` |

- Un solo repo `reconocimientoFacial` y una sola rama `main`.
- `ojos` se ejecuta desde el checkout `/root/reconocimientoFacial` de
  `liveyourdre2`; no se crea un directorio copia.
- Los cambios se mergean en `main` y se despliegan a las dos instancias:
  `deploy/deploy_prod.sh` (laboral) y `deploy/ojos/deploy_ojos.sh` (personal).

## Aislamiento

- **BD**: base y usuario propios (`reconocimientofacial_ojos` / `rf_ojos`).
  Esquema limpio sin datos, generado con `mysqldump --no-data`.
- **Datos**: los directorios runtime del checkout de `liveyourdre2` se archivan
  en `/root/onx-backups/ojos-preinit-*` y se recrean vacíos. Nada se copia de
  `mail`.
- **Web**: vhost interno `127.0.0.1:8088`, pool PHP-FPM `ojos`, sesión
  `OJOSSESSID` y cookie con path `/ojos/`.
- **PWA**: manifiesto dinámico `admin/manifest.php`, iconos propios, service
  worker con cache derivada de su scope y prompt de instalación con clave
  localStorage por instancia.
- **SuperServer**: proyecto `ojos` con `home: liveyourdre2`, spool/retornos/modo
  propios; la flota es compartida, la cola no.

## Cámaras

Las 5 cámaras se registran como “IP” con URL MJPEG del bridge local:

```
http://127.0.0.1:8111/camaraip/stream?camera=<id>
```

IDs: `esp32-oficina`, `cam-oficina`, `onx-josue`, `cam-portatil`,
`esp32-josue`. La captura se queda en `liveyourdre2`; el análisis pesado se
delega a SuperServer.

## Operación

```bash
# Provisión única (root, liveyourdre2)
bash deploy/ojos/init_ojos.sh

# Despliegue de cambios
bash deploy/ojos/deploy_ojos.sh

# Las dos instancias
bash deploy/ojos/deploy_all.sh
```

Credenciales de `ojos`: `/root/onx-secrets/ojos/credentials.env` (0600).
Panel: `https://josue.ink/ojos/admin/`.

## Encender SuperServer para `ojos`

```bash
printf 'superserver\n' > /var/lib/taildeck/projects/ojos.mode
# o desde el panel de SuperServer: Proyectos -> ojos -> COMPARTIENDO
```

Para volver a local: `printf 'local\n' > /var/lib/taildeck/projects/ojos.mode`.

## Límites

- No se abren puertos públicos nuevos.
- No se reinicia `josue` ni se restauran sus backups sin autorización.
- Si en el futuro las dos instancias comparten host, hará falta separar
  `RUTA_DATOS` del árbol de código; hoy están en hosts distintos.


## Autenticación (solo ojos)

- `RF_AUTH_MODE=gate` en el `.env` de `ojos`: el único login es el **patrón
  universal** de `panel-gate` (`pg_session`). La app confía en la cabecera
  `X-Panel-Gate: 1` solo si llega desde loopback.
- `admin/login.php` no muestra usuario/contraseña: si el patrón ya está
  validado, entra directo a `index.php`; si no, el gate muestra el patrón.
- El botón de cerrar sesión limpia la sesión PHP y hace
  `POST /__gate/logout`, volviendo a `/ojos/` (pantalla de patrón).
- Laboral usa `RF_AUTH_MODE=password` por defecto y conserva su login actual.

## Modo standby del motor

`ojos` puede quedar con el motor apagado y el panel operativo, igual que
laboral. Estado objetivo:

- **Apagados y disabled**: `rf-capturador`, `rf-detector`, `rf-clasificador`,
  `rf-clasificador-serve`, `rf-panel-control`, `rf-conciliador`,
  `rf-vinculador`, `rf-alarmador`, `rf-photo`.
- **Activos**: `rf-live` (reproducción en directo) y `ollama`.
- **Timers**: solo `rf-reten-backups.timer`; los de motor
  (`rf-calibra`, `rf-vigilar-deriva`, `rf-reprocesa`) quedan parados.

Parar (root, liveyourdre2):

```bash
bash deploy/rf_power.sh off          # motor + timers + hijos escapados; no toca rf-live
systemctl disable rf-capturador rf-detector rf-clasificador rf-clasificador-serve \
  rf-panel-control rf-conciliador rf-vinculador rf-alarmador rf-photo
systemctl stop rf-reprocesa.service 2>/dev/null || true
systemctl disable --now rf-calibra.timer rf-vigilar-deriva.timer rf-reprocesa.timer
systemctl start ollama
```

Reactivar (equivale a encender desde el panel): `bash deploy/rf_power.sh on` y
`systemctl enable` de las unidades del motor.

`deploy_ojos.sh` detecta `rf-capturador` disabled+inactive (STANDBY=1) y en ese
caso **no** reinicia las unidades apagadas; solo las que siguen
`enabled`/`active` (normalmente `rf-live`). Así un despliegue no deshace el
apagado deliberado. Además, en cualquier estado (`STANDBY` o no) respeta toda
unidad `disabled`+`inactive` (mismo criterio que `deploy_prod.sh`).

## Puesta en marcha (2026-12-20)

- **Cámaras**: activas solo las que emiten por el bridge (`encendida=1`):
  `esp32-oficina` (1), `cam-oficina` (2) y `cam-portatil` (4). `onx-josue` (3)
  y `esp32-josue` (5) quedan con `encendida=0` mientras estén apagadas.
- **Motor**: pipeline clásico de clips (`rf-capturador` → `rf-detector` →
  `rf-clasificador` → `rf-clasificador-serve`) con `rf-photo`, `rf-live`,
  `rf-conciliador`, `rf-vinculador`, `rf-alarmador` y `rf-panel-control`.
  `ojos.mode=superserver`: `detector.php` lanza `pool_bridge.py` (vídeo →
  `video_faces` en la flota) y `clasificador_bridge.py` (crops → `classify`), y
  `photo_worker` delega la foto HQ. En `liveyourdre2` solo queda la captura.
- **`rf-stream` en ojos**: el runner ya admite también fuentes HTTP/HTTPS MJPEG
  (bridge `:8111`) además de `rtsp://` (spec 53). La migración de ojos al modo
  `authority` se hace de forma controlada (shadow → authority, apagando los
  productores legacy); hasta completarla, la unit puede seguir `disabled`+`inactive`.
  Para el episodio de vídeos desactivados, ver `docs/specs/53-videos-desactivados-y-paridad.md`.
- **`.env` alineado con `mail`** (claves de algoritmo y recursos; copia previa en
  `/root/onx-secrets/ojos/env.bak-*`). Se conservan solo las claves propias de
  instancia (BD, base path, proyecto SuperServer, marca, auth).
