<?php
declare(strict_types=1);
/*
 * F13 — Panel de diagnóstico y embudo (solo lectura).
 * Consume admin/diagnostico_api.php (sesión del panel) y muestra frescura,
 * indicadores, embudo, tabla por cámara y motivos de pérdida. No escribe nada.
 */
?>
<div class="intro-y box p-5 mt-5" id="rf-f13-panel">
    <div class="flex flex-wrap items-center gap-2">
        <div class="font-bold mr-auto">📊 Diagnóstico V3 — embudo y contadores reales</div>
        <span id="rf-f13-freshness" class="text-xs px-2 py-1 rounded border">cargando…</span>
        <button type="button" class="button text-gray-700 dark:text-gray-300 border dark:border-dark-5 shadow-md" onclick="rfF13Cargar()">↻ Recargar</button>
    </div>
    <div class="text-xs text-gray-500 dark:text-gray-600 mt-1">
        Solo lectura sobre la caché/status del motor. Datos ausentes se muestran como «n/d» (nunca 0 inventado).
        Ventana del proceso desde el último reinicio; no se mezcla con histórico.
    </div>
    <div id="rf-f13-error" class="text-sm text-red-600 mt-2 hidden"></div>
    <div id="rf-f13-cards" class="grid grid-cols-2 md:grid-cols-4 gap-3 mt-4"></div>
    <div class="mt-5">
        <div class="font-semibold">Embudo de pérdidas</div>
        <div id="rf-f13-funnel" class="text-sm mt-2"></div>
    </div>
    <div class="mt-5">
        <div class="font-semibold">Tabla por cámara (scope live)</div>
        <div class="overflow-auto mt-2">
            <table class="table table-report table-report--bordered w-full text-sm">
                <thead><tr>
                    <th>Cám</th><th>Estado</th><th>FPS</th><th>Eventos</th><th>Edad frame</th>
                    <th>Reconn</th><th>Errores</th><th>Calidad</th><th>HQ</th><th>Latencia</th>
                </tr></thead>
                <tbody id="rf-f13-camaras"></tbody>
            </table>
        </div>
    </div>
    <div class="mt-5">
        <div class="font-semibold">Motivos de pérdida (discard / defer / sin cara)</div>
        <div id="rf-f13-motivos" class="text-sm mt-2"></div>
    </div>
</div>
<script>
(function () {
    function el(id) { return document.getElementById(id); }
    function txt(v) { return (v === null || v === undefined) ? 'n/d' : String(v); }
    function esc(v) { return String(v).replace(/[&<>"']/g, function (c) { return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]; }); }
    function card(label, value, sub) {
        return '<div class="border rounded p-3"><div class="text-xs text-gray-500">' + esc(label) + '</div>' +
               '<div class="text-xl font-semibold">' + esc(txt(value)) + '</div>' +
               (sub ? '<div class="text-xs text-gray-500">' + esc(sub) + '</div>' : '') + '</div>';
    }
    window.rfF13Cargar = function () {
        var base = 'diagnostico_api.php?scope=live&accion=';
        Promise.all([
            fetch(base + 'resumen').then(function (r) { return r.json(); }),
            fetch(base + 'camaras&per_page=200').then(function (r) { return r.json(); }),
            fetch(base + 'motivos').then(function (r) { return r.json(); })
        ]).then(function (res) {
            var r = res[0] || {}, c = res[1] || {}, m = res[2] || {};
            var f = r.freshness || {};
            var badge = el('rf-f13-freshness');
            badge.textContent = 'frescura: ' + txt(f.estado) + ' (umbral ' + txt(f.umbral_s) + 's)';
            var err = el('rf-f13-error');
            if (r.error) { err.textContent = String(r.error); err.classList.remove('hidden'); } else { err.classList.add('hidden'); }
            var ct = r.counters || {}, cam = r.cameras || {}, h = r.health || {};
            el('rf-f13-cards').innerHTML = [
                card('Salud', h.state, 'captura: ' + txt(h.capture_state)),
                card('Cámaras', txt(cam.presentes) + ' / ' + txt(cam.configuradas), 'ok ' + txt(cam.ok) + ' · deg ' + txt(cam.degradadas) + ' · err ' + txt(cam.error)),
                card('Eventos', ct.events_total, 'conservados: ' + txt(ct.events_kept)),
                card('Caras detectadas', ct.faces, 'procesadas: ' + txt(ct.processed)),
                card('Identificaciones', ct.matches, 'provisional: ' + txt(ct.provisional)),
                card('Diferidas', ct.deferred, 'descartadas: ' + txt(ct.discarded)),
                card('Caducados', ct.candidate_expired, 'activos: ' + txt(ct.candidates_active)),
                card('Pendientes', ct.pending, 'errores: ' + txt(ct.errors))
            ].join('');
            var fun = r.funnel || {};
            var cc = fun.candidates || {};
            var at = r.attempts || {};
            var tr = r.trace || {};
            var ac = at.counters || {};
            function atc(k) { return (ac[k] === null || ac[k] === undefined) ? 'n/d' : ac[k]; }
            el('rf-f13-funnel').innerHTML =
                '<div>Eventos: <b>' + esc(txt(fun.events)) + '</b> · con evidencia: ' + esc(txt(fun.events_kept)) +
                ' · candidatos: ' + esc(txt(cc.accepted)) + ' (reemplazados ' + esc(txt(cc.replaced)) + ', stale ' + esc(txt(cc.stale)) + ')</div>' +
                '<div>Inferencias (histórico): <b>' + esc(txt(fun.processed)) + '</b> · inferencia real (M2): <b>' +
                esc(txt(at.inferences_real)) + '</b> · fallo posterior: ' + esc(txt(at.post_failure)) +
                ' · caras: ' + esc(txt(fun.faces)) +
                ' · conservadas: ' + esc(txt(fun.faces_conserved)) + ' · descartadas: ' + esc(txt(fun.faces_discarded)) +
                ' · sin cara (evento): ' + esc(txt(fun.faces_no_face_events)) + '</div>' +
                '<div>Intentos: ok_caras ' + esc(atc('detector_ok_faces')) + ' · ok_vacío ' + esc(atc('detector_ok_empty')) +
                ' · stale ' + esc(atc('stale')) + ' · fuera_de_orden ' + esc(atc('out_of_order')) +
                ' · sin_fotograma ' + esc(atc('missing_frame')) + ' · decode_error ' + esc(atc('decode_error')) +
                ' · detector_error ' + esc(atc('detector_error')) + ' · sombra ' + esc(atc('shadow')) +
                ' · rechazado ' + esc(atc('rejected')) + '</div>' +
                '<div>Eventos con inferencia real: <b>' + esc(txt(tr.eventos_con_inferencia_real)) +
                '</b> · sin inferencia: ' + esc(txt(tr.eventos_sin_inferencia)) +
                ' · pendientes recuperación: ' + esc(txt(tr.eventos_pendientes_recuperacion)) +
                ' · sin resolver: ' + esc(txt(tr.eventos_sin_resolver)) +
                ' · liberaciones sin inferencia: ' + esc(txt(tr.liberaciones_sin_inferencia)) + '</div>' +
                '<div>Identificaciones (capturas): <b>' + esc(txt((fun.identificaciones || {}).capturas)) +
                '</b> · personas únicas: ' + esc(txt((fun.identificaciones || {}).personas_unicas)) + '</div>';
            var rows = c.cameras || [];
            el('rf-f13-camaras').innerHTML = rows.map(function (x) {
                var res = x.resolution || {};
                return '<tr>' +
                    '<td>' + esc(x.camera_id) + '</td><td>' + esc(txt(x.estado)) + '</td>' +
                    '<td>' + esc(txt(x.processed_fps_60s)) + '</td><td>' + esc(txt(x.events)) + '</td>' +
                    '<td>' + esc(txt(x.frame_age_s)) + '</td><td>' + esc(txt(x.reconnects)) + '</td>' +
                    '<td>' + esc(txt(x.decode_errors)) + '/' + esc(txt(x.read_failures)) + '</td>' +
                    '<td>' + esc(txt(x.calidad)) + '</td><td>' + esc(txt(x.hq)) + '</td>' +
                    '<td>' + esc(txt(x.latencia)) + '</td></tr>';
            }).join('') || '<tr><td colspan="10">Sin filas</td></tr>';
            var mot = m.motivos || [];
            el('rf-f13-motivos').innerHTML = mot.map(function (x) {
                return '<span class="inline-block mr-4 mb-1">' + esc(x.rama) + ' / <b>' + esc(x.motivo) + '</b>: ' +
                    esc(txt(x.n)) + (x.pct !== null && x.pct !== undefined ? ' (' + esc(x.pct) + '%)' : '') + '</span>';
            }).join('');
        }).catch(function (e) {
            var err = el('rf-f13-error');
            err.textContent = 'No se pudo consultar diagnostico_api.php: ' + e;
            err.classList.remove('hidden');
        });
    };
    window.rfF13Cargar();
})();
</script>
