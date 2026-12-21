<?php
declare(strict_types=1);

/*
 * camaras_lab_test.php — contrato puro del catálogo de cámaras del banco
 * visual de JosVision (/rf/lab). No toca BD ni sesión.
 *
 * Ejecutar: php tests/camaras_lab_test.php   (exit 0 = OK)
 */

require_once __DIR__ . '/../libs/camaras_lab.php';

$fallos = 0;
$total = 0;

function ok(bool $cond, string $msg): void
{
    global $fallos, $total;
    $total++;
    if ($cond) {
        echo "PASS  $msg\n";
    } else {
        $fallos++;
        echo "FAIL  $msg\n";
    }
}

$row = [
    'id' => 17,
    'descripcion' => 'Pasillo principal',
    'url_conexion' => 'rtsp://usuario:clave-secreta@10.0.0.5/stream',
    'url_desdeserver' => 'rtsp://otra:clave@10.0.0.6/stream',
    'local_id' => 1,
];

$item = rf_camaras_lab_item($row, 'laboral', '/reconocimientoFacial/', 'abc123');
ok(array_keys($item) === ['id', 'name', 'instance', 'live_url'], 'solo salen id, name, instance y live_url');
ok($item['id'] === '17' && $item['name'] === 'Pasillo principal', 'id y nombre visibles');
ok($item['instance'] === 'laboral', 'instancia informada');
ok(strpos($item['live_url'], '/reconocimientoFacial/live?') === 0, 'URL MJPEG relativa a la base de la instancia');
ok(strpos($item['live_url'], 'id=17') !== false && strpos($item['live_url'], 'token=abc123') !== false, 'id y token en la URL firmada');
ok(strpos(json_encode($item), 'rtsp://') === false && strpos(json_encode($item), 'clave-secreta') === false, 'nunca expone RTSP ni credenciales');
ok(strpos(json_encode($item), '10.0.0.5') === false, 'nunca expone la IP/conexión');

$item2 = rf_camaras_lab_item(['id' => 3, 'descripcion' => "C\xE1mara pati\xF3"], 'ojos', '/ojos/', '');
ok($item2['name'] === 'Cámara patió', 'nombre latin1 normalizado a UTF-8');
ok($item2['live_url'] === '/ojos/live?id=3', 'sin token la URL no añade query extra');

$item3 = rf_camaras_lab_item(['id' => 9, 'descripcion' => '   '], 'ojos', '/ojos/', 't');
ok($item3['name'] === 'Cámara 9', 'nombre por defecto si la descripción está vacía');

$endpoint = __DIR__ . '/../admin/api_camaras_lab.php';
$src = (string)@file_get_contents($endpoint);
ok(is_file($endpoint), 'existe admin/api_camaras_lab.php');
ok(strpos($src, 'sistema = 0 AND encendida = 1') !== false, 'filtra cámaras reales y encendidas');
ok(strpos($src, 'SELECT id, descripcion FROM camaras') !== false, 'la consulta solo lee id y descripción');
ok(strpos($src, 'rf_gate_authenticated()') !== false && strpos($src, '$_SESSION["user"]') !== false, 'exige la autenticación de la instancia');
ok(strpos($src, 'token_live_camara(') !== false, 'firma la URL MJPEG con el token de rf-live');

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
