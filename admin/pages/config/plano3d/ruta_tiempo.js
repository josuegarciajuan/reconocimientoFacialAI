/*
 * plano3d/ruta_tiempo.js — Interpolación temporal pura de una ruta3d.
 * Sin dependencias (testeable en Node). La usa reproductor_ruta.js.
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
