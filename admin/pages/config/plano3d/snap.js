/*
 * snap.js — imán de puntos para la calibración manual del plano 3D.
 *
 * Módulo PURO (sin DOM, sin three.js): recibe la planta de la maqueta y
 * devuelve los vértices «referenciables» (esquinas de muro, jambas de puerta,
 * esquinas de mobiliario, vértices del contorno) y resuelve el más cercano a un
 * clic. Así el usuario no tiene que acertar al píxel: elige la esquina.
 *
 * Uso:
 *   import { candidatosDePlanta, pinchar } from './pages/config/plano3d/snap.js';
 *   const cands = candidatosDePlanta(planta);
 *   const p = pinchar(3.2, 4.1, cands, 0.3);
 */

const num = (v, d = 0) => (Number.isFinite(Number(v)) ? Number(v) : d);

/**
 * Vértices referenciables de una planta.
 * `peso` más alto = se prefiere cuando empatan (jambas y esquinas de muro).
 * @returns {Array<{x:number,z:number,tipo:string,peso:number,nombre:string}>}
 */
export function candidatosDePlanta(planta, opciones = {}) {
  const opts = Object.assign({ mobiliario: true, contorno: true }, opciones);
  const out = [];
  const push = (x, z, tipo, peso, nombre) => {
    const px = num(x), pz = num(z);
    if (!Number.isFinite(px) || !Number.isFinite(pz)) return;
    out.push({ x: px, z: pz, tipo, peso, nombre });
  };

  (planta.muros || []).forEach((m, i) => {
    push(m.x1, m.z1, 'muro', 1.0, 'Esquina de muro ' + (i + 1) + ' (A)');
    push(m.x2, m.z2, 'muro', 1.0, 'Esquina de muro ' + (i + 1) + ' (B)');
  });

  (planta.puertas || []).forEach((p, i) => {
    const ancho = Math.max(0.4, num(p.ancho, 0.9));
    const x = num(p.x), z = num(p.z);
    if (String(p.eje || 'x').toLowerCase() === 'z') {
      push(x, z - ancho / 2, 'jamba', 1.3, 'Jamba de la puerta ' + (i + 1) + ' (A)');
      push(x, z + ancho / 2, 'jamba', 1.3, 'Jamba de la puerta ' + (i + 1) + ' (B)');
    } else {
      push(x - ancho / 2, z, 'jamba', 1.3, 'Jamba de la puerta ' + (i + 1) + ' (A)');
      push(x + ancho / 2, z, 'jamba', 1.3, 'Jamba de la puerta ' + (i + 1) + ' (B)');
    }
  });

  if (opts.contorno) {
    (planta.contorno || []).forEach((p, i) => {
      push(p[0], p[1], 'contorno', 0.9, 'Vértice del contorno ' + (i + 1));
    });
  }

  (planta.salas || []).forEach((s, i) => {
    (s.contorno || []).forEach((p, j) => {
      push(p[0], p[1], 'sala', 0.6, 'Esquina de ' + (s.nombre || 'sala ' + (i + 1)) + ' ' + (j + 1));
    });
  });

  if (opts.mobiliario) {
    (planta.mobiliario || []).forEach((mo, i) => {
      const w = Math.max(0.2, num(mo.w, 0.8));
      const d = Math.max(0.2, num(mo.d, 0.8));
      const x = num(mo.x), z = num(mo.z);
      const g = (num(mo.giro, 0) * Math.PI) / 180;
      const cg = Math.cos(g), sg = Math.sin(g);
      [[-w / 2, -d / 2], [w / 2, -d / 2], [w / 2, d / 2], [-w / 2, d / 2]].forEach(([dx, dz], j) => {
        push(x + dx * cg - dz * sg, z + dx * sg + dz * cg,
          'mueble', 0.5, 'Esquina de ' + (mo.tipo || 'mueble') + ' ' + (i + 1) + ' (' + (j + 1) + ')');
      });
    });
  }

  (planta.escaleras || []).forEach((e, i) => {
    push(e.x0, e.z0, 'escalera', 0.8, 'Escalera ' + (i + 1) + ' (inicio)');
    push(e.x1, e.z1, 'escalera', 0.8, 'Escalera ' + (i + 1) + ' (fin)');
  });

  return out;
}

/**
 * Candidato más cercano dentro de la tolerancia.
 * En caso de empate gana el de mayor peso (jamba antes que muro, muro antes
 * que mobiliario).
 * @returns {{x:number,z:number,tipo:string,peso:number,nombre:string,dist:number}|null}
 */
export function imanar(x, z, candidatos, tolerancia = 0.30) {
  if (!Array.isArray(candidatos) || !candidatos.length) return null;
  let mejor = null;
  for (const c of candidatos) {
    const d = Math.hypot(c.x - x, c.z - z);
    if (d > tolerancia) continue;
    if (!mejor
      || d < mejor.dist - 1e-9
      || (Math.abs(d - mejor.dist) <= 1e-9 && c.peso > mejor.peso)) {
      mejor = Object.assign({}, c, { dist: d });
    }
  }
  return mejor;
}

/**
 * Resuelve un clic: si hay candidato cerca devuelve su posición exacta,
 * si no, el punto tal cual (sin imán).
 * @returns {{x:number,z:number,imanado:boolean,tipo:string,nombre:string}}
 */
export function pinchar(x, z, candidatos, tolerancia = 0.30) {
  const c = imanar(x, z, candidatos, tolerancia);
  if (!c) {
    return { x, z, imanado: false, tipo: 'libre', nombre: '' };
  }
  return { x: c.x, z: c.z, imanado: true, tipo: c.tipo, nombre: c.nombre };
}
