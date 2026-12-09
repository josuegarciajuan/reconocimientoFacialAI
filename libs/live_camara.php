<?php

/*
 * libs/live_camara.php — token de acceso al stream MJPEG en directo (rf-live).
 *
 * Lo usan la rejilla de «Cámaras en directo» (admin/pages/camaras/list.php) y
 * el plano 3D (admin/pages/config/acciones_ajax.php, a=28). El secreto viene
 * de la variable de entorno RF_LIVE_TOKEN y NUNCA se imprime: solo se usa
 * para firmar un HMAC por cámara y ventana de 5 minutos.
 */

if (!function_exists("token_live_camara")) {
    /**
     * Token HMAC de corta validez para el stream MJPEG de una cámara
     * (valida el servicio rf-live, live/mjpeg-stream.js). Cadena vacía si el
     * servidor no tiene secreto configurado.
     */
    function token_live_camara(int $camara_id): string
    {
        $secret = getenv("RF_LIVE_TOKEN");
        if ($secret === false || $secret === "") {
            return "";
        }
        $ventana = (int)floor(time() / 300);
        return hash_hmac("sha256", "live:" . $camara_id . ":" . $ventana, $secret);
    }
}
