/*
 * plano3d/ruta_tiempo.js — Interpolación temporal pura de una ruta3d.
 * Sin dependencias (testeable en Node). La usa reproductor_ruta.js y el
 * reproductor 2D de admin/pages/rutas/javascript.php replica la misma idea.
 */

/** Posición interpolada en la ruta para el instante t (epoch, segundos). */
export function posicionEnRuta(camino, t) {
  if (!Array.isArray(camino) || camino.length === 0) return null;
  const n = camino.length;
  if (n === 1) {
    return { x: +camino[0].x, z: +camino[0].z, cota: +camino[0].cota || 0, dx: 0, dz: 0, idx: 0, frac: 0 };
  }
  const t0 = +camino[0].t;
  const tn = +camino[n - 1].t;
  let tt = +t;
  if (!isFinite(tt) || tt <= t0) tt = t0;
  if (tt >= tn) tt = tn;
  let i = 0;
  for (i = 0; i < n - 1; i++) {
    if (tt >= +camino[i].t && tt <= +camino[i + 1].t) break;
  }
  if (i >= n - 1) i = n - 2;
  const A = camino[i];
  const B = camino[i + 1];
  const ta = +A.t;
  const tb = +B.t;
  const f = tb > ta ? (tt - ta) / (tb - ta) : 1;
  const x = +A.x + (+B.x - +A.x) * f;
  const z = +A.z + (+B.z - +A.z) * f;
  const cota = (+A.cota || 0) + ((+B.cota || 0) - (+A.cota || 0)) * f;
  return { x, z, cota, dx: +B.x - +A.x, dz: +B.z - +A.z, idx: i, frac: f };
}

/**
 * Convierte una fecha ('Y-m-d H:i:s', ISO) o un epoch numérico a epoch en
 * segundos. Devuelve null si no es válida.
 */
export function epochDeFecha(valor) {
  if (valor === null || valor === undefined || valor === '') return null;
  if (typeof valor === 'number') return isFinite(valor) ? valor : null;
  const s = String(valor).trim();
  if (s === '' || s.startsWith('0000-00-00')) return null;
  if (/^\d+(\.\d+)?$/.test(s)) {
    const n = +s;
    return isFinite(n) ? n : null;
  }
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (m) {
    const d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0));
    const t = d.getTime() / 1000;
    return isFinite(t) ? t : null;
  }
  const t = Date.parse(s);
  return isFinite(t) ? t / 1000 : null;
}

/** Rango temporal {ini, fin} (epoch en segundos) de un evento de ruta. */
export function rangoEvento(evento) {
  if (!evento || typeof evento !== 'object') return null;
  const tipo = String(evento.tipo || '');
  if (tipo === 'estancia') {
    const ini = epochDeFecha(evento.inicio ?? evento.t_ini ?? evento.instante ?? evento.t);
    if (ini === null) return null;
    const finRaw = epochDeFecha(evento.fin ?? evento.t_fin ?? evento.inicio ?? evento.instante ?? evento.t);
    return { ini, fin: (finRaw !== null && finRaw >= ini) ? finRaw : ini };
  }
  if (tipo === 'cruce') {
    const t = epochDeFecha(evento.instante ?? evento.inicio ?? evento.t);
    if (t === null) return null;
    return { ini: t, fin: t };
  }
  const ini = epochDeFecha(evento.inicio ?? evento.instante ?? evento.t);
  if (ini === null) return null;
  const finRaw = epochDeFecha(evento.fin ?? evento.inicio ?? evento.instante ?? evento.t);
  return { ini, fin: (finRaw !== null && finRaw >= ini) ? finRaw : ini };
}

/** Epoch (segundos) en que empieza un evento, o null. */
export function inicioEvento(evento) {
  const r = rangoEvento(evento);
  return r ? r.ini : null;
}

/**
 * Evento que está ocurriendo EXACTAMENTE en el instante t:
 *   - estancia: [inicio, fin] inclusivo;
 *   - cruce: instante ± toleranciaCruce segundos.
 * Devuelve el índice del evento o -1 si en t no hay ninguno.
 */
export function eventoEnInstante(eventos, t, toleranciaCruce = 1) {
  if (!Array.isArray(eventos) || !eventos.length) return -1;
  const tt = +t;
  if (!isFinite(tt)) return -1;
  let best = -1;
  let bestIni = -Infinity;
  for (let i = 0; i < eventos.length; i++) {
    const r = rangoEvento(eventos[i]);
    if (!r) continue;
    const holgura = String(eventos[i].tipo || '') === 'cruce' ? Math.max(0, +toleranciaCruce || 0) : 0;
    if (tt >= r.ini - holgura && tt <= r.fin + holgura) {
      if (r.ini > bestIni) {
        best = i;
        bestIni = r.ini;
      }
    }
  }
  return best;
}

/**
 * Evento "actual" para la línea de tiempo: el exacto si lo hay; si el monigote
 * está desplazándose entre eventos, el último que empezó antes de t. -1 si t es
 * anterior al primer evento.
 */
export function indiceEventoActual(eventos, t, toleranciaCruce = 1) {
  const exacto = eventoEnInstante(eventos, t, toleranciaCruce);
  if (exacto >= 0) return exacto;
  if (!Array.isArray(eventos)) return -1;
  const tt = +t;
  if (!isFinite(tt)) return -1;
  let idx = -1;
  let best = -Infinity;
  for (let i = 0; i < eventos.length; i++) {
    const ini = inicioEvento(eventos[i]);
    if (ini === null) continue;
    if (ini <= tt && ini >= best) {
      idx = i;
      best = ini;
    }
  }
  return idx;
}

/** Índice del siguiente evento cuyo inicio es posterior a t, o -1. */
export function eventoSiguiente(eventos, t, eps = 0.5) {
  if (!Array.isArray(eventos)) return -1;
  const tt = +t;
  if (!isFinite(tt)) return -1;
  const margen = Math.max(0, +eps || 0);
  let idx = -1;
  let best = Infinity;
  for (let i = 0; i < eventos.length; i++) {
    const ini = inicioEvento(eventos[i]);
    if (ini === null) continue;
    if (ini > tt + margen && ini < best) {
      best = ini;
      idx = i;
    }
  }
  return idx;
}

/** Índice del evento anterior cuyo inicio es anterior a t, o -1. */
export function eventoAnterior(eventos, t, eps = 0.5) {
  if (!Array.isArray(eventos)) return -1;
  const tt = +t;
  if (!isFinite(tt)) return -1;
  const margen = Math.max(0, +eps || 0);
  let idx = -1;
  let best = -Infinity;
  for (let i = 0; i < eventos.length; i++) {
    const ini = inicioEvento(eventos[i]);
    if (ini === null) continue;
    if (ini < tt - margen && ini > best) {
      best = ini;
      idx = i;
    }
  }
  return idx;
}

/**
 * Detecta los tramos del camino densificado que van directos de un evento al
 * siguiente sin puntos intermedios (trayecto no dibujado / recta).
 * @returns {Array<{a:number,b:number,distancia:number}>} índices en `camino`
 */
export function tramosDirectos(camino, eventos, tolDist = 0.05) {
  if (!Array.isArray(camino) || camino.length < 2) return [];
  if (!Array.isArray(eventos) || eventos.length < 2) return [];
  const indices = [];
  let cursor = 0;
  for (let k = 0; k < eventos.length; k++) {
    const ev = eventos[k];
    if (!ev || typeof ev !== 'object') continue;
    const t = +ev.t;
    if (!isFinite(t) || !isFinite(+ev.x) || !isFinite(+ev.z)) continue;
    let found = -1;
    for (let i = cursor; i < camino.length; i++) {
      const p = camino[i];
      if (Math.abs(+p.t - t) <= 1
        && Math.abs(+p.x - +ev.x) < 1e-3
        && Math.abs(+p.z - +ev.z) < 1e-3) {
        found = i;
        break;
      }
    }
    if (found < 0) {
      for (let i = 0; i < camino.length; i++) {
        const p = camino[i];
        if (Math.abs(+p.t - t) <= 1
          && Math.abs(+p.x - +ev.x) < 1e-3
          && Math.abs(+p.z - +ev.z) < 1e-3) {
          found = i;
          break;
        }
      }
    }
    if (found >= 0) {
      indices.push(found);
      if (found > cursor) cursor = found;
    }
  }
  const out = [];
  const vistos = new Set();
  const tol = Math.max(0, +tolDist || 0);
  for (let k = 0; k < indices.length - 1; k++) {
    const a = indices[k];
    const b = indices[k + 1];
    if (b !== a + 1) continue;
    const d = Math.hypot(+camino[b].x - +camino[a].x, +camino[b].z - +camino[a].z);
    if (d <= tol) continue;
    const key = a + ':' + b;
    if (vistos.has(key)) continue;
    vistos.add(key);
    out.push({ a, b, distancia: d });
  }
  return out;
}
