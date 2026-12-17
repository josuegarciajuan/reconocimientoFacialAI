<?php
declare(strict_types=1);

/*
 * F13 — API de diagnóstico y embudo (solo lectura).
 *
 * GET session-based (misma cookie que admin/datatables.php):
 *   accion=resumen|camaras|motivos|foto|serie
 *   scope=live|historico, desde, hasta, camara, estado, page, per_page,
 *   metrica, bucket, foto_id, avistamiento_id.
 *
 * Solo lee status JSON / sidecars / ledger / embudo / SELECT y escribe
 * únicamente la cache runtime motor/diagnostics/f13_<local>.json (TTL).
 * No usa sesión para el local_id de query: SIEMPRE $_SESSION['local_id'].
 */

session_start();
require_once __DIR__ . '/../config/rutas.php';
require_once __DIR__ . '/../libs/db.php';
require_once __DIR__ . '/../libs/fechas.php';
require_once __DIR__ . '/../libs/embudo.php';
require_once __DIR__ . '/../libs/diagnostico_f13.php';

header('Content-Type: application/json; charset=UTF-8');
header('Cache-Control: no-store');

function f13_resp(array $data, int $code = 200): void
{
    http_response_code($code);
    echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

function f13_fecha_ts($raw, ?float $default): ?float
{
    $s = trim((string)$raw);
    if ($s === '') {
        return $default;
    }
    $ts = strtotime($s);
    return $ts === false ? null : (float)$ts;
}

if (empty($_SESSION['user']) || empty($_SESSION['local_id'])) {
    f13_resp(['schema_version' => F13_SCHEMA_VERSION,
              'error' => 'No autorizado'], 401);
}

$root = rtrim(RUTA_PROYECTO, '/');
$local = (string)(int)$_SESSION['local_id'];
$accion = strtolower(trim((string)($_GET['accion'] ?? ($_GET['action'] ?? 'resumen'))));
$scopeRaw = strtolower(trim((string)($_GET['scope'] ?? 'live')));
$scope = $scopeRaw === 'historico' ? 'historico' : 'live';
$now = (isset($_GET['now']) && is_numeric($_GET['now']))
    ? (float)$_GET['now'] : time();

if (!in_array($accion, ['resumen', 'camaras', 'motivos', 'foto', 'serie'], true)) {
    f13_resp(['schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
              'error' => 'accion_no_permitida'], 400);
}

$camaraF = trim((string)($_GET['camara'] ?? ($_GET['camera_id'] ?? '')));
$estadoF = trim((string)($_GET['estado'] ?? ''));
$page = max(1, (int)($_GET['page'] ?? 1));
$perPage = (int)($_GET['per_page'] ?? 50);
$perPage = max(1, min(200, $perPage));

/* ------------------------------------------------------------- foto */
if ($accion === 'foto') {
    $fotoId = trim((string)($_GET['foto_id'] ?? ''));
    $avistId = trim((string)($_GET['avistamiento_id'] ?? ''));
    if ($fotoId === '' && $avistId === '') {
        f13_resp(['schema_version' => F13_SCHEMA_VERSION, 'error' => 'foto_id_requerido'], 400);
    }
    $sidecar = null;
    $dir = $root . '/motor/avist_sidecar/' . (int)$local;
    if ($avistId !== '' && is_file($dir . '/' . (int)$avistId . '.json')) {
        $raw = @file_get_contents($dir . '/' . (int)$avistId . '.json');
        $sidecar = is_string($raw) ? json_decode($raw, true) : null;
    }
    if (!is_array($sidecar) && is_dir($dir)) {
        $files = @glob($dir . '/*.json');
        if (is_array($files)) {
            if (count($files) > 30000) {
                $files = array_slice($files, -30000);
            }
            foreach ($files as $fp) {
                $raw = @file_get_contents($fp);
                $s = is_string($raw) ? json_decode($raw, true) : null;
                if (!is_array($s)) {
                    continue;
                }
                if (($fotoId !== '' && (string)($s['foto_id'] ?? '') === $fotoId)
                        || ($avistId !== '' && (string)($s['id'] ?? '') === $avistId)) {
                    $sidecar = $s;
                    break;
                }
            }
        }
    }
    $fotoBd = null;
    $avist = null;
    try {
        if ($fotoId !== '' && ctype_digit($fotoId)) {
            $fotoBd = DB::selectOne(
                'SELECT f.id, f.captured_at, f.original_width, f.original_height,
                        f.processed_width, f.processed_height, f.original_face_width,
                        f.original_face_height, f.original_sharpness, f.quality_label,
                        f.avistamiento_id
                 FROM fotos f WHERE f.id = ? LIMIT 1', [(int)$fotoId]);
        } elseif ($avistId !== '' && ctype_digit($avistId)) {
            $fotoBd = DB::selectOne(
                'SELECT f.id, f.captured_at, f.original_width, f.original_height,
                        f.processed_width, f.processed_height, f.original_face_width,
                        f.original_face_height, f.original_sharpness, f.quality_label,
                        f.avistamiento_id
                 FROM fotos f WHERE f.avistamiento_id = ? ORDER BY f.id DESC LIMIT 1',
                [(int)$avistId]);
        }
        $aid = $avistId !== '' ? (int)$avistId
            : (is_array($fotoBd) ? (int)($fotoBd['avistamiento_id'] ?? 0) : 0);
        if ($aid > 0) {
            $avist = DB::selectOne(
                'SELECT id, estado, metodo, mejor_lado_px, mejor_nitidez,
                        mejor_faceness, person FROM avistamientos
                 WHERE id = ? AND local_id = ? LIMIT 1',
                [$aid, (int)$local]);
        }
    } catch (Throwable $e) {
        $fotoBd = null;
        $avist = null;
    }
    $latency = null;
    $embudoPath = $root . '/motor/logs/embudo_' . (int)$local . '.jsonl';
    $fid = $fotoId !== '' ? $fotoId
        : (is_array($sidecar) ? (string)($sidecar['foto_id'] ?? '') : '');
    if ($fid !== '' && is_file($embudoPath)) {
        $fh = @fopen($embudoPath, 'r');
        if ($fh) {
            while (($ln = fgets($fh)) !== false) {
                if (strpos($ln, $fid) === false) {
                    continue;
                }
                $e = json_decode(trim($ln), true);
                if (is_array($e) && (string)($e['foto_id'] ?? '') === $fid) {
                    $latency = ['e2e_s' => $e['e2e_s'] ?? null,
                                'cam' => $e['cam'] ?? null,
                                'frame_ts' => $e['frame_ts'] ?? null];
                    break;
                }
            }
            @fclose($fh);
        }
    }
    $ficha = f13_foto_ficha(is_array($sidecar) ? $sidecar : null,
                            $latency, is_array($fotoBd) ? $fotoBd : null,
                            is_array($avist) ? $avist : null, $local);
    if (!is_array($sidecar) && !is_array($fotoBd)) {
        $ficha['no_encontrada'] = true;
        $ficha['faltantes'][] = 'sidecar';
        $ficha['missing_fields'] = array_values(array_unique($ficha['missing_fields'] + ['sidecar']));
    }
    $ficha['generated_at'] = $now;
    f13_resp($ficha);
}

/* ------------------------------------------------------------- serie */
if ($accion === 'serie') {
    $metrica = trim((string)($_GET['metrica'] ?? 'latencia_bd'));
    $bucket = lower_trim($_GET['bucket'] ?? 'hour');
    $desde = f13_fecha_ts($_GET['desde'] ?? '', $now - 86400);
    $hasta = f13_fecha_ts($_GET['hasta'] ?? '', $now);
    if ($desde === null || $hasta === null) {
        f13_resp(['schema_version' => F13_SCHEMA_VERSION, 'error' => 'fecha_invalida'], 400);
    }
    $out = f13_serie_historico($root, $local, $metrica, $desde, $hasta,
                               $bucket, $camaraF !== '' ? $camaraF : null);
    $out['generated_at'] = $now;
    f13_resp($out);
}

function lower_trim($v): string
{
    return strtolower(trim((string)$v));
}

/* ------------------------------------------------------- histórico base */
if ($scope === 'historico') {
    $desde = f13_fecha_ts($_GET['desde'] ?? '', $now - 86400);
    $hasta = f13_fecha_ts($_GET['hasta'] ?? '', $now);
    if ($desde === null || $hasta === null) {
        f13_resp(['schema_version' => F13_SCHEMA_VERSION, 'error' => 'fecha_invalida'], 400);
    }
    $base = f13_con_cache(
        $root, $local, $now, F13_HIST_TTL_S, 'historico', null,
        static function () use ($root, $local, $desde, $hasta, $now): array {
            return f13_base_historico($root, $local, $desde, $hasta, $now);
        },
        static function (array $hit) use ($desde, $hasta): bool {
            $r = $hit['rango'] ?? [];
            return isset($r['desde'], $r['hasta'])
                && abs((float)$r['desde'] - $desde) < 0.001
                && abs((float)$r['hasta'] - $hasta) < 0.001;
        }
    );
    if ($accion === 'resumen') {
        $res = $base['resumen'] ?? [];
        $res['generated_at'] = $now;
        f13_resp($res);
    }
    if ($accion === 'camaras') {
        $res = $base['camaras'] ?? [];
        $rows = $res['cameras'] ?? [];
        if ($camaraF !== '') {
            $rows = array_values(array_filter($rows, static fn($r) => (string)($r['camera_id'] ?? '') === $camaraF));
        }
        $total = count($rows);
        $slice = array_slice($rows, ($page - 1) * $perPage, $perPage);
        $res['cameras'] = $slice;
        $res['total'] = $total;
        $res['page'] = $page;
        $res['per_page'] = $perPage;
        $res['filters'] = ['camara' => $camaraF ?: null, 'estado' => $estadoF ?: null];
        $res['generated_at'] = $now;
        f13_resp($res);
    }
    $res = $base['motivos'] ?? [];
    if ($camaraF !== '') {
        $res['camara'] = $camaraF;
        $res['by_camera_available'] = false;
        foreach ($res['motivos'] as &$m) {
            if ($m['rama'] !== 'sin_cara') {
                $m['n'] = null;
                $m['pct'] = null;
            }
        }
        unset($m);
        $res['missing_fields'][] = 'by_camera';
    }
    $res['generated_at'] = $now;
    f13_resp($res);
}

/* ----------------------------------------------------------- live base */
$statusPath = f13_status_path($root, $local);
$base = f13_con_cache(
    $root, $local, $now, F13_LIVE_TTL_S, 'live', $statusPath,
    static function () use ($root, $local, $now, $statusPath): array {
        [$st, $bl] = f13_leer_status($statusPath, $now);
        $opts = ['process' => f13_proceso_info()];
        $resumen = f13_normalizar_resumen($st, $local, $now,
            F13_FRESH_MAX_S, $bl, $opts);
        $camaras = f13_normalizar_camaras($st, $local, $now, []);
        $motivos = f13_normalizar_motivos($st, $local, $now, []);
        return ['generated_at' => $now, 'scope' => 'live',
                'status_path' => $statusPath,
                'resumen' => $resumen, 'camaras' => $camaras,
                'motivos' => $motivos];
    }
);

function f13_refrescar_frescura(array $res, float $now): array
{
    $res['generated_at'] = $now;
    if (is_array($res['status'] ?? null) && ($res['status']['ts'] ?? null) !== null) {
        $fr = f13_freshness($res['status']['ts'], $now, F13_FRESH_MAX_S);
        $res['status']['age_s'] = $fr['age_s'] === null ? null : round((float)$fr['age_s'], 3);
        $res['status']['freshness'] = $fr['estado'];
        $res['freshness'] = ['estado' => $fr['estado'],
                             'umbral_s' => F13_FRESH_MAX_S,
                             'motivos' => $fr['motivos']];
    } elseif (is_array($res['resumen'] ?? null)) {
        $res['generated_at'] = $now;
    }
    return $res;
}

if ($accion === 'resumen') {
    $res = $base['resumen'] ?? [];
    $res = f13_refrescar_frescura($res, $now);
    f13_resp($res);
}

if ($accion === 'camaras') {
    $res = $base['camaras'] ?? [];
    $rows = $res['cameras'] ?? [];
    if ($camaraF !== '') {
        $rows = array_values(array_filter($rows, static fn($r) => (string)($r['camera_id'] ?? '') === $camaraF));
    }
    if ($estadoF !== '') {
        $rows = array_values(array_filter($rows, static fn($r) => (string)($r['estado'] ?? '') === $estadoF));
    }
    $total = count($rows);
    $slice = array_slice($rows, ($page - 1) * $perPage, $perPage);
    $res['cameras'] = $slice;
    $res['total'] = $total;
    $res['page'] = $page;
    $res['per_page'] = $perPage;
    $res['filters'] = ['camara' => $camaraF ?: null, 'estado' => $estadoF ?: null];
    $res['generated_at'] = $now;
    if (!empty($_GET['desde']) || !empty($_GET['hasta'])) {
        $res['nota'] = 'filtro_fecha_ignorado_en_live';
    }
    if (is_array($res['freshness'] ?? null) && ($res['freshness']['estado'] ?? '') === '') {
        $res['freshness'] = ['estado' => 'fresh'];
    }
    f13_resp($res);
}

$res = $base['motivos'] ?? [];
if ($camaraF !== '') {
    $res['camara'] = $camaraF;
    $res['by_camera_available'] = false;
    foreach ($res['motivos'] as &$m) {
        if ($m['rama'] !== 'sin_cara') {
            $m['n'] = null;
            $m['pct'] = null;
        }
    }
    unset($m);
    $res['missing_fields'][] = 'by_camera';
    $res['missing_fields'] = array_values(array_unique($res['missing_fields']));
}
$res['generated_at'] = $now;
f13_resp($res);
