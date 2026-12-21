# ADR-0014: Cámaras de RF y Ojos en el banco visual de `/rf/lab`

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Revisa:** al banco de pose en el navegador
(ADR-0013) en lo relativo a la fuente de imagen y al espejo.

## Contexto
El banco de las tarjetas `source="camera"` de `/rf/lab` pedía la webcam del ordenador con
`getUserMedia`. El operador quiere probar la pose con las cámaras reales del proyecto,
identificadas y agrupadas por instancia (RF · Laboral y Ojos · Personal), sin usar la webcam
local y sin exponer las URL RTSP ni sus credenciales.

El proyecto ya tiene `rf-live` (`live/mjpeg-stream.js`) con fan-out MJPEG por cámara y un
token HMAC de corta duración por cámara y ventana de 5 minutos (`libs/live_camara.php`). Las
cámaras de cada instancia viven en su propia base de datos.

## Decisión
1. Cada instancia expone un catálogo autenticado propio, con el mismo código:
   `admin/api_camaras_lab.php`. Consulta solo `camaras` reales y encendidas
   (`sistema = 0 AND encendida = 1`) y devuelve exclusivamente `id`, `name`, `instance` y
   `live_url` relativa a `RF_BASE_PATH` con `live?id=<id>&token=<hmac>`. Nunca devuelve
   `url_conexion`, RTSP, IPs ni secretos. La autenticación es la de la instancia: sesión de
   panel en RF (login propio) o `rf_gate_authenticated()` + `X-Panel-Gate` en Ojos.
2. La UI `/rf/lab` consulta en paralelo `/rf/admin/api_camaras_lab.php` y
   `/ojos/admin/api_camaras_lab.php`, agrupa las cámaras en **RF · Laboral** y
   **Ojos · Personal**, y presenta un desplegable + **Iniciar prueba**. La clave de selección
   incluye la instancia (`rf:12` u `ojos:12`); la última selección se guarda en
   `sessionStorage`, no en el servidor. Si una instancia falla (sin sesión, servidor caído),
   la otra sigue disponible y se muestra el diagnóstico de la que falla.
3. Al pulsar **Iniciar prueba** se refresca el catálogo (token vigente), se abre la URL MJPEG
   en un `<img>` del mismo origen y el bucle de captura obtiene el fotograma actual con
   `createImageBitmap` (no `drawImage(img)`, que puede quedarse en el primer fotograma del
   MJPEG) y lo copia a un canvas local; MediaPipe Pose sigue ejecutándose íntegramente en el navegador. No hay
   `getUserMedia`, no se suben ni se guardan fotogramas y no se lanza otro FFmpeg. Al detener,
   cambiar de cámara o cerrar la tarjeta se corta la fuente y se libera el stream.
4. Las cámaras del proyecto no se muestran en espejo (la imagen es la que entrega el
   proyecto); los rótulos anatómicos `IZQ`/`DER` de PER-03 se dibujan sin contra-volteo. El
   **esqueleto sintético** se mantiene como prueba sin cámara.
5. `POST /rf/lab/api/cards/<id>/attempts` acepta una referencia `camera`
   (`source`, `instance`, `id`, `name`) sin URL ni token; un intento en `mode="camera"` sin
   cámara se rechaza con `CAMERA_REQUIRED`. Los intentos con esqueleto sintético usan
   `mode="synthetic"`. La UI adjunta la cámara al intento automáticamente.
6. Excepción de política: solo para este banco visual se permite leer las cámaras de RF y
   Ojos (una por prueba, por el stream `rf-live` existente). LAB02 sigue exigiendo una cámara
   de laboratorio para su validación física y esto no cuenta como medición de latencia,
   precisión ni cobertura.

## Alternativas
* Federar ambas instancias en `rf-labui`: obligaría a guardar credenciales/SSH de las dos
  bases en el laboratorio. Descartada.
* Abrir RTSP directamente desde el laboratorio: duplicaría decodificadores y manejo de
  secretos. Descartada.
* Mantener la webcam local: no prueba las cámaras reales del proyecto. Eliminada.

## Consecuencias
* El selector solo lista cámaras encendidas; una cámara apagada no aparece.
* RF conserva su login propio: si el navegador del operador no tiene sesión en el panel RF,
  el grupo RF aparece «no disponible» y hay que iniciar sesión en `/rf` antes de recargar.
* El token MJPEG caduca por ventana de 5 min; se renueva al pulsar **Iniciar prueba**.
* No cambian `packages/josvision`, el motor facial, Apache ni los datos.
