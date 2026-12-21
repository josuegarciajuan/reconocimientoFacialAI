// Pruebas en node de las reglas puras del banco de pose (/rf/lab/assets/bench.js).
// Uso: node check_bench_js.js [ruta/bench.js]   -> JSON {ok, checks} o {ok:false,error}
const path = require('path');
const file = process.argv[2] || path.join(__dirname, '..', 'src', 'josvision_lab', 'labui', 'bench.js');
const B = require(path.resolve(file));

const checks = [];
function ok(name, cond) {
  if (!cond) {
    console.log(JSON.stringify({ ok: false, error: name, checks: checks.length }));
    process.exit(1);
  }
  checks.push(name);
}

// --- lados anatómicos -------------------------------------------------------
ok('left_wrist es left', B.JOINTS.left_wrist === 15 && B.sideOf(15) === 'left');
ok('right_wrist es right', B.JOINTS.right_wrist === 16 && B.sideOf(16) === 'right');
ok('nose es center', B.sideOf(B.JOINTS.nose) === 'center');
ok('etiquetas IZQ/DER', B.sideLabel(11) === 'IZQ' && B.sideLabel(12) === 'DER' && B.sideLabel(0) === '');
ok('17 articulaciones del cuerpo', B.CORE.length === 17);

// --- escena sintética por fases (bucle de 7 s) ------------------------------
function sceneAt(t) { return B.classifyScene(B.syntheticFrame(t).poses); }
ok('t=0.5 de pie -> ok', sceneAt(0.5).status === 'ok' && sceneAt(0.5).persons === 1);
ok('t=1.5 brazo derecho -> ok', sceneAt(1.5).status === 'ok');
ok('t=2.5 brazo izquierdo -> ok', sceneAt(2.5).status === 'ok');
ok('t=3.5 nadie -> no_subject', sceneAt(3.5).status === 'no_subject' && sceneAt(3.5).reason === 'no_subject');
ok('t=4.5 dos personas -> multiple_persons', sceneAt(4.5).reason === 'multiple_persons' && sceneAt(4.5).persons === 2);
ok('t=5.5 cuerpo pequeño -> body_cut', sceneAt(5.5).reason === 'body_cut');
ok('t=6.5 baja confianza -> low_quality', sceneAt(6.5).reason === 'low_quality');
ok('bucle: t=7.5 vuelve a ok', sceneAt(7.5).status === 'ok');

// Brazo derecho levantado: la muñeca DERECHA (16) sube por encima del hombro DERECHO (12);
// la muñeca IZQUIERDA (15) no se mueve. El lado es anatómico, no de pantalla.
const right = B.syntheticFrame(1.5).poses[0];
const stand = B.syntheticFrame(0.5).poses[0];
ok('brazo derecho: wrist 16 sube', right[16].y < right[12].y && right[16].y < stand[16].y);
ok('brazo derecho: wrist 15 quieta', right[15].y === stand[15].y);
const left = B.syntheticFrame(2.5).poses[0];
ok('brazo izquierdo: wrist 15 sube', left[15].y < left[11].y && left[15].y < stand[15].y);
ok('brazo izquierdo: wrist 16 quieta', left[16].y === stand[16].y);

// --- casos construidos a mano ----------------------------------------------
function blank() { const p = []; for (let i = 0; i < 33; i++) p.push({ x: 0.5, y: 0.5, z: 0, visibility: 0.9, presence: 0.9 }); return p; }
ok('sin poses -> no_subject', B.classifyScene([]).reason === 'no_subject');
ok('sin lista -> no_subject', B.classifyScene(null).reason === 'no_subject');

const base = B.syntheticFrame(0.5).poses[0];
const edge = JSON.parse(JSON.stringify(base));
edge[28].y = 0.995;
ok('punto en el borde -> body_cut', B.classifyScene([edge]).reason === 'body_cut');

const cut = JSON.parse(JSON.stringify(base));
Object.keys(cut).forEach(i => { cut[i].y = 0.4 + (cut[i].y - 0.12) * 0.1; });
ok('cuerpo < 30 % -> body_cut', B.classifyScene([cut]).reason === 'body_cut');

const blurry = JSON.parse(JSON.stringify(base));
Object.keys(blurry).forEach(i => { blurry[i].visibility = 0.2; });
ok('visibilidad media < 0.5 -> low_quality', B.classifyScene([blurry]).reason === 'low_quality');

const hidden = JSON.parse(JSON.stringify(base));
Object.keys(hidden).forEach(i => { hidden[i].visibility = 0; });
ok('persona sin puntos fiables -> low_quality', B.classifyScene([hidden]).reason === 'low_quality');

ok('dos poses -> multiple_persons', B.classifyScene([base, base]).reason === 'multiple_persons');
ok('relieve q=0.5: 0.4 no fiable, 0.5 fiable', B.reliable({ visibility: 0.4 }) === false && B.reliable({ visibility: 0.5 }) === true);
const rc = B.reliableCount(base);
ok('reliableCount 17/17 en escena válida', rc.reliable === 17 && rc.total === 17);
const rcBad = B.reliableCount(blurry);
ok('reliableCount 0/17 en baja confianza', rcBad.reliable === 0);

// --- catálogo de cámaras RF/Ojos -------------------------------------------
ok('clave de cámara incluye instancia', B.cameraKey('rf', '7') === 'rf:7' && B.cameraKey('ojos', '7') === 'ojos:7');
ok('etiqueta con nombre e id', B.cameraLabel({ id: '12', name: 'Pasillo' }) === 'Pasillo — cámara 12');
const mixed = B.normalizeCameras('rf', {
  instance: 'laboral',
  cameras: [
    { id: '3', name: 'Entrada', live_url: '/rf/live?id=3&token=abc' },
    { id: '3', name: 'Duplicada', live_url: '/rf/live?id=3' },
    { id: '4', name: 'Sin URL buena', live_url: 'rtsp://usuario:clave@cam/x' },
    { id: '', name: 'Sin id', live_url: '/rf/live?id=' },
    { id: '5', name: '', live_url: '/ojos/live?id=5' }
  ]
});
ok('normaliza solo cámaras válidas', mixed.length === 2);
ok('descarta URL absoluta/RTSP y duplicados', mixed.every(c => c.live_url.indexOf('rtsp:') < 0 && c.id !== '4'));
ok('nombre por defecto si falta', mixed[1].id === '5' && mixed[1].name === 'Cámara 5');
ok('clave de cámara normalizada', mixed[0].key === 'rf:3' && mixed[0].instance === 'laboral');
const ojosSameId = B.normalizeCameras('ojos', {
  instance: 'ojos',
  cameras: [{ id: '3', name: 'Oficina', live_url: '/ojos/live?id=3&token=t' }]
});
ok('el mismo id en Ojos tiene clave distinta', ojosSameId[0].key === 'ojos:3' && ojosSameId[0].key !== mixed[0].key);
ok('respuesta sin lista -> vacío', B.normalizeCameras('rf', null).length === 0 && B.normalizeCameras('rf', {}).length === 0);

// --- último fotograma y latencia -------------------------------------------
ok('latestUrl conserva prefijo y token', B.latestUrl('/rf/live?id=3&token=abc') === '/rf/live/latest?id=3&token=abc');
ok('latestUrl en ojos', B.latestUrl('/ojos/live?id=3&token=abc') === '/ojos/live/latest?id=3&token=abc');
ok('latestUrl idempotente', B.latestUrl('/rf/live/latest?id=3') === '/rf/live/latest?id=3');
const mixedLatest = B.normalizeCameras('rf', {
  cameras: [{ id: '7', name: 'Lab', live_url: '/rf/live?id=7&token=abc' }]
});
ok('normalizeCameras añade latest_url', mixedLatest[0].latest_url === '/rf/live/latest?id=7&token=abc');
const sl = B.summarizeLatency([10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150, 160, 170, 180, 190, 200]);
ok('summarizeLatency p50/p95/max', sl.n === 20 && sl.p50 === 100 && sl.p95 === 190 && sl.max === 200);
ok('summarizeLatency vacío', B.summarizeLatency([]).n === 0);
ok('latencia medible aún no aprobada', B.latencyVerdict({ ages: [10, 12, 11] }).measuring === true);
ok('latencia estable ok', B.latencyVerdict({ ages: Array(20).fill(20) }).ok === true);
ok('latencia alta no ok', B.latencyVerdict({ ages: Array(20).fill(150) }).high === true && B.latencyVerdict({ ages: Array(20).fill(150) }).ok === false);
ok('latencia creciente se detecta', B.latencyVerdict({ ages: [...Array(10).fill(20), ...Array(10).fill(200)] }).accumulating === true);
ok('latencia creciente etiqueta', B.latencyVerdict({ ages: [...Array(10).fill(20), ...Array(10).fill(200)] }).label === 'LATENCIA ACUMULÁNDOSE');

// --- brazos y gestos (G2) ---------------------------------------------------
const raisedPose = B.syntheticFrame(1.5).poses[0];
const standPose = B.syntheticFrame(0.5).poses[0];
const am = B.armMetrics(raisedPose, { aspect: 16 / 9 });
ok('armMetrics brazo derecho raised', am.right.usable && am.right.cls === 'raised');
ok('armMetrics brazo izquierdo lowered', am.left.usable && am.left.cls === 'lowered');
const amStand = B.armMetrics(standPose, { aspect: 16 / 9 });
ok('armMetrics de pie ambos lowered', amStand.left.cls === 'lowered' && amStand.right.cls === 'lowered');
const tr = B.createArmTracker();
tr.update(raisedPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
const mid = tr.update(raisedPose, 80, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('gesto en curso aún no confirmado', mid.right.phase === 'rising' && mid.right.confirmed === false);
const confirmed = tr.update(raisedPose, 170, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('gesto confirmado tras 150 ms', confirmed.right.phase === 'raised' && confirmed.right.confirmed === true);
ok('evento confirmed emitido', confirmed.events.some(e => e.side === 'right' && e.phase === 'confirmed'));
tr.update(standPose, 300, { scene: { status: 'ok' }, aspect: 16 / 9 });
const closed = tr.update(standPose, 550, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('gesto cerrado al bajar', closed.events.some(e => e.side === 'right' && e.phase === 'closed' && e.reason === 'released'));
const brief = B.createArmTracker();
brief.update(raisedPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
brief.update(standPose, 100, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('gesto breve no se confirma', brief.events().length === 0);
const lost = B.createArmTracker();
lost.update(raisedPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
lost.update(raisedPose, 200, { scene: { status: 'ok' }, aspect: 16 / 9 });
const lostNow = lost.update([], 420, { scene: { status: 'no_subject', reason: 'no_subject' } });
ok('pérdida de señal cierra interrumpido', lostNow.events.some(e => e.phase === 'closed' && e.reason === 'subject_lost'));

// --- RT-00/19.9: paridad con arms.py (canónico) -----------------------------
// Una muestra no utilizable NO anula lastValid: el hueco > 250 ms cierra el episodio.
const gap = B.createArmTracker();
gap.update(raisedPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
gap.update(raisedPose, 200, { scene: { status: 'ok' }, aspect: 16 / 9 });
function hiddenWrist(pose) {
  const copy = JSON.parse(JSON.stringify(pose));
  copy[16] = { x: 0.5, y: 0.5, z: 0, visibility: 0.1, presence: 0.1 };
  return copy;
}
const unusable1 = gap.update(hiddenWrist(raisedPose), 300, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('sin muñeca no se cierra como released', !unusable1.events.some(e => e.phase === 'closed'));
ok('sin muñeca no se declara brazo bajado', unusable1.right.metrics.usable === false);
const unusable2 = gap.update(hiddenWrist(raisedPose), 500, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('hueco > 250 ms cierra con signal_lost', unusable2.events.some(e => e.phase === 'closed' && e.side === 'right' && e.reason === 'signal_lost'));
ok('el cierre por hueco no es released', !unusable2.events.some(e => e.reason === 'released'));
const gap2 = B.createArmTracker();
gap2.update(raisedPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
gap2.update(raisedPose, 200, { scene: { status: 'ok' }, aspect: 16 / 9 });
const gapTick = gap2.tick(600);
ok('tick sin muestras cierra por signal_lost', gapTick.events.some(e => e.phase === 'closed' && e.reason === 'signal_lost'));

// Eventos bilaterales
const bothTracker = B.createArmTracker();
const bothPose = (() => {
  const p = JSON.parse(JSON.stringify(standPose));
  p[13] = { x: 0.34, y: 0.22, z: 0, visibility: 0.95, presence: 0.95 };
  p[15] = { x: 0.36, y: 0.07, z: 0, visibility: 0.95, presence: 0.95 };
  p[14] = { x: 0.66, y: 0.22, z: 0, visibility: 0.95, presence: 0.95 };
  p[16] = { x: 0.64, y: 0.07, z: 0, visibility: 0.95, presence: 0.95 };
  return p;
})();
bothTracker.update(bothPose, 0, { scene: { status: 'ok' }, aspect: 16 / 9 });
const bothConfirmed = bothTracker.update(bothPose, 200, { scene: { status: 'ok' }, aspect: 16 / 9 });
ok('arms.raised_both confirmado', bothConfirmed.events.some(e => e.type === 'arms.raised_both' && e.phase === 'confirmed' && e.side === 'both'));
ok('arms.raised_both abierto', bothConfirmed.bothOpen === true);
const bothClosed = bothTracker.update(standPose, 300, { scene: { status: 'ok' }, aspect: 16 / 9 });
const bothClosed2 = bothTracker.update(standPose, 550, { scene: { status: 'ok' }, aspect: 16 / 9 });
const allBoth = bothClosed.events.concat(bothClosed2.events);
ok('arms.raised_both cerrado', allBoth.some(e => e.type === 'arms.raised_both' && e.phase === 'closed'));

// --- RT-10: veredicto de latencia con FPS analizados y diagnosticos ---------
const slave = B.latencyVerdict({ ages: Array(20).fill(20) });
ok('sin analyzedFps el veredicto previo se conserva', slave.ok === true && slave.profileOk === null);
const slowInference = B.latencyVerdict({ ages: Array(20).fill(20), analyzedFps: 5, minAnalyzedFps: 20 });
ok('vídeo fluido con inferencia lenta NO es tiempo real', slowInference.ok === false && slowInference.profileOk === false && slowInference.label === 'PERFIL INCUMPLIDO');
const fastAnalysis = B.latencyVerdict({ ages: Array(20).fill(20), analyzedFps: 25, minAnalyzedFps: 20 });
ok('percepción suficiente -> tiempo real', fastAnalysis.ok === true && fastAnalysis.label === 'Tiempo real');
const diags = B.diagnoseClient({
  source: { measuredFps: 1.5, timingKnown: false },
  processing: { analyzedFps: 1.5, inferenceP95Ms: 300 },
  latency: { ages: Array(20).fill(20) },
  profile: B.GENERAL_REALTIME_PROFILE,
  sync: { presentedFrameSeq: 10, analyzedFrameSeq: 9 }
});
const codes = diags.map(d => d.code);
ok('diagnóstico fps bajo', codes.indexOf('SOURCE_FPS_TOO_LOW') >= 0);
ok('diagnóstico reloj desconocido', codes.indexOf('SOURCE_TIMING_UNKNOWN') >= 0);
ok('diagnóstico inferencia lenta', diags.some(d => d.code === 'INFERENCE_TOO_SLOW' && d.confirmed));
ok('diagnóstico desfase imagen-resultado', codes.indexOf('FRAME_RESULT_MISMATCH') >= 0);
ok('diagnóstico perfil incumplido', diags.some(d => d.code === 'PROFILE_NOT_SATISFIED' && d.confirmed));
const measuringDiags = B.diagnoseClient({ source: {}, processing: {}, latency: { ages: [] }, profile: B.GENERAL_REALTIME_PROFILE });
ok('sin muestras no confirma incumplimiento', measuringDiags.some(d => d.code === 'PROFILE_NOT_SATISFIED' && d.confirmed === false));

console.log(JSON.stringify({ ok: true, checks: checks.length, file }));
