<?php
declare(strict_types=1);

/*
 * diagnostico_f13_test.php — contrato F13API (solo lectura).
 * Pruebas puras de libs/diagnostico_f13.php + endpoint HTTP con fixture temporal.
 * Ejecutar: php tests/diagnostico_f13_test.php
 */

ob_start();
require_once __DIR__ . '/../libs/diagnostico_f13.php';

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

$tmp = rtrim(sys_get_temp_dir(), '/') . '/rf_f13_test_' . getmypid();
@mkdir($tmp, 0775, true);

function f13_st_fixture(float $now, int $cams = 42): array
{
    $list = [];
    for ($i = 0; $i < $cams; $i++) {
        $id = $i < 11 ? (string)(14 + $i) : (string)(35 + ($i - 11));
        $c = [
            'camera_id' => $id, 'fps' => 10, 'processed_fps_60s' => 2.0,
            'frame_age_s' => 1.5, 'events' => 20, 'reconnects' => 0,
            'error' => false,
            'capture' => [
                'state' => 'ok', 'child_alive' => true, 'width' => 1920,
                'height' => 1080, 'codec' => 'h264', 'frames_read' => 100,
                'dropped' => 1, 'decoded_fps_60s' => 2.0,
                'delivered_fps_60s' => 2.0, 'source_fps' => 25.0,
                'time_to_first_frame_s' => 1.2, 'open_attempts' => 1,
                'open_failures' => 0, 'decode_errors' => 0, 'read_failures' => 0,
            ],
            'stream_profile' => ['channel' => 1, 'subtype' => 0],
        ];
        if ($i === 2) {
            $c['error'] = true;
            $c['last_error'] = 'read_timeout';
        }
        if ($i === 3) {
            $c['frame_age_s'] = 45.0;
        }
        $list[] = $c;
    }
    return [
        'ts' => $now - 10.0, 'started_at' => $now - 283.0,
        'elapsed_s' => 273.0, 'mode' => 'authority',
        'generation' => '1797-test', 'threads' => 42, 'capture_max_fps' => 8.0,
        'health' => ['state' => 'degraded', 'capture_state' => 'degraded',
                     'pipeline_state' => 'ok',
                     'reasons' => ['1 cámara(s) con error'],
                     'restart_required' => false],
        'cameras' => $list,
        'events' => ['total' => 981, 'kept_evidence' => 172],
        'candidates' => ['accepted' => 4465, 'replaced' => 1869,
                         'stale' => 0, 'shed' => 0, 'full' => 0],
        'broker' => ['pending' => 17, 'saturated' => false, 'overflows' => 3],
        'consolidation' => ['pending' => 0],
        'hq' => ['enabled' => false, 'manager' => ['stats' => ['paused' => 0],
               'last_error' => null], 'candidates' => ['accepted' => 0]],
        'inference' => [
            'processed' => 1329, 'faces' => 576, 'matches' => 30,
            'provisional' => 1, 'reinforced' => 0, 'deferred' => 361,
            'discarded' => 159, 'errors' => 0, 'pending' => 0,
            'hq_queued' => 41, 'hq_faces' => 0,
            'latency_s' => ['n' => 256, 'p50' => 4.7, 'p95' => 17.9, 'max' => 38.1],
            'queue_wait_s' => ['n' => 10, 'p50' => 0.1, 'p95' => 0.2, 'max' => 0.3],
            'frame_age_s' => ['n' => 10, 'p50' => 1.0, 'p95' => 2.0, 'max' => 3.0],
            'end_to_end_s' => ['n' => 10, 'p50' => 5.0, 'p95' => 36.5, 'max' => 40.0],
            'lock_wait_s' => 0.0,
            'publication' => ['applied' => 120, 'duplicates' => 1,
                              'errors' => 0, 'evidence' => ['written' => 10]],
            'rescue' => ['queued' => 0, 'done' => 0, 'matched' => 0,
                         'rejected' => 0, 'breaker_trips' => 0],
            'identity' => [
                'matched' => 30, 'provisional_created' => 1,
                'provisional_reinforced' => 0, 'candidate_expired' => 65,
                'candidates_active' => 12, 'deferred' => 361,
                'discarded' => 159, 'pending_publications' => 2,
                'discard_reasons' => ['small_face' => 20, 'low_sharpness' => 0,
                    'low_det_score' => 99, 'low_faceness' => 62],
                'defer_reasons' => ['candidate_pending' => 132,
                    'small_face_existing' => 78, 'accumulating' => 58,
                    'gray_pending' => 4],
            ],
        ],
    ];
}

/* 1) frescura: fresh / datos_atrasados / sin_datos / desconocido */
$now = 1000.0;
$pOk = $tmp . '/ok.json';
file_put_contents($pOk, json_encode(f13_st_fixture($now)));
[$st, $bl] = f13_leer_status($pOk, $now);
ok(is_array($st) && $bl['estado'] === 'fresh' && abs($bl['age_s'] - 10.0) < 0.01,
   'status reciente -> fresh');
$pLate = $tmp . '/late.json';
file_put_contents($pLate, json_encode(f13_st_fixture($now - 120.0)));
[$stL, $blL] = f13_leer_status($pLate, $now);
ok(is_array($stL) && $blL['estado'] === 'datos_atrasados',
   'status con age>60 -> datos_atrasados');
[$stM, $blM] = f13_leer_status($tmp . '/no_existe.json', $now);
ok($stM === null && $blM['estado'] === 'sin_datos', 'status ausente -> sin_datos');
file_put_contents($tmp . '/bad.json', '{esto no es json');
[$stB, $blB] = f13_leer_status($tmp . '/bad.json', $now);
ok($stB === null && $blB['estado'] === 'desconocido', 'JSON roto -> desconocido');

/* 2) resumen: correspondencia contadores/embudo, null+missing */
$r = f13_normalizar_resumen($st, '1', $now, F13_FRESH_MAX_S, $bl,
    ['process' => ['rf_stream_cpu_pct' => 231.0, 'rf_stream_rss_mb' => 6200.0]]);
ok(($r['schema_version'] ?? 0) === 1 && $r['scope'] === 'live', 'schema_version/scope live');
ok($r['cameras']['configuradas'] === 42 && $r['cameras']['presentes'] === 42,
   '42 cámaras configuradas/presentes');
ok($r['cameras']['ok'] === 40 && $r['cameras']['degradadas'] === 1
   && $r['cameras']['error'] === 1, 'conteo ok/degradadas/error');
ok($r['counters']['events_total'] === 981 && $r['counters']['faces'] === 576,
   'contadores espejo del status');
ok($r['funnel']['events'] === 981 && $r['funnel']['faces'] === 576
   && $r['funnel']['faces_discarded'] === 159
   && $r['funnel']['faces_conserved'] === 417,
   'embudo coherente con contadores');
ok($r['funnel']['identificaciones']['capturas'] === 31
   && $r['funnel']['identificaciones']['personas_unicas'] === null,
   'capturas!=personas únicas: personas_unicas null');
ok(in_array('funnel.identificaciones.personas_unicas', $r['missing_fields'], true)
   && in_array('funnel.faces_no_face_events', $r['missing_fields'], true),
   'missing_fields declara nulos');
ok($r['loss_reasons']['small_face'] === 20
   && $r['loss_reasons']['low_det_score'] === 99
   && $r['loss_reasons']['candidate_pending'] === 132
   && $r['loss_reasons']['sin_cara'] === null,
   'motivos de pérdida con fuente/nulos');
ok($r['loss_reasons']['hq_no_disponible'] === true
   && $r['loss_reasons']['saturacion'] === false,
   'hq_no_disponible/saturacion derivados');
ok(abs($r['latency']['end_to_end']['p95'] - 36.5) < 0.01
   && $r['latency']['bd_e2e'] === null,
   'latencias live + bd_e2e null (histórico)');
$rNull = f13_normalizar_resumen(null, '1', $now, F13_FRESH_MAX_S, $blM);
ok($rNull['freshness']['estado'] === 'sin_datos' && $rNull['counters'] === null
   && in_array('counters.faces', $rNull['missing_fields'], true),
   'sin datos -> null+missing (no ceros)');

/* 3) cámaras: filtros y paginación */
$c = f13_normalizar_camaras($st, '1', $now);
ok($c['total'] === 42 && count($c['cameras']) === 42, 'tabla 42 cámaras');
$c1 = f13_normalizar_camaras($st, '1', $now, ['camara' => '16']);
ok($c1['total'] === 1 && $c1['cameras'][0]['camera_id'] === '16',
   'filtro por cámara');
$c2 = f13_normalizar_camaras($st, '1', $now, ['estado' => 'degradada']);
ok($c2['total'] === 1 && $c2['cameras'][0]['camera_id'] === '17',
   'filtro por estado');
$c3 = f13_normalizar_camaras($st, '1', $now,
    ['page' => 2, 'per_page' => 10, 'desde' => '2026-01-01']);
ok($c3['page'] === 2 && $c3['per_page'] === 10
   && count($c3['cameras']) === 10 && ($c3['nota'] ?? '') === 'filtro_fecha_ignorado_en_live',
   'paginación y fecha ignorada declarada en live');

/* 4) motivos separados y filtro cámara */
$m = f13_normalizar_motivos($st, '1', $now);
$mrows = [];
foreach ($m['motivos'] as $row) {
    $mrows[$row['motivo']] = $row;
}
ok($mrows['sin_cara']['rama'] === 'sin_cara'
   && $mrows['small_face']['rama'] === 'discard'
   && $mrows['candidate_pending']['rama'] === 'defer',
   'motivos separados discard/defer/sin_cara');
$mf = f13_normalizar_motivos($st, '1', $now, ['camara' => '14']);
ok($mf['by_camera_available'] === false
   && in_array('by_camera', $mf['missing_fields'], true)
   && $mf['motivos'][0]['n'] === null,
   'filtro cámara sin desglose live -> null+missing');

/* 5) ficha de foto: persistido, faltantes, privacidad */
$sc = ['foto_id' => 'f1', 'clave' => 'g1:1:17:0', 'generation' => 'g1',
    'session_key' => '1:17:0', 'camera_id' => '17', 'local_id' => 1,
    'ts' => 1000.0, 'estado' => 'asignado', 'verdict' => 'match',
    'reason' => 'match', 'source' => '', 'n_frames' => 1, 'n_caras' => 1,
    'mejor_lado_px' => 58.0, 'mejor_nitidez' => 714.9,
    'calidad' => 0.8, 'p_fiable' => 0.97, 'person' => 'AbC123',
    'embedding' => [0.1, 0.2], 'face_bbox' => [0.1, 0.2, 0.5, 0.6]];
$f = f13_foto_ficha($sc, ['e2e_s' => 12.3, 'cam' => '17'],
    ['id' => 55, 'original_width' => 1920, 'original_height' => 1080,
     'generada_hq' => 1, 'sr_applied' => 0, 'display_upscaled' => 0],
    ['id' => 7, 'estado' => 'asignado', 'metodo' => 'match']);
ok($f['resolucion_facial_original'] === 58.0
   && $f['tratamientos']['generada_hq'] === 1
   && abs($f['tiempo_procesamiento_s'] - 12.3) < 0.01,
   'ficha foto persistido');
ok($f['resolucion_facial_final'] === null
   && in_array('resolucion_facial_final', $f['faltantes'], true)
   && in_array('fotogramas_mfsr', $f['faltantes'], true),
   'ficha foto faltantes null explícitos');
ok(!isset($f['sidecar']['embedding']) && !isset($f['sidecar']['face_bbox'])
   && strpos(json_encode($f), 'embedding') === false,
   'ficha foto sin embedding/bbox');

/* 6) serie temporal */
$ser = f13_serie_buckets([
    ['ts' => 3600, 'cam' => '14'], ['ts' => 3610, 'cam' => '14'],
    ['ts' => 3660, 'cam' => '15'], ['ts' => 90000, 'cam' => '14'],
], 'eventos', 0, 200000, 'hour');
ok(count($ser['buckets']) === 2 && $ser['buckets'][0]['valor'] == 3
   && $ser['buckets'][1]['valor'] == 1, 'serie por buckets hora');
$ser2 = f13_serie_buckets([
    ['ts' => 3600, 'cam' => '14', 'e2e_s' => 10],
    ['ts' => 3610, 'cam' => '14', 'e2e_s' => 20],
], 'latencia_bd', 0, 9999);
ok(abs($ser2['buckets'][0]['valor'] - 15.0) < 0.01, 'serie latencia_bd media');
ok((f13_serie_buckets([], 'inventada', 0, 10)['error'] ?? '') === 'metrica_no_permitida',
   'serie metrica inválida controlada');

/* 7) cache TTL + lock (runtime bajo tmp) */
$dirCache = $tmp . '/cacheroot';
$fake = ['generated_at' => 1000.0, 'scope' => 'live', 'foo' => 'bar'];
ok(f13_cache_guardar($dirCache, 1, $fake) === true, 'cache guardar atómico');
$hit = f13_cache_leer($dirCache, 1, 1010.0, 15, 'live');
ok(is_array($hit) && ($hit['foo'] ?? '') === 'bar', 'cache hit dentro de TTL');
ok(f13_cache_leer($dirCache, 1, 1030.0, 15, 'live') === null, 'cache expira TTL');
ok(f13_cache_leer($dirCache, 1, 1010.0, 15, 'historico') === null,
   'cache separa scope');
$calls = 0;
$b = f13_con_cache($dirCache, 2, 1000.0, 15, 'live', null,
    static function () use (&$calls) { $calls++; return ['foo' => 'once']; });
$b2 = f13_con_cache($dirCache, 2, 1005.0, 15, 'live', null,
    static function () use (&$calls) { $calls++; return ['foo' => 'twice']; });
ok($calls === 1 && ($b['foo'] ?? '') === 'once' && ($b2['foo'] ?? '') === 'once',
   'cache con lock evita reconstruir dentro del TTL');

/* 8) endpoint HTTP con fixture temporal y sesión */
$root = $tmp . '/root';
@mkdir($root . '/motor/logs', 0775, true);
file_put_contents($root . '/motor/logs/stream_status.json',
    json_encode(f13_st_fixture(time())));
$sessionId = 'f13test' . bin2hex(random_bytes(6));
session_id($sessionId);
session_start();
$_SESSION['user'] = 'regression';
$_SESSION['local_id'] = 1;
session_write_close();
$port = random_int(21000, 42000);
$rootRepo = realpath(__DIR__ . '/..');
$env = array_merge(getenv(), ['RF_RUTA' => $root . '/']);
$proc = proc_open(
    [PHP_BINARY, '-S', '127.0.0.1:' . $port, '-t', $rootRepo],
    [1 => ['pipe', 'w'], 2 => ['pipe', 'w']], $pipes, $rootRepo, $env);
if (is_resource($proc)) {
    try {
        usleep(400000);
        $url = 'http://127.0.0.1:' . $port .
            '/admin/diagnostico_api.php?accion=resumen&scope=live';
        $ctx = stream_context_create(['http' => [
            'header' => 'Cookie: PHPSESSID=' . $sessionId,
            'ignore_errors' => true, 'timeout' => 5]]);
        $body = @file_get_contents($url, false, $ctx);
        $status = $http_response_header[0] ?? '';
        $json = is_string($body) ? json_decode($body, true) : null;
        ok(str_contains($status, ' 200 ') && is_array($json)
           && ($json['schema_version'] ?? 0) === 1
           && ($json['scope'] ?? '') === 'live',
           'endpoint HTTP 200 JSON schema_version/scope');
        ok(($json['counters']['faces'] ?? null) === 576
           && ($json['freshness']['estado'] ?? '') === 'fresh',
           'endpoint corresponde al fixture (contadores/frescura)');
        $cacheFile = $root . '/motor/diagnostics/f13_1.json';
        ok(is_file($cacheFile), 'endpoint crea cache runtime f13_<local>.json');
        $raw = (string)@file_get_contents($cacheFile);
        ok(strpos($raw, 'embedding') === false, 'cache sin datos sensibles');
        // Sin sesión -> 401 controlado JSON.
        $body2 = @file_get_contents('http://127.0.0.1:' . $port .
            '/admin/diagnostico_api.php?accion=resumen', false,
            stream_context_create(['http' => ['ignore_errors' => true,
                'timeout' => 5]]));
        $status2 = $http_response_header[0] ?? '';
        $json2 = is_string($body2) ? json_decode($body2, true) : null;
        ok(str_contains($status2, ' 401 ') && is_array($json2)
           && ($json2['error'] ?? '') === 'No autorizado',
           'endpoint sin sesión -> 401 JSON');
    } finally {
        proc_terminate($proc);
        foreach ($pipes as $pipe) {
            @fclose($pipe);
        }
        proc_close($proc);
    }
} else {
    ok(false, 'no se pudo iniciar servidor PHP de integración');
}

echo "\n" . ($fallos === 0 ? 'OK' : 'FAIL') . " ($total comprobaciones, $fallos fallos)\n";
$out = ob_get_clean();
echo $out;
exit($fallos === 0 ? 0 : 1);
