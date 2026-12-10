/*
 * plano3d_snap.test.mjs — tests del imán de la calibración 3D.
 *
 * Ejecutar:  node --test tests/js/
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import { candidatosDePlanta, imanar, pinchar } from '../../admin/pages/config/plano3d/snap.js';

const PLANTA = {
  contorno: [[0, 0], [10, 0], [10, 6], [0, 6]],
  muros: [
    { x1: 0, z1: 3, x2: 4, z2: 3 },
    { x1: 5, z1: 3, x2: 10, z2: 3 },
  ],
  puertas: [{ x: 4.5, z: 3, ancho: 1.0, eje: 'x' }],
  mobiliario: [{ tipo: 'mesa', x: 2, z: 1.5, w: 1, d: 0.8, giro: 0 }],
  escaleras: [{ x0: 8, z0: 5, x1: 9, z1: 2 }],
  salas: [{ nombre: 'Archivo', contorno: [[0, 0], [2, 0], [2, 2]] }],
};

test('extrae esquinas de muro, jambas, contorno, mobiliario y escalera', () => {
  const c = candidatosDePlanta(PLANTA);
  const tipos = new Set(c.map((x) => x.tipo));
  for (const t of ['muro', 'jamba', 'contorno', 'mueble', 'escalera', 'sala']) {
    assert.ok(tipos.has(t), 'falta el tipo ' + t);
  }
  // 2 muros x 2 extremos + 2 jambas + 4 esquinas de mesa (contorno 4+...)
  assert.ok(c.length >= 14, 'esperaba al menos 14 candidatos, hay ' + c.length);
});

test('las jambas de puerta están en los extremos del vano', () => {
  const jambas = candidatosDePlanta(PLANTA).filter((c) => c.tipo === 'jamba');
  assert.equal(jambas.length, 2);
  const xs = jambas.map((j) => j.x).sort((a, b) => a - b);
  assert.deepEqual(xs, [4, 5]);
  jambas.forEach((j) => assert.equal(j.z, 3));
});

test('las cuatro esquinas del contorno están', () => {
  const cont = candidatosDePlanta(PLANTA).filter((c) => c.tipo === 'contorno');
  assert.equal(cont.length, 4);
});

test('el mobiliario se puede excluir', () => {
  const sin = candidatosDePlanta(PLANTA, { mobiliario: false });
  assert.equal(sin.filter((c) => c.tipo === 'mueble').length, 0);
});

test('imán devuelve el vértice más cercano dentro de la tolerancia', () => {
  const c = candidatosDePlanta(PLANTA);
  const r = imanar(4.05, 3.02, c, 0.3);
  assert.ok(r);
  assert.equal(r.tipo, 'jamba');
  assert.equal(r.x, 4);
  assert.equal(r.z, 3);
});

test('imán no se pega si está lejos', () => {
  const c = candidatosDePlanta(PLANTA);
  assert.equal(imanar(6.4, 4.9, c, 0.3), null);
});

test('en empate gana el punto de más peso', () => {
  const cands = [
    { x: 1, z: 1, tipo: 'mueble', peso: 0.5, nombre: 'mesa' },
    { x: 1, z: 1, tipo: 'jamba', peso: 1.3, nombre: 'puerta' },
  ];
  const r = imanar(1, 1, cands, 0.3);
  assert.equal(r.tipo, 'jamba');
});

test('pinchar informa si hubo imán o fue libre', () => {
  const c = candidatosDePlanta(PLANTA);
  const conIman = pinchar(9.95, 0.05, c, 0.3);
  assert.equal(conIman.imanado, true);
  assert.equal(conIman.x, 10);
  const libre = pinchar(7.3, 4.4, c, 0.3);
  assert.equal(libre.imanado, false);
  assert.equal(libre.x, 7.3);
});

test('tolerancia configurable', () => {
  const c = candidatosDePlanta(PLANTA);
  assert.equal(imanar(4.2, 3, c, 0.1), null);
  assert.ok(imanar(4.2, 3, c, 0.3));
});

test('planta vacía no rompe', () => {
  assert.deepEqual(candidatosDePlanta({}), []);
  assert.equal(imanar(0, 0, [], 0.3), null);
  assert.deepEqual(pinchar(1, 2, [], 0.3), { x: 1, z: 2, imanado: false, tipo: 'libre', nombre: '' });
});
