<?php

/*
 * libs/camaras_lab.php — catálogo mínimo de cámaras para el banco visual de
 * JosVision (/rf/lab). No contiene secretos ni devuelve URL RTSP: solo el
 * identificador, el nombre visible y la URL MJPEG relativa y firmada de
 * `rf-live` (token de corta duración emitido por libs/live_camara.php).
 */

if (!function_exists("rf_camaras_lab_utf8")) {
    /** Normaliza a UTF-8 el texto de la BD (la conexión PDO usa latin1). */
    function rf_camaras_lab_utf8(string $texto): string
    {
        if ($texto === "" || mb_check_encoding($texto, "UTF-8")) {
            return $texto;
        }
        return mb_convert_encoding($texto, "UTF-8", "ISO-8859-1");
    }
}

if (!function_exists("rf_camaras_lab_live_url")) {
    /** URL relativa de `rf-live` para una cámara (con token HMAC si existe). */
    function rf_camaras_lab_live_url(string $base_path, string $camera_id, string $token = ""): string
    {
        $base = "/" . trim($base_path, "/") . "/";
        $query = ["id" => $camera_id];
        if ($token !== "") {
            $query["token"] = $token;
        }
        return $base . "live?" . http_build_query($query, "", "&", PHP_QUERY_RFC3986);
    }
}

if (!function_exists("rf_camaras_lab_item")) {
    /**
     * Construye la única forma pública de una cámara para el banco visual.
     * La fila de origen puede traer `url_conexion` u otros datos: aquí NUNCA
     * se copian; solo salen id, nombre, instancia y URL MJPEG firmada.
     */
    function rf_camaras_lab_item(array $row, string $instance, string $base_path, string $token = ""): array
    {
        $id = (string)($row["id"] ?? "");
        $name = rf_camaras_lab_utf8(trim((string)($row["descripcion"] ?? "")));
        if ($name === "") {
            $name = "Cámara " . $id;
        }
        return [
            "id" => $id,
            "name" => $name,
            "instance" => (string)$instance,
            "live_url" => rf_camaras_lab_live_url($base_path, $id, $token),
        ];
    }
}
