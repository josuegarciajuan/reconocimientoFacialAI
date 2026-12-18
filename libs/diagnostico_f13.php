<?php
/**
 * Diagnóstico F13 — normalización de solo lectura, embudo y cache (F13API §6).
 *
 * Funciones puras + helpers de cache runtime (motor/diagnostics/f13_<local>.json).
 * Nunca importa modelos ni abre RTSP; solo lee JSON/JSONL/sidecars y, si se le
 * pasa, estructuras ya consultadas por el endpoint. Datos ausentes -> null y
 * nombre en missing_fields (nunca 0 inventado).
 */

if (!defined('F13_SCHEMA_VERSION')) {
    define('F13_SCHEMA_VERSION', 1);
    define('F13_FRESH_MAX_S', 60);
    define('F13_LIVE_TTL_S', 15);
    define('F13_HIST_TTL_S', 60);
}

function f13_num($v): ?float
{
    if (is_bool($v) || $v === null) {
        return null;
    }
    if (is_int($v) || is_float($v)) {
        $f = (float)$v;
        return is_finite($f) ? $f : null;
    }
    return null;
}

function f13_int($v): ?int
{
    $f = f13_num($v);
    return $f === null ? null : (int)$f;
}

function f13_add_missing(array &$missing, string $name, $value)
{
    if ($value === null) {
        $missing[$name] = true;
    }
    return $value;
}

function f13_dig($arr, string $path, ?array &$missing = null, ?string $key = null)
{
    $cur = $arr;
    foreach (explode('.', $path) as $part) {
        if (is_array($cur) && array_key_exists($part, $cur)) {
            $cur = $cur[$part];
        } else {
            if ($missing !== null) {
                $missing[$key ?? $path] = true;
            }
            return null;
        }
    }
    return $cur;
}

function f13_summary_block($x): ?array
{
    if (!is_array($x)) {
        return null;
    }
    return [
        'n' => f13_int($x['n'] ?? null),
        'p50' => f13_num($x['p50'] ?? null),
        'p95' => f13_num($x['p95'] ?? null),
        'max' => f13_num($x['max'] ?? null),
        'avg' => f13_num($x['avg'] ?? null),
    ];
}

function f13_status_path(string $root, $local): string
{
    $base = rtrim($root, '/');
    if ((string)$local === '3') {
        return $base . '/motor/logs/stream_status_viavalentia.json';
    }
    return $base . '/motor/logs/stream_status.json';
}

function f13_cache_path(string $root, $local): string
{
    return rtrim($root, '/') . '/motor/diagnostics/f13_' . (int)$local . '.json';
}

function f13_freshness($ts, float $now, int $freshMax = F13_FRESH_MAX_S): array
{
    $f = f13_num($ts);
    if ($f === null) {
        return ['estado' => 'desconocido', 'age_s' => null, 'ts' => null,
                'motivos' => ['ts_ausente']];
    }
    $age = max(0.0, $now - $f);
    if ($age <= $freshMax) {
        return ['estado' => 'fresh', 'age_s' => $age, 'ts' => $f,
                'motivos' => []];
    }
    return ['estado' => 'datos_atrasados', 'age_s' => $age, 'ts' => $f,
            'motivos' => ['age_s>' . $freshMax]];
}

/** Lee el status JSON y devuelve [status|null, bloque frescura]. */
function f13_leer_status(string $path, float $now, int $freshMax = F13_FRESH_MAX_S): array
{
    if ($path === '' || !is_file($path)) {
        return [null, ['estado' => 'sin_datos', 'freshness' => 'sin_datos',
            'age_s' => null, 'ts' => null, 'umbral_s' => $freshMax,
            'motivos' => ['status_no_existe']]];
    }
    $raw = @file_get_contents($path);
    $data = is_string($raw) ? json_decode($raw, true) : null;
    if (!is_array($data)) {
        return [null, ['estado' => 'desconocido', 'freshness' => 'desconocido',
            'age_s' => null, 'ts' => null, 'umbral_s' => $freshMax,
            'motivos' => ['json_invalido']]];
    }
    if (f13_num($data['ts'] ?? null) === null) {
        return [null, ['estado' => 'desconocido', 'freshness' => 'desconocido',
            'age_s' => null, 'ts' => null, 'umbral_s' => $freshMax,
            'motivos' => ['status_sin_ts_o_invalido']]];
    }
    if (!array_key_exists('cameras', $data) && !array_key_exists('inference', $data)
            && !array_key_exists('events', $data)) {
        return [null, ['estado' => 'desconocido', 'freshness' => 'desconocido',
            'age_s' => null, 'ts' => f13_num($data['ts']), 'umbral_s' => $freshMax,
            'motivos' => ['status_sin_campos_esperados']]];
    }
    $fr = f13_freshness($data['ts'] ?? null, $now, $freshMax);
    $fr['freshness'] = $fr['estado'];
    $fr['umbral_s'] = $freshMax;
    return [$data, $fr];
}

function f13_cam_estado($c): string
{
    if (!is_array($c)) {
        return 'error';
    }
    $cap = is_array($c['capture'] ?? null) ? $c['capture'] : [];
    $cst = strtolower((string)($cap['state'] ?? ''));
    if (!empty($c['error']) || !empty($c['last_error'])
            || in_array($cst, ['error', 'failed'], true)) {
        return 'error';
    }
    $fa = f13_num($c['frame_age_s'] ?? null);
    if (($fa !== null && $fa > 30.0)
            || !in_array($cst, ['', 'ok', 'running'], true)) {
        return 'degradada';
    }
    return 'ok';
}

function f13_cameras_block($status, array &$missing, ?int $configuradas = null): array
{
    $cams = is_array($status) ? ($status['cameras'] ?? null) : null;
    if (is_array($cams) && !array_is_list($cams)) {
        $cams = array_values($cams);
    }
    if (!is_array($cams)) {
        $missing['cameras'] = true;
        return ['configuradas' => null, 'presentes' => null, 'ok' => null,
                'degradadas' => null, 'error' => null, 'ausentes' => null];
    }
    $ok = $deg = $err = 0;
    foreach ($cams as $c) {
        $e = f13_cam_estado($c);
        if ($e === 'error') {
            $err++;
        } elseif ($e === 'degradada') {
            $deg++;
        } else {
            $ok++;
        }
    }
    $presentes = count($cams);
    $cfg = $configuradas;
    if ($cfg === null) {
        $cfg = $status['cameras_configuradas'] ?? ($status['cameras_total'] ?? null);
    }
    $cfg = f13_int($cfg);
    if ($cfg === null) {
        $cfg = $presentes;
    }
    return ['configuradas' => $cfg, 'presentes' => $presentes, 'ok' => $ok,
            'degradadas' => $deg, 'error' => $err,
            'ausentes' => max(0, $cfg - $presentes)];
}

function f13_proceso_info(string $procRoot = '/proc'): array
{
    $out = ['rf_stream_cpu_pct' => null, 'rf_stream_rss_mb' => null,
            'psi' => ['cpu' => [], 'io' => [], 'memory' => []],
            'loadavg' => null, 'cpu_count' => null];
    $la = @file_get_contents(rtrim($procRoot, '/') . '/loadavg');
    if (is_string($la)) {
        $parts = preg_split('/\s+/', trim($la));
        if (is_array($parts) && count($parts) >= 3) {
            $out['loadavg'] = [(float)$parts[0], (float)$parts[1],
                               (float)$parts[2]];
        }
    }
    $ci = @file_get_contents(rtrim($procRoot, '/') . '/cpuinfo');
    if (is_string($ci)) {
        $out['cpu_count'] = substr_count($ci, "\nprocessor") +
            (str_starts_with($ci, 'processor') ? 1 : 0);
    }
    foreach (['cpu', 'io', 'memory'] as $r) {
        $p = rtrim($procRoot, '/') . '/pressure/' . $r;
        $txt = @file_get_contents($p);
        if (!is_string($txt)) {
            continue;
        }
        $block = [];
        foreach (preg_split('/\n/', trim($txt)) as $line) {
            if (preg_match('/^some\s+avg10=([\d.]+)\s+avg60=([\d.]+)\s+avg300=([\d.]+)/', $line, $m)) {
                $block = ['avg10' => (float)$m[1], 'avg60' => (float)$m[2],
                          'avg300' => (float)$m[3]];
                break;
            }
        }
        $out['psi'][$r] = $block;
    }
    return $out;
}

function f13_agregar_motivos($discard, $defer, array &$missing): array
{
    $motivo = static function ($d, string $k, string $label) use (&$missing) {
        if (!is_array($d)) {
            $missing['loss_reasons.' . $label] = true;
            return null;
        }
        return f13_int($d[$k] ?? 0) ?? 0;
    };
    return [
        'small_face' => $motivo($discard, 'small_face', 'small_face'),
        'low_sharpness' => $motivo($discard, 'low_sharpness', 'low_sharpness'),
        'low_det_score' => $motivo($discard, 'low_det_score', 'low_det_score'),
        'low_faceness' => $motivo($discard, 'low_faceness', 'low_faceness'),
        'candidate_pending' => $motivo($defer, 'candidate_pending', 'candidate_pending'),
        'small_face_existing' => $motivo($defer, 'small_face_existing', 'small_face_existing'),
        'accumulating' => $motivo($defer, 'accumulating', 'accumulating'),
        'gray_pending' => $motivo($defer, 'gray_pending', 'gray_pending'),
    ];
}

function f13_attempts_block(array $inf, array &$missing): ?array
{
    $att = $inf['attempts'] ?? null;
    if (!is_array($att)) {
        $missing['attempts'] = true;
        return null;
    }
    $counters = null;
    if (is_array($att['counters'] ?? null)) {
        $counters = [];
        foreach ($att['counters'] as $k => $v) {
            $counters[(string)$k] = f13_int($v);
        }
        ksort($counters);
    }
    $timings = null;
    if (is_array($att['timings_monotonic_s'] ?? null)) {
        $timings = [];
        foreach ($att['timings_monotonic_s'] as $k => $v) {
            $timings[(string)$k] = f13_summary_block($v);
        }
        ksort($timings);
    }
    $out = [
        'version' => f13_int($att['version'] ?? null),
        'total' => f13_int($att['total'] ?? null),
        'inferences_real' => f13_int($att['inferences_real'] ?? null),
        'detector_ok' => f13_int($att['detector_ok'] ?? null),
        'post_failure' => f13_int($att['post_failure'] ?? null),
        'errors' => f13_int($att['errors'] ?? null),
        'counters' => $counters,
        'timings_monotonic_s' => $timings,
        'clock_domains' => is_array($att['clock_domains'] ?? null) ? $att['clock_domains'] : null,
    ];
    foreach (['total', 'inferences_real', 'detector_ok', 'post_failure'] as $k) {
        if ($out[$k] === null) {
            $missing['attempts.' . $k] = true;
        }
    }
    if ($counters === null) {
        $missing['attempts.counters'] = true;
    }
    if ($timings === null) {
        $missing['attempts.timings_monotonic_s'] = true;
    }
    return $out;
}

function f13_normalizar_resumen($status, $local, float $now,
                               int $freshMax = F13_FRESH_MAX_S,
                               ?array $freshBlock = null,
                               array $opts = []): array
{
    $local = (string)$local;
    $missing = [];
    if (!is_array($status) || f13_num($status['ts'] ?? null) === null) {
        $estado = $status === null ? 'sin_datos' : 'desconocido';
        $motivos = $status === null ? ['status_no_existe'] : ['status_sin_ts_o_invalido'];
        if (is_array($freshBlock)) {
            $estado = (string)($freshBlock['estado'] ?? $freshBlock['freshness'] ?? $estado);
            $motivos = $freshBlock['motivos'] ?? $motivos;
        }
        $missing = array_fill_keys([
            'status', 'health', 'cameras.configuradas', 'cameras.presentes',
            'counters.events_total', 'counters.faces', 'counters.matches',
            'counters.provisional', 'counters.deferred', 'counters.discarded',
            'funnel.events', 'funnel.faces', 'funnel.faces_conserved',
            'funnel.identificaciones.personas_unicas', 'latency.inference',
            'latency.end_to_end', 'loss_reasons.sin_cara', 'hq.enabled',
            'rescue.queued', 'attempts.inferences_real', 'attempts.total',
            'trace.eventos_con_inferencia_real',
        ], true);
        return [
            'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
            'scope' => 'live', 'generated_at' => $now,
            'status' => null,
            'freshness' => ['estado' => $estado, 'umbral_s' => $freshMax,
                            'motivos' => array_values($motivos)],
            'health' => null, 'cameras' => null,
            'process' => array_merge(
                $opts['process'] ?? f13_proceso_info(),
                ['threads' => null, 'capture_max_fps' => null]),
            'counter_scope' => 'live', 'counters' => null, 'funnel' => null,
            'latency' => null, 'loss_reasons' => null, 'hq' => null,
            'rescue' => null, 'attempts' => null, 'trace' => null,
            'metrics_version' => null,
            'missing_fields' => array_keys($missing),
            'by_camera_available' => false,
        ];
    }
    $st = $status;
    $ts = f13_num($st['ts'] ?? null);
    if (is_array($freshBlock)) {
        $estado = (string)($freshBlock['estado'] ?? $freshBlock['freshness'] ?? 'fresh');
        $age = $freshBlock['age_s'] ?? null;
        $motivos = $freshBlock['motivos'] ?? [];
    } else {
        $fr = f13_freshness($ts, $now, $freshMax);
        $estado = $fr['estado'];
        $age = $fr['age_s'];
        $motivos = $fr['motivos'];
    }
    $started = f13_num($st['started_at'] ?? null);
    if ($started === null) {
        $el = f13_num($st['elapsed_s'] ?? null);
        $started = ($el !== null && $ts !== null) ? $ts - $el : null;
    }
    $statusBlock = [
        'ts' => $ts, 'age_s' => $age === null ? null : round((float)$age, 3),
        'freshness' => $estado, 'mode' => $st['mode'] ?? null,
        'generation' => $st['generation'] ?? null,
        'elapsed_s' => f13_num($st['elapsed_s'] ?? null),
        'started_at' => $started,
    ];
    $h = is_array($st['health'] ?? null) ? $st['health'] : null;
    $health = $h === null ? null : [
        'state' => $h['state'] ?? null,
        'capture_state' => $h['capture_state'] ?? null,
        'pipeline_state' => $h['pipeline_state'] ?? null,
        'reasons' => is_array($h['reasons'] ?? null) ? array_values($h['reasons']) : null,
        'restart_required' => $h['restart_required'] ?? null,
    ];
    if ($h === null) {
        $missing['health'] = true;
    }
    $cfgArg = isset($opts['camaras_configuradas']) ? (int)$opts['camaras_configuradas'] : null;
    $cams = f13_cameras_block($st, $missing, $cfgArg);
    $procBase = f13_proceso_info();
    if (is_array($opts['process'] ?? null)) {
        $procBase = array_merge($procBase, $opts['process']);
    }
    $procBase['threads'] = f13_int($st['threads'] ?? null);
    $procBase['capture_max_fps'] = f13_num($st['capture_max_fps'] ?? null);
    foreach (['rf_stream_cpu_pct', 'rf_stream_rss_mb'] as $pk) {
        if (($procBase[$pk] ?? null) === null) {
            $missing['process.' . $pk] = true;
        }
    }
    $counters = [
        'events_total' => f13_int(f13_dig($st, 'events.total', $missing, 'counters.events_total')),
        'events_kept' => f13_int(f13_dig($st, 'events.kept_evidence', $missing, 'counters.events_kept')),
        'processed' => f13_int(f13_dig($st, 'inference.processed', $missing, 'counters.processed')),
        'faces' => f13_int(f13_dig($st, 'inference.faces', $missing, 'counters.faces')),
        'matches' => f13_int(f13_dig($st, 'inference.matches', $missing, 'counters.matches')),
        'provisional' => f13_int(f13_dig($st, 'inference.provisional', $missing, 'counters.provisional')),
        'reinforced' => f13_int(f13_dig($st, 'inference.reinforced', $missing, 'counters.reinforced')),
        'deferred' => f13_int(f13_dig($st, 'inference.deferred', $missing, 'counters.deferred')),
        'discarded' => f13_int(f13_dig($st, 'inference.discarded', $missing, 'counters.discarded')),
        'errors' => f13_int(f13_dig($st, 'inference.errors', $missing, 'counters.errors')),
        'candidate_expired' => f13_int(f13_dig($st, 'inference.identity.candidate_expired', $missing, 'counters.candidate_expired')),
        'candidates_active' => f13_int(f13_dig($st, 'inference.identity.candidates_active', $missing, 'counters.candidates_active')),
        'pending' => f13_int(f13_dig($st, 'inference.pending', $missing, 'counters.pending')),
    ];
    if ($counters['pending'] === null) {
        $bp = f13_dig($st, 'broker.pending');
        if ($bp !== null) {
            $counters['pending'] = f13_int($bp);
            unset($missing['counters.pending']);
        }
    }
    $cand = [];
    foreach (['accepted', 'replaced', 'stale', 'shed', 'full'] as $k) {
        $cand[$k] = f13_int(f13_dig($st, 'candidates.' . $k, $missing, 'funnel.candidates.' . $k));
    }
    $faces = $counters['faces'];
    $disc = $counters['discarded'];
    $facesCons = ($faces !== null && $disc !== null) ? $faces - $disc : null;
    if ($facesCons === null) {
        $missing['funnel.faces_conserved'] = true;
    }
    $capturas = null;
    if ($counters['matches'] !== null && $counters['provisional'] !== null
            && $counters['reinforced'] !== null) {
        $capturas = $counters['matches'] + $counters['provisional'] + $counters['reinforced'];
    } else {
        $missing['funnel.identificaciones.capturas'] = true;
    }
    $inf = is_array($st['inference'] ?? null) ? $st['inference'] : [];
    $pub = is_array($inf['publication'] ?? null) ? $inf['publication'] : null;
    $published = [
        'applied' => $pub === null ? null : f13_int($pub['applied'] ?? null),
        'duplicates' => $pub === null ? null : f13_int($pub['duplicates'] ?? null),
        'errors' => $pub === null ? null : f13_int($pub['errors'] ?? null),
        'evidence' => $pub === null ? null : (is_array($pub['evidence'] ?? null) ? $pub['evidence'] : []),
    ];
    if ($pub === null) {
        $missing['funnel.published'] = true;
    }
    $funnel = [
        'events' => $counters['events_total'],
        'events_kept' => $counters['events_kept'],
        'candidates' => $cand,
        'processed' => $counters['processed'],
        'faces' => $faces,
        'faces_conserved' => $facesCons,
        'faces_discarded' => $disc,
        'faces_no_face_events' => f13_add_missing($missing, 'funnel.faces_no_face_events', null),
        'published' => $published,
        'identificaciones' => [
            'capturas' => $capturas,
            'personas_unicas' => f13_add_missing($missing, 'funnel.identificaciones.personas_unicas', null),
        ],
    ];
    $latency = [
        'inference' => f13_summary_block($inf['latency_s'] ?? null),
        'queue_wait' => f13_summary_block($inf['queue_wait_s'] ?? null),
        'frame_age' => f13_summary_block($inf['frame_age_s'] ?? null),
        'end_to_end' => f13_summary_block($inf['end_to_end_s'] ?? null),
        'lock_wait_s' => f13_num($inf['lock_wait_s'] ?? null),
        'bd_e2e' => null,
    ];
    if ($latency['inference'] === null) {
        $missing['latency.inference'] = true;
    }
    if ($latency['end_to_end'] === null) {
        $missing['latency.end_to_end'] = true;
    }
    $missing['latency.bd_e2e'] = true;

    $ident = is_array($inf['identity'] ?? null) ? $inf['identity'] : [];
    $discard = is_array($ident['discard_reasons'] ?? null) ? $ident['discard_reasons'] : null;
    $defer = is_array($ident['defer_reasons'] ?? null) ? $ident['defer_reasons'] : null;
    $mot = f13_agregar_motivos($discard, $defer, $missing);
    $hq = is_array($st['hq'] ?? null) ? $st['hq'] : [];
    $hqEnabled = array_key_exists('enabled', $hq) ? $hq['enabled'] : null;
    $hqPaused = f13_dig($st, 'hq.manager.stats.paused');
    $hqErr = f13_dig($st, 'hq.manager.last_error');
    if (!$hq && $hqEnabled === null) {
        $hqNoDisp = f13_add_missing($missing, 'loss_reasons.hq_no_disponible', null);
    } else {
        $hqNoDisp = ($hqEnabled === false)
            || (is_numeric($hqPaused) && (float)$hqPaused > 0)
            || ($hqErr !== null && !in_array((string)$hqErr, ['', 'none', 'ok'], true));
    }
    $hqBudget = f13_dig($st, 'hq.manager.stats.budget_dropped');
    $hqLate = $hqBudget === null ? null : ((float)$hqBudget > 0);
    if ($hqLate === null) {
        $missing['loss_reasons.hq_fuera_de_tiempo'] = true;
    }
    $broker = is_array($st['broker'] ?? null) ? $st['broker'] : null;
    $sat = $broker !== null && array_key_exists('saturated', $broker) ? (bool)$broker['saturated'] : null;
    if ($sat === null) {
        $missing['loss_reasons.saturacion'] = true;
    }
    $pendVals = [
        f13_int(f13_dig($st, 'inference.rescue.queued')),
        f13_int(f13_dig($st, 'inference.hq_queued')),
        f13_int(f13_dig($st, 'inference.identity.pending_publications')),
        f13_int(f13_dig($st, 'broker.pending')),
        f13_int(f13_dig($st, 'inference.pending')),
        f13_int(f13_dig($st, 'consolidation.pending')),
    ];
    $pendKnown = array_values(array_filter($pendVals, static fn($v) => $v !== null));
    $pendRec = $pendKnown ? array_sum($pendKnown) : f13_add_missing($missing, 'loss_reasons.pendiente_recuperacion', null);
    $lossReasons = array_merge([
        'sin_cara' => f13_add_missing($missing, 'loss_reasons.sin_cara', null),
    ], $mot, [
        'hq_no_disponible' => $hqNoDisp,
        'hq_fuera_de_tiempo' => $hqLate,
        'saturacion' => $sat,
        'pendiente_recuperacion' => $pendRec,
        'identidad_no_resuelta' => f13_add_missing($missing, 'loss_reasons.identidad_no_resuelta', $counters['deferred']),
        'fuentes' => [
            'small_face' => 'st.inference.identity.discard_reasons',
            'low_sharpness' => 'st.inference.identity.discard_reasons',
            'low_det_score' => 'st.inference.identity.discard_reasons',
            'low_faceness' => 'st.inference.identity.discard_reasons',
            'candidate_pending' => 'st.inference.identity.defer_reasons',
            'small_face_existing' => 'st.inference.identity.defer_reasons',
            'accumulating' => 'st.inference.identity.defer_reasons',
            'gray_pending' => 'st.inference.identity.defer_reasons',
            'sin_cara' => null,
            'hq_no_disponible' => 'st.hq',
            'hq_fuera_de_tiempo' => null,
            'saturacion' => 'st.broker.saturated',
            'pendiente_recuperacion' => 'st.broker/inference/consolidation',
            'identidad_no_resuelta' => 'st.inference.deferred',
        ],
    ]);
    $hqBlock = [
        'enabled' => $hqEnabled,
        'manager' => $hq['manager'] ?? null,
        'candidates' => $hq['candidates'] ?? null,
        'hq_queued' => f13_add_missing($missing, 'hq.hq_queued', f13_int(f13_dig($st, 'inference.hq_queued'))),
        'hq_faces' => f13_add_missing($missing, 'hq.hq_faces', f13_int(f13_dig($st, 'inference.hq_faces'))),
    ];
    $resc = is_array($inf['rescue'] ?? null) ? $inf['rescue'] : null;
    $rescueBlock = [];
    foreach (['queued', 'done', 'matched', 'rejected', 'breaker_trips'] as $rk) {
        $rv = $resc === null ? null : f13_int(f13_dig($inf, 'rescue.' . $rk));
        if ($resc !== null && $rk === 'rejected' && $rv === null) {
            $rv = f13_int(f13_dig($inf, 'rescue.rejected_total'));
        }
        $rescueBlock[$rk] = f13_add_missing($missing, 'rescue.' . $rk, $rv);
    }
    $attemptsBlock = f13_attempts_block($inf, $missing);
    $brokerSt = is_array($st['broker'] ?? null) ? $st['broker'] : [];
    $eventsConReal = f13_int($brokerSt['events_processed'] ?? null);
    if ($eventsConReal === null) {
        $missing['trace.eventos_con_inferencia_real'] = true;
    }
    $attReal = is_array($attemptsBlock) ? ($attemptsBlock['inferences_real'] ?? null) : null;
    $attTotal = is_array($attemptsBlock) ? ($attemptsBlock['total'] ?? null) : null;
    $trace = [
        'eventos_abiertos' => $counters['events_total'],
        'eventos_con_candidato' => f13_int($brokerSt['events_created'] ?? null),
        'eventos_con_inferencia_real' => $eventsConReal,
        'eventos_sin_inferencia' => f13_int($brokerSt['events_lost'] ?? null),
        'eventos_pendientes_recuperacion' => f13_int($brokerSt['events_pending_recovery'] ?? null),
        'eventos_sin_resolver' => f13_int($brokerSt['events_unresolved'] ?? null),
        'inferencias_reales' => $attReal,
        'liberaciones_sin_inferencia' => ($attTotal === null || $attReal === null)
            ? null : max(0, $attTotal - $attReal),
        'fallo_posterior' => is_array($attemptsBlock) ? ($attemptsBlock['post_failure'] ?? null) : null,
        'detecciones_caras' => $counters['faces'],
        'clasificacion_capturas' => $capturas,
        'publicacion' => $published,
    ];
    return [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'scope' => 'live', 'generated_at' => $now,
        'status' => $statusBlock,
        'freshness' => ['estado' => $estado, 'umbral_s' => $freshMax,
                        'motivos' => array_values($motivos)],
        'health' => $health, 'cameras' => $cams, 'process' => $procBase,
        'counter_scope' => 'live', 'counters' => $counters, 'funnel' => $funnel,
        'latency' => $latency, 'loss_reasons' => $lossReasons,
        'hq' => $hqBlock, 'rescue' => $rescueBlock,
        'attempts' => $attemptsBlock, 'trace' => $trace,
        'metrics_version' => f13_int($inf['metrics_version'] ?? null),
        'missing_fields' => array_keys($missing),
        'by_camera_available' => false,
    ];
}

function f13_normalizar_camaras($status, $local, float $now,
                                array $filters = [],
                                int $freshMax = F13_FRESH_MAX_S): array
{
    $local = (string)$local;
    $cams = is_array($status) ? ($status['cameras'] ?? null) : null;
    if (!is_array($cams)) {
        return [
            'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
            'scope' => 'live', 'generated_at' => $now,
            'freshness' => ['estado' => $status === null ? 'sin_datos' : 'desconocido'],
            'cameras' => [], 'total' => 0, 'page' => 1, 'per_page' => 50,
            'missing_fields' => ['status.cameras'],
            'by_camera_available' => false,
        ];
    }
    if (!array_is_list($cams)) {
        $list = [];
        foreach ($cams as $k => $c) {
            if (is_array($c) && !isset($c['camera_id']) && !isset($c['id'])) {
                $c['camera_id'] = (string)$k;
            }
            $list[] = $c;
        }
        $cams = $list;
    }
    $camF = trim((string)($filters['camara'] ?? $filters['camera_id'] ?? ''));
    $estF = trim((string)($filters['estado'] ?? ''));
    $rows = [];
    foreach ($cams as $c) {
        if (!is_array($c)) {
            continue;
        }
        $cid = (string)($c['camera_id'] ?? $c['id'] ?? $c['cam'] ?? '');
        $est = f13_cam_estado($c);
        if ($camF !== '' && $cid !== $camF) {
            continue;
        }
        if ($estF !== '' && $est !== $estF) {
            continue;
        }
        $cap = is_array($c['capture'] ?? null) ? $c['capture'] : [];
        $rows[] = [
            'camera_id' => $cid, 'estado' => $est,
            'error' => array_key_exists('error', $c) ? (bool)$c['error'] : null,
            'last_error' => $c['last_error'] ?? null,
            'fps' => f13_num($c['fps'] ?? null),
            'processed_fps_15s' => f13_num($c['processed_fps_15s'] ?? null),
            'processed_fps_60s' => f13_num($c['processed_fps_60s'] ?? null),
            'decoded_fps_60s' => f13_num($cap['decoded_fps_60s'] ?? null),
            'delivered_fps_60s' => f13_num($cap['delivered_fps_60s'] ?? null),
            'source_fps' => f13_num($cap['source_fps'] ?? null),
            'capture_state' => $cap['state'] ?? null,
            'child_alive' => $cap['child_alive'] ?? null,
            'resolution' => [
                'width' => f13_int($cap['width'] ?? null),
                'height' => f13_int($cap['height'] ?? null),
                'codec' => $cap['codec'] ?? null,
                'profile' => $cap['profile'] ?? null,
                'transport' => $cap['transport'] ?? null,
            ],
            'stream_profile' => $c['stream_profile'] ?? null,
            'time_to_first_frame_s' => f13_num($cap['time_to_first_frame_s'] ?? null),
            'open_attempts' => f13_int($cap['open_attempts'] ?? null),
            'open_failures' => f13_int($cap['open_failures'] ?? null),
            'frame_age_s' => f13_num($c['frame_age_s'] ?? null),
            'last_frame_ts' => f13_num($c['last_frame_ts'] ?? null),
            'events' => f13_int($c['events'] ?? null),
            'crossings' => f13_int($c['crossings'] ?? null),
            'reconnects' => f13_int($c['reconnects'] ?? null),
            'decode_errors' => f13_int($cap['decode_errors'] ?? null),
            'read_failures' => f13_int($cap['read_failures'] ?? null),
            'frames_read' => f13_int($cap['frames_read'] ?? null),
            'dropped' => f13_int($cap['dropped'] ?? null),
            'buffers' => $c['buffer'] ?? null,
            'calidad' => null, 'hq' => null, 'latencia' => null,
        ];
    }
    $total = count($rows);
    $page = max(1, f13_int($filters['page'] ?? null) ?? 1);
    $per = f13_int($filters['per_page'] ?? null) ?? 50;
    $per = max(1, min(200, $per));
    $slice = array_slice($rows, ($page - 1) * $per, $per);
    $out = [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'scope' => 'live', 'generated_at' => $now,
        'freshness' => ['estado' => f13_freshness($status['ts'] ?? null, $now, $freshMax)['estado']],
        'cameras' => $slice, 'total' => $total, 'page' => $page,
        'per_page' => $per,
        'filters' => ['camara' => $camF !== '' ? $camF : null,
                      'estado' => $estF !== '' ? $estF : null],
        'missing_fields' => ['calidad_por_camara', 'hq_por_camara',
                             'latencia_por_camara'],
        'by_camera_available' => false,
    ];
    if (!empty($filters['desde']) || !empty($filters['hasta'])) {
        $out['nota'] = 'filtro_fecha_ignorado_en_live';
    }
    return $out;
}

function f13_normalizar_motivos($status, $local, float $now,
                                array $filters = [],
                                int $freshMax = F13_FRESH_MAX_S): array
{
    $resumen = f13_normalizar_resumen($status, $local, $now, $freshMax);
    $lr = $resumen['loss_reasons'] ?? [];
    $counters = $resumen['counters'] ?? [];
    $camF = trim((string)($filters['camara'] ?? ''));
    $byCam = false;
    $total = ($counters['faces'] ?? null) ? (int)$counters['faces'] : null;
    $ramas = [
        'sin_cara' => 'sin_cara',
        'small_face' => 'discard', 'low_sharpness' => 'discard',
        'low_det_score' => 'discard', 'low_faceness' => 'discard',
        'candidate_pending' => 'defer', 'small_face_existing' => 'defer',
        'accumulating' => 'defer', 'gray_pending' => 'defer',
        'hq_no_disponible' => 'global', 'hq_fuera_de_tiempo' => 'global',
        'saturacion' => 'global', 'pendiente_recuperacion' => 'global',
        'identidad_no_resuelta' => 'global',
    ];
    $rows = [];
    foreach ($ramas as $m => $rama) {
        $val = $lr[$m] ?? null;
        $n = (is_int($val) || is_float($val)) ? $val : null;
        if ($camF !== '' && $n !== null) {
            $n = null; // sin desglose por cámara en status live: no inventar
        }
        $pct = ($n !== null && $total) ? round(100.0 * (float)$n / $total, 2) : null;
        $rows[] = [
            'motivo' => $m, 'rama' => $rama, 'n' => $n, 'pct' => $pct,
            'valor' => is_bool($val) ? $val : $n,
            'fuente' => $lr['fuentes'][$m] ?? null,
        ];
    }
    $missing = $resumen['missing_fields'] ?? [];
    if ($camF !== '') {
        $missing[] = 'by_camera';
    }
    return [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => (string)$local,
        'scope' => 'live', 'generated_at' => $now,
        'freshness' => $resumen['freshness'] ?? null,
        'camara' => $camF !== '' ? $camF : null,
        'by_camera_available' => $byCam, 'motivos' => $rows,
        'por_rama' => [
            'sin_cara' => ['sin_cara'],
            'discard' => ['small_face', 'low_sharpness', 'low_det_score', 'low_faceness'],
            'defer' => ['candidate_pending', 'small_face_existing', 'accumulating', 'gray_pending'],
            'global' => ['hq_no_disponible', 'hq_fuera_de_tiempo', 'saturacion',
                         'pendiente_recuperacion', 'identidad_no_resuelta'],
        ],
        'missing_fields' => array_values(array_unique($missing)),
    ];
}

function f13_foto_ficha(?array $sidecar, ?array $latency = null,
                        ?array $fotoBd = null, ?array $avist = null,
                        string $local = '1'): array
{
    $sc = $sidecar ?? [];
    $fb = $fotoBd ?? [];
    $av = $avist ?? [];
    $lat = $latency ?? [];
    $falt = [];
    $fotoId = $sc['foto_id'] ?? ($av['foto_id'] ?? ($fb['id'] ?? null));
    if ($fotoId === null) {
        $falt['foto_id'] = true;
    }
    $val = static function (array $d, array $keys) {
        foreach ($keys as $k) {
            if (array_key_exists($k, $d) && $d[$k] !== null) {
                return $d[$k];
            }
        }
        return null;
    };
    $nFrames = $val($sc, ['n_frames']);
    if ($nFrames === null) {
        $falt['fotogramas_considerados'] = true;
    }
    $resFinal = $sc['resolucion_facial_final'] ?? null;
    $ow = f13_int($val($fb, ['original_width']));
    $oh = f13_int($val($fb, ['original_height']));
    $pw = f13_int($val($fb, ['processed_width']));
    $ph = f13_int($val($fb, ['processed_height']));
    if ($resFinal === null) {
        $falt['resolucion_facial_final'] = true;
    }
    if ($ow === null || $oh === null) {
        $falt['resolucion_imagen_original'] = true;
    }
    if ($pw === null || $ph === null) {
        $falt['resolucion_imagen_final'] = true;
    }
    $hq = $val($fb, ['generada_hq']);
    $sr = $val($fb, ['sr_applied']);
    $up = $val($fb, ['display_upscaled']);
    $enh = $sc['enhancement'] ?? null;
    if ($hq === null) {
        $falt['tratamientos.generada_hq'] = true;
    }
    if ($sr === null) {
        $falt['tratamientos.sr'] = true;
    }
    if ($up === null) {
        $falt['tratamientos.display_upscaled'] = true;
    }
    if ($enh === null) {
        $falt['tratamientos.adaptativo'] = true;
    }
    if (($sc['n_frames_mfsr'] ?? null) === null) {
        $falt['fotogramas_mfsr'] = true;
    }
    $e2e = f13_num($lat['e2e_s'] ?? null);
    if ($e2e === null) {
        $falt['tiempo_procesamiento_s'] = true;
    }
    if (!array_key_exists('source', $sc)) {
        $falt['origen_stream'] = true;
    }
    $qlabel = $val($fb, ['quality_label']);
    if ($qlabel === null) {
        $falt['calidad.quality_label'] = true;
    }
    $person = $val($sc, ['person']) ?? $val($av, ['person']);
    $verdict = $val($sc, ['verdict']);
    $reason = $val($sc, ['reason']);
    $safeKeys = ['clave', 'generation', 'session_key', 'track_key', 'event_id',
        'local_id', 'camera_id', 'ts', 'capture_ts', 'estado', 'verdict',
        'reason', 'evidence_state', 'evidence_role', 'source', 'n_frames',
        'n_caras', 'mejor_lado_px', 'mejor_nitidez', 'mejor_faceness',
        'pose_mejor', 'calidad', 'p_fiable', 'foto_id', 'rep_key'];
    $sidecarSeguro = [];
    foreach ($safeKeys as $k) {
        if (array_key_exists($k, $sc)) {
            $sidecarSeguro[$k] = $sc[$k];
        }
    }
    $sidecarSeguro['person_cod'] = $person;
    return [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'foto_id' => $fotoId, 'sidecar' => $sidecarSeguro,
        'foto_bd' => [
            'id' => f13_int($fb['id'] ?? null),
            'captured_at' => $fb['captured_at'] ?? null,
            'original_width' => $ow, 'original_height' => $oh,
            'processed_width' => $pw, 'processed_height' => $ph,
            'original_face_width' => f13_int($fb['original_face_width'] ?? null),
            'original_face_height' => f13_int($fb['original_face_height'] ?? null),
            'original_sharpness' => f13_num($fb['original_sharpness'] ?? null),
            'quality_label' => $qlabel,
        ],
        'avistamiento' => [
            'id' => f13_int($av['id'] ?? null),
            'estado' => $av['estado'] ?? null,
            'metodo' => $av['metodo'] ?? null,
            'mejor_lado_px' => f13_num($av['mejor_lado_px'] ?? null),
            'mejor_nitidez' => f13_num($av['mejor_nitidez'] ?? null),
            'mejor_faceness' => f13_num($av['mejor_faceness'] ?? null),
        ],
        'resolucion_facial_original' => f13_num($sc['mejor_lado_px'] ?? null),
        'resolucion_facial_final' => f13_num($resFinal),
        'calidad' => [
            'sharpness' => f13_num($sc['mejor_nitidez'] ?? null),
            'faceness' => f13_num($sc['mejor_faceness'] ?? null),
            'calidad' => f13_num($sc['calidad'] ?? null),
            'p_fiable' => f13_num($sc['p_fiable'] ?? null),
            'quality_label' => $qlabel,
        ],
        'origen_stream' => array_key_exists('source', $sc) ? $sc['source'] : null,
        'tratamientos' => [
            'generada_hq' => f13_int($hq), 'sr_applied' => f13_int($sr),
            'display_upscaled' => f13_int($up),
            'adaptativo' => is_array($enh) ? $enh : null,
        ],
        'fotogramas_considerados' => f13_int($nFrames),
        'fotogramas_mfsr' => f13_int($sc['n_frames_mfsr'] ?? null),
        'metodo_recuperacion' => [
            'verdict' => $verdict, 'reason' => $reason,
            'origen' => array_key_exists('source', $sc) ? $sc['source'] : null,
        ],
        'motivo_no_identificacion' => $person ? null : $reason,
        'tiempo_procesamiento_s' => $e2e,
        'latencia' => ['e2e_s' => $e2e, 'cam' => $lat['cam'] ?? null,
                       'frame_ts' => f13_num($lat['frame_ts'] ?? null)],
        'persona_identificada' => (bool)$person,
        'faltantes' => array_keys($falt),
        'missing_fields' => array_keys($falt),
        'privacidad' => 'solo_agregados',
    ];
}

function f13_serie_buckets(array $eventos, string $metrica, ?float $desde,
                           ?float $hasta, string $bucket = 'hour',
                           ?string $camara = null): array
{
    $okMetricas = ['eventos', 'caras', 'publicadas', 'identificadas', 'latencia_bd'];
    if (!in_array($metrica, $okMetricas, true)) {
        return ['schema_version' => F13_SCHEMA_VERSION, 'metrica' => $metrica,
                'error' => 'metrica_no_permitida', 'buckets' => []];
    }
    if (!in_array($bucket, ['hour', 'day'], true)) {
        $bucket = 'hour';
    }
    $acc = [];
    foreach ($eventos as $ev) {
        if (!is_array($ev)) {
            continue;
        }
        $ts = f13_num($ev['ts'] ?? null);
        if ($ts === null) {
            continue;
        }
        if ($desde !== null && $ts < $desde) {
            continue;
        }
        if ($hasta !== null && $ts > $hasta) {
            continue;
        }
        if ($camara !== null && $camara !== '' &&
                (string)($ev['cam'] ?? $ev['camera_id'] ?? '') !== $camara) {
            continue;
        }
        $fmt = $bucket === 'hour' ? 'Y-m-d H:00' : 'Y-m-d';
        $key = gmdate($fmt, (int)$ts);
        if (!isset($acc[$key])) {
            $acc[$key] = ['ts' => $key, 'valor' => 0.0, 'n' => 0];
        }
        if ($metrica === 'latencia_bd') {
            $v = f13_num($ev['e2e_s'] ?? null);
            if ($v !== null) {
                $acc[$key]['valor'] += $v;
                $acc[$key]['n']++;
            }
        } else {
            $v = f13_num($ev['valor'] ?? null);
            $acc[$key]['valor'] += $v ?? 1.0;
            $acc[$key]['n']++;
        }
    }
    ksort($acc);
    $buckets = [];
    foreach ($acc as $b) {
        $val = $b['valor'];
        if ($metrica === 'latencia_bd') {
            $val = $b['n'] ? $b['valor'] / $b['n'] : null;
        }
        $buckets[] = ['ts' => $b['ts'],
                      'valor' => $val === null ? null : round($val, 3),
                      'n' => $b['n']];
    }
    return ['schema_version' => F13_SCHEMA_VERSION, 'metrica' => $metrica,
            'bucket' => $bucket, 'camara' => $camara ?: null,
            'buckets' => $buckets];
}

/* ------------------------------------------------------------------ cache */

function f13_cache_leer(string $root, $local, float $now,
                        int $ttl = F13_LIVE_TTL_S, ?string $scope = null,
                        ?string $statusPath = null): ?array
{
    $p = f13_cache_path($root, $local);
    if (!is_file($p)) {
        return null;
    }
    $raw = @file_get_contents($p);
    $data = is_string($raw) ? json_decode($raw, true) : null;
    if (!is_array($data)) {
        return null;
    }
    $gen = f13_num($data['generated_at'] ?? null);
    if ($gen === null || ($now - $gen) > $ttl || ($now - $gen) < -5) {
        return null;
    }
    if ($scope !== null && (string)($data['scope'] ?? '') !== $scope) {
        return null;
    }
    if ($statusPath !== null && array_key_exists('status_mtime', $data)) {
        $mt = @filemtime($statusPath);
        if ($mt !== false && (int)$data['status_mtime'] !== (int)$mt) {
            return null;
        }
    }
    return $data;
}

function f13_cache_guardar(string $root, $local, array $data): bool
{
    $p = f13_cache_path($root, $local);
    $dir = dirname($p);
    if (!is_dir($dir) && !@mkdir($dir, 0775, true)) {
        return false;
    }
    $tmp = $p . '.tmp.' . getmypid();
    $json = json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT);
    if ($json === false) {
        return false;
    }
    if (@file_put_contents($tmp, $json) === false) {
        return false;
    }
    if (!@rename($tmp, $p)) {
        @unlink($tmp);
        return false;
    }
    return true;
}

/**
 * Devuelve base cacheada o la construye bajo lock (evita tormentas).
 * $builder debe devolver array con generated_at/scope/...
 */
function f13_con_cache(string $root, $local, float $now, int $ttl,
                       string $scope, ?string $statusPath,
                       callable $builder, ?callable $accept = null): array
{
    $hit = f13_cache_leer($root, $local, $now, $ttl, $scope, $statusPath);
    if ($hit !== null && ($accept === null || $accept($hit))) {
        return $hit;
    }
    $dir = rtrim($root, '/') . '/motor/diagnostics';
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    $lockPath = $dir . '/f13_' . (int)$local . '.lock';
    $fh = @fopen($lockPath, 'c');
    if ($fh) {
        @flock($fh, LOCK_EX);
    }
    try {
        $hit = f13_cache_leer($root, $local, $now, $ttl, $scope, $statusPath);
        if ($hit !== null && ($accept === null || $accept($hit))) {
            return $hit;
        }
        $data = $builder();
        if (is_array($data)) {
            $data['generated_at'] = $data['generated_at'] ?? $now;
            $data['scope'] = $data['scope'] ?? $scope;
            if ($statusPath !== null && is_file($statusPath)) {
                $data['status_mtime'] = (int)@filemtime($statusPath);
            }
            f13_cache_guardar($root, $local, $data);
        }
        return is_array($data) ? $data : [];
    } finally {
        if ($fh) {
            @flock($fh, LOCK_UN);
            @fclose($fh);
        }
    }
}

/* --------------------------------------------------- histórico y serie */

function f13_percentil(array $xs, float $p): ?float
{
    $n = count($xs);
    if ($n === 0) {
        return null;
    }
    sort($xs, SORT_NUMERIC);
    if ($n === 1) {
        return round((float)$xs[0], 3);
    }
    $k = ($n - 1) * $p / 100.0;
    $f = (int)floor($k);
    $c = (int)ceil($k);
    if ($f === $c) {
        return round((float)$xs[$f], 3);
    }
    return round((float)$xs[$f] + ((float)$xs[$c] - (float)$xs[$f]) * ($k - $f), 3);
}

function f13_resumen_valores(array $xs): array
{
    return [
        'n' => count($xs),
        'p50' => f13_percentil($xs, 50),
        'p95' => f13_percentil($xs, 95),
        'max' => $xs ? round(max($xs), 3) : null,
        'avg' => $xs ? round(array_sum($xs) / count($xs), 3) : null,
    ];
}

/** Scan acotado de sidecars del local en rango (solo lectura). */
function f13_hist_escanear(string $root, $local, ?float $desde,
                           ?float $hasta): array
{
    $dir = rtrim($root, '/') . '/motor/avist_sidecar/' . (int)$local;
    $out = [
        'ok' => is_dir($dir), 'leidos' => 0, 'publicadas' => 0,
        'events' => 0, 'faces' => 0, 'identificadas' => 0,
        'sin_cara' => 0, 'estados' => [], 'reasons' => [],
        'discard' => [], 'defer' => [],
        'por_cam' => [], 'event_ids' => [], 'eventos' => [],
    ];
    if (!is_dir($dir)) {
        return $out;
    }
    $files = @glob($dir . '/*.json');
    if (!is_array($files)) {
        return $out;
    }
    if (count($files) > 60000) {
        $files = array_slice($files, -60000);
    }
    foreach ($files as $path) {
        $out['leidos']++;
        $raw = @file_get_contents($path);
        $s = is_string($raw) ? json_decode($raw, true) : null;
        if (!is_array($s)) {
            continue;
        }
        $ts = f13_num($s['ts'] ?? ($s['capture_ts'] ?? null));
        if ($ts === null) {
            continue;
        }
        if ($desde !== null && $ts < $desde) {
            continue;
        }
        if ($hasta !== null && $ts > $hasta) {
            continue;
        }
        $cam = (string)($s['camera_id'] ?? '');
        $estado = (string)($s['estado'] ?? ($s['verdict'] ?? ''));
        $reason = (string)($s['reason'] ?? '');
        $reasonBase = explode(':', $reason)[0];
        $evId = (string)($s['event_id'] ?? '');
        $person = $s['person'] ?? null;
        $lado = f13_num($s['mejor_lado_px'] ?? null);
        $sharp = f13_num($s['mejor_nitidez'] ?? null);
        $out['publicadas']++;
        if ($evId !== '') {
            $out['event_ids'][$evId] = true;
        }
        $out['estados'][$estado] = ($out['estados'][$estado] ?? 0) + 1;
        if ($reasonBase !== '') {
            $out['reasons'][$reasonBase] = ($out['reasons'][$reasonBase] ?? 0) + 1;
        }
        $esCara = ((int)($s['n_caras'] ?? 0) > 0) || ($lado !== null && $lado > 0);
        $esIdent = ($person !== null && $person !== '')
            || in_array($estado, ['asignado', 'tentativo'], true);
        if ($reasonBase === 'sin_cara') {
            $out['sin_cara']++;
        } elseif ($esCara) {
            $out['faces']++;
        }
        if ($esIdent) {
            $out['identificadas']++;
        }
        if (!isset($out['por_cam'][$cam])) {
            $out['por_cam'][$cam] = [
                'publicadas' => 0, 'faces' => 0, 'identificadas' => 0,
                'sin_cara' => 0, 'event_ids' => [], 'lados' => [],
                'sharps' => [], 'reasons' => [], 'estados' => [],
            ];
        }
        $pc = &$out['por_cam'][$cam];
        $pc['publicadas']++;
        if ($evId !== '') {
            $pc['event_ids'][$evId] = true;
        }
        if ($reasonBase === 'sin_cara') {
            $pc['sin_cara']++;
        } elseif ($esCara) {
            $pc['faces']++;
            if ($lado !== null) {
                $pc['lados'][] = $lado;
            }
            if ($sharp !== null) {
                $pc['sharps'][] = $sharp;
            }
        }
        if ($esIdent) {
            $pc['identificadas']++;
        }
        if ($reasonBase !== '') {
            $pc['reasons'][$reasonBase] = ($pc['reasons'][$reasonBase] ?? 0) + 1;
        }
        $pc['estados'][$estado] = ($pc['estados'][$estado] ?? 0) + 1;
        unset($pc);
        $out['eventos'][] = [
            'ts' => $ts, 'cam' => $cam, 'caras' => $esCara ? 1 : 0,
            'publicada' => 1, 'identificada' => $esIdent ? 1 : 0,
            'sin_cara' => $reasonBase === 'sin_cara' ? 1 : 0,
        ];
    }
    $out['events'] = count($out['event_ids']);
    foreach ($out['por_cam'] as $cam => $pc) {
        if ($pc['faces'] > 0 && isset($out['reasons']['small_face'])) {
            // Los motivos por cámara son de los sidecars de esa cámara.
        }
    }
    return $out;
}

/** Latencia `bd` del embudo JSONL en rango -> bloque + eventos. */
function f13_embudo_rango(string $root, $local, ?float $desde, ?float $hasta): array
{
    $path = rtrim($root, '/') . '/motor/logs/embudo_' . (int)$local . '.jsonl';
    $xs = [];
    $eventos = [];
    $porCam = [];
    if (is_file($path)) {
        $fh = @fopen($path, 'r');
        if ($fh) {
            while (($ln = fgets($fh)) !== false) {
                $ln = trim($ln);
                if ($ln === '') {
                    continue;
                }
                $e = json_decode($ln, true);
                if (!is_array($e) || ($e['tipo'] ?? '') !== 'latencia'
                        || ($e['etapa'] ?? '') !== 'bd') {
                    continue;
                }
                $ts = f13_num($e['ts'] ?? null);
                if ($ts === null) {
                    continue;
                }
                if ($desde !== null && $ts < $desde) {
                    continue;
                }
                if ($hasta !== null && $ts > $hasta) {
                    continue;
                }
                $e2e = f13_num($e['e2e_s'] ?? null);
                if ($e2e === null) {
                    continue;
                }
                $xs[] = $e2e;
                $cam = (string)($e['cam'] ?? '');
                if ($cam !== '') {
                    $porCam[$cam][] = $e2e;
                }
                $eventos[] = ['ts' => $ts, 'cam' => $cam, 'e2e_s' => $e2e];
            }
            @fclose($fh);
        }
    }
    return ['resumen' => f13_resumen_valores($xs),
            'por_cam' => array_map('f13_resumen_valores', $porCam),
            'eventos' => $eventos];
}

function f13_base_historico(string $root, $local, ?float $desde, ?float $hasta,
                            float $now): array
{
    $local = (string)$local;
    $h = f13_hist_escanear($root, $local, $desde, $hasta);
    $lat = f13_embudo_rango($root, $local, $desde, $hasta);
    $missing = [];
    $porCam = [];
    foreach ($h['por_cam'] as $cam => $pc) {
        $cam = (string)$cam;
        $porCam[] = [
            'camera_id' => $cam,
            'estado' => null,
            'publicadas' => $pc['publicadas'],
            'eventos' => count($pc['event_ids']),
            'caras' => $pc['faces'],
            'identificaciones' => $pc['identificadas'],
            'sin_cara' => $pc['sin_cara'],
            'mejor_lado_p50' => f13_percentil($pc['lados'], 50),
            'mejor_lado_p90' => f13_percentil($pc['lados'], 90),
            'mejor_nitidez_p50' => f13_percentil($pc['sharps'], 50),
            'motivos' => $pc['reasons'],
            'estados' => $pc['estados'],
            'latencia_bd_p95' => isset($lat['por_cam'][$cam])
                ? (f13_percentil(array_column($lat['por_cam'][$cam], 'p95'), 50)) : null,
            'calidad' => null, 'hq' => null,
        ];
    }
    usort($porCam, static fn($a, $b) => strcmp((string)$a['camera_id'], (string)$b['camera_id']));
    $reasons = $h['reasons'];
    $loss = [
        'sin_cara' => $reasons['sin_cara'] ?? 0,
        'small_face' => $reasons['small_face'] ?? 0,
        'low_sharpness' => $reasons['low_sharpness'] ?? 0,
        'low_det_score' => $reasons['low_det_score'] ?? 0,
        'low_faceness' => $reasons['low_faceness'] ?? 0,
        'candidate_pending' => $reasons['candidate_pending'] ?? 0,
        'small_face_existing' => $reasons['small_face_existing'] ?? 0,
        'accumulating' => $reasons['accumulating'] ?? 0,
        'gray_pending' => $reasons['gray_pending'] ?? 0,
        'hq_no_disponible' => null,
        'hq_fuera_de_tiempo' => null,
        'saturacion' => null,
        'pendiente_recuperacion' => null,
        'identidad_no_resuelta' => $h['publicadas'] - $h['identificadas'],
        'fuentes' => [
            'sin_cara' => 'sidecar.reason=sin_cara',
            'small_face' => 'sidecar.reason',
            'low_sharpness' => 'sidecar.reason',
            'low_det_score' => 'sidecar.reason',
            'low_faceness' => 'sidecar.reason',
            'candidate_pending' => 'sidecar.reason',
            'small_face_existing' => 'sidecar.reason',
            'accumulating' => 'sidecar.reason',
            'gray_pending' => 'sidecar.reason',
        ],
    ];
    foreach (['hq_no_disponible', 'hq_fuera_de_tiempo', 'saturacion',
              'pendiente_recuperacion'] as $mk) {
        $missing['loss_reasons.' . $mk] = true;
    }
    $estado = $h['ok'] ? 'fresh' : 'sin_datos';
    $resumen = [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'scope' => 'historico', 'generated_at' => $now,
        'rango' => ['desde' => $desde, 'hasta' => $hasta],
        'status' => null,
        'freshness' => ['estado' => $estado, 'umbral_s' => F13_HIST_TTL_S,
                        'motivos' => $h['ok'] ? [] : ['sin_sidecars']],
        'health' => null,
        'cameras' => ['configuradas' => count($porCam),
                      'presentes' => count($porCam), 'ok' => null,
                      'degradadas' => null, 'error' => null, 'ausentes' => null],
        'process' => array_merge(f13_proceso_info(), ['threads' => null,
                                                      'capture_max_fps' => null]),
        'counter_scope' => 'historico',
        'counters' => [
            'events_total' => $h['ok'] ? $h['events'] : null,
            'events_kept' => null,
            'processed' => null,
            'faces' => $h['ok'] ? $h['faces'] : null,
            'matches' => $h['ok'] ? $h['identificadas'] : null,
            'provisional' => null, 'reinforced' => null,
            'deferred' => null,
            'discarded' => $h['ok'] ? max(0, $h['faces'] - $h['identificadas']) : null,
            'errors' => null, 'candidate_expired' => null,
            'candidates_active' => null, 'pending' => null,
        ],
        'funnel' => [
            'events' => $h['ok'] ? $h['events'] : null,
            'events_kept' => null,
            'candidates' => ['accepted' => null, 'replaced' => null,
                             'stale' => null, 'shed' => null, 'full' => null],
            'processed' => null,
            'faces' => $h['ok'] ? $h['faces'] : null,
            'faces_conserved' => null,
            'faces_discarded' => null,
            'faces_no_face_events' => $h['ok'] ? $h['sin_cara'] : null,
            'published' => ['applied' => null, 'duplicates' => null,
                            'errors' => null, 'evidence' => null],
            'identificaciones' => [
                'capturas' => $h['ok'] ? $h['identificadas'] : null,
                'personas_unicas' => null,
            ],
        ],
        'latency' => [
            'inference' => null, 'queue_wait' => null, 'frame_age' => null,
            'end_to_end' => null, 'lock_wait_s' => null,
            'bd_e2e' => $lat['resumen'],
        ],
        'loss_reasons' => $loss, 'hq' => null, 'rescue' => null,
        'missing_fields' => [], 'by_camera_available' => true,
        'historico' => [
            'sidecars_leidos' => $h['leidos'],
            'publicadas' => $h['publicadas'],
            'BD' => null,
        ],
    ];
    $missing['funnel.identificaciones.personas_unicas'] = true;
    $missing['historico.BD'] = true;
    $resumen['missing_fields'] = array_keys($missing);
    $camaras = [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'scope' => 'historico', 'generated_at' => $now,
        'rango' => ['desde' => $desde, 'hasta' => $hasta],
        'cameras' => $porCam, 'total' => count($porCam),
        'page' => 1, 'per_page' => 200,
        'missing_fields' => ['estado_live', 'hq_por_camara'],
        'by_camera_available' => true,
    ];
    $motivos = [
        'schema_version' => F13_SCHEMA_VERSION, 'local_id' => $local,
        'scope' => 'historico', 'generated_at' => $now,
        'rango' => ['desde' => $desde, 'hasta' => $hasta],
        'camara' => null, 'by_camera_available' => true,
        'motivos' => [
            ['motivo' => 'sin_cara', 'rama' => 'sin_cara',
             'n' => $loss['sin_cara'], 'pct' => null,
             'fuente' => 'sidecar.reason=sin_cara'],
            ['motivo' => 'small_face', 'rama' => 'discard',
             'n' => $loss['small_face'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'low_sharpness', 'rama' => 'discard',
             'n' => $loss['low_sharpness'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'low_det_score', 'rama' => 'discard',
             'n' => $loss['low_det_score'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'low_faceness', 'rama' => 'discard',
             'n' => $loss['low_faceness'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'candidate_pending', 'rama' => 'defer',
             'n' => $loss['candidate_pending'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'small_face_existing', 'rama' => 'defer',
             'n' => $loss['small_face_existing'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'accumulating', 'rama' => 'defer',
             'n' => $loss['accumulating'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
            ['motivo' => 'gray_pending', 'rama' => 'defer',
             'n' => $loss['gray_pending'], 'pct' => null,
             'fuente' => 'sidecar.reason'],
        ],
        'missing_fields' => $resumen['missing_fields'],
    ];
    return ['generated_at' => $now, 'scope' => 'historico',
            'rango' => ['desde' => $desde, 'hasta' => $hasta],
            'resumen' => $resumen, 'camaras' => $camaras,
            'motivos' => $motivos, 'eventos' => $h['eventos'],
            'lat_eventos' => $lat['eventos']];
}

function f13_serie_historico(string $root, $local, string $metrica,
                             ?float $desde, ?float $hasta,
                             string $bucket = 'hour', ?string $camara = null): array
{
    $h = f13_hist_escanear($root, $local, $desde, $hasta);
    $eventos = [];
    if ($metrica === 'latencia_bd') {
        $lat = f13_embudo_rango($root, $local, $desde, $hasta);
        $eventos = $lat['eventos'];
    } elseif ($metrica === 'eventos') {
        $seen = [];
        foreach ($h['eventos'] as $e) {
            $k = $e['ts'] . '|' . $e['cam'];
            // serie por publicaciones/sidecars: usa cada evento publicado;
            $eventos[] = $e;
        }
    } elseif ($metrica === 'caras') {
        foreach ($h['eventos'] as $e) {
            if (!empty($e['caras'])) {
                $eventos[] = $e;
            }
        }
    } elseif ($metrica === 'identificadas') {
        foreach ($h['eventos'] as $e) {
            if (!empty($e['identificada'])) {
                $eventos[] = $e;
            }
        }
    } else {
        foreach ($h['eventos'] as $e) {
            if (!empty($e['publicada'])) {
                $eventos[] = $e;
            }
        }
    }
    $res = f13_serie_buckets($eventos, $metrica, $desde, $hasta, $bucket, $camara);
    $res['scope'] = 'historico';
    $res['local_id'] = (string)$local;
    $res['rango'] = ['desde' => $desde, 'hasta' => $hasta];
    return $res;
}
