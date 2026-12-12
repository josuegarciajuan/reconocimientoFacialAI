# 47 — Local `viavalentia` (multi-local sobre la instancia laboral)

Estado: implementado 2026-12-12.
Ámbito: `sql/2026-12-12-local-viavalentia.sql`,
`tools/import_cerraduras_cameras.php`, `ws.php`, `motor/stream_runner.py`,
`deploy/systemd/rf-stream.service`, `deploy/systemd/rf-stream-viavalentia.service`,
`deploy/install_services.sh`, `deploy/deploy_prod.sh`.

## Qué resuelve

El sistema ya era multi-local en datos (`locales` + `local_id` en `camaras`,
alarmas, fichajes, videos, etc.) y el admin ya puede cambiar de local desde el
selector de cuenta (`admin/seleccionCuenta.php`). Faltaba dar de alta un local
nuevo, `viavalentia`, con sus cámaras, sin romper el aislamiento del motor.

Las cámaras de viavalentia son los **15 canales del NVR del hotel** ya
configurados en el proyecto `cerraduras` (`hotel_cameras`, NVR
`80.28.208.122`). La cámara `cam_Lorenzo` de cerraduras **no** entra: es una
cámara de pruebas del local, no del hotel.

## Aislamiento del motor (el punto delicado)

El pipeline de stream (`motor/stream_runner.py`) construía **una** galería de
identidades y un solo `local_id` a partir de `runtimes[0].spec.local_id`.
Con cámaras de dos locales en el mismo proceso, todas las caras de viavalentia
habrían caído en la galería del local 1 (falso merge irrecuperable).

Cambios:

- **Un proceso de captura por local.** `motor/stream_runner.py` acepta
  `--local <id>` o `--local-name <nombre>`. Filtra las cámaras por ese local
  (`load_specs_from_casa(..., local=)`) y usa ese local para galería, evidencia,
  candidatos y publicación.
- **Guardia anti-mezcla.** Si llegan cámaras de varios locales sin `--local`,
  el runner **aborta** con un error claro en vez de mezclar en silencio.
- `ws.php listado_camaras_bench <local_id>` filtra en la propia BD.
- `ws.php local_id_por_nombre <nombre>` resuelve el id por nombre: la unit del
  sistema no fija el id numérico (es dato, no código).
- `rf-stream.service` pasa `--local 1` (Oficina). Nueva unit
  `rf-stream-viavalentia.service` arranca `--local-name viavalentia`, cores 8-9
  (la de oficina queda en 2-7). Se instala **disabled**; se habilita a mano al
  poner en marcha.

## Alta del local

`sql/2026-12-12-local-viavalentia.sql`: inserta `viavalentia` en `locales` de
forma idempotente (solo si no existe). Sin `usuario`/`passw` por ahora: el
acceso es únicamente con el usuario **admin**, que ya ve los dos locales en el
selector. Cuando se decida el login propio del local se rellena `usuario` y
`passw` (hasheado como los demás).

Lo aplica `deploy_prod.sh` automáticamente (es un `sql/*.sql` nuevo).

## Alta de cámaras

`tools/import_cerraduras_cameras.php` se ejecuta **en el host de cerraduras**
(liveyourdre2), donde viven la clave `sodium` y la BD `cerraduras`:

```bash
# comprobar (no imprime URLs, solo conteos)
php tools/import_cerraduras_cameras.php --dry-run

# aplicar en producción (la URL nunca se escribe en disco)
php tools/import_cerraduras_cameras.php \
  | ssh mail 'cd /root/reconocimientoFacial && set -a; . ./.env; set +a; \
      mysql -h"${RF_DB_HOST:-localhost}" -u"$RF_DB_USER" -p"$RF_DB_PASS" \
            "${RF_DB_NAME:-reconocimientofacial}"'
```

Descifra cada URL RTSP (`sodium_crypto_secretbox_open` con
`/etc/cerraduras/hotel-camera.key`) y emite el `INSERT` para `camaras` con el
`local_id` resuelto por nombre. Idempotente: no duplica por `(local_id,
descripcion)`. **Las URLs con credenciales nunca van a git, specs ni logs.**

### Substream, no canal principal

El NVR entrega el **canal principal** como HEVC 2688×1520 @25 fps. Decodificar
15 de esos en paralelo satura la CPU y las cámaras caen en `read_timeout` /
`lectura RTSP vacía`. La herramienta fuerza por defecto **substream**
(`subtype=1`, HEVC 704×576 @25 fps), que el backend `isolated` del runner
decodifica sin problemas. Se puede cambiar con `--subtype=N`. Confirmado: 15
sesiones simultáneas de substream funcionan (15/15) y el canal principal solo
aguanta unas pocas a resolución plena.

Medido tras la puesta en marcha (mail): 15/15 cámaras en `state=streaming`,
`health.state=ok`, ~24k frames leídos y ~38 fps de procesado sumados.

## Puesta en marcha

```bash
# en mail, tras el deploy y la ingesta de cámaras
systemctl enable --now rf-stream-viavalentia.service
systemctl status rf-stream-viavalentia --no-pager -l | head
```

Nota de recursos: `mail` tiene ~58 GB de RAM; `rf-stream` (oficina) usa ~7 GB.
La segunda captura de inferencia añade otro proceso similar; a fecha de esta
spec hay margen (≈46 GB libres). La CPU queda cargada (oficina en cores 2-7 +
viavalentia en 8-9); salud `ok` en ambos, pero conviene vigilar `load average`
y afinar `--max-fps`/`buffer-fps` si aparece lag.

## Verificación

1. Panel como admin → selector → aparece `viavalentia` y cambia el contexto.
2. `camaras` del local viavalentia: 15 filas, `encendida=1`.
3. `rf-stream` sigue `active` y solo captura local 1; `rf-stream-viavalentia`
   sólo el local de viavalentia (sin mezclar galerías).
4. `systemctl status` de ambas units en verde.

## Rollback

Manual y nunca automático:

```sql
-- parar la captura del local
-- systemctl disable --now rf-stream-viavalentia.service
-- borrar cámaras y local (confirmar hostname y local_id)
DELETE FROM camaras WHERE local_id=(SELECT id FROM locales WHERE nombre='viavalentia');
DELETE FROM locales WHERE nombre='viavalentia';
```

Si en el futuro hay datos asociados (personas, fichajes, avistamientos del
local), borrarlos primero con `deploy/reset_datos.sh` acotado al local; nunca a
mano sobre tablas grandes.

## Límites

- Sin credenciales propias del local todavía: solo admin.
- `cam_Lorenzo` (172.16.51.223) sigue en `cerraduras` para pruebas y, además,
  existe como cámara "Lorenzo" del local Oficina en rf; no se toca.
