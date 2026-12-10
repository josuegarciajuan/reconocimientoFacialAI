/*
 * Test puro de la interpolación temporal de la ruta (ruta_tiempo.js).
 * Ejecutar: node tests/js/reproductor_ruta.test.mjs   (exit 0 = OK)
 */
import { posicionEnRuta } from '../../admin/pages/config/plano3d/ruta_tiempo.js';

let fallos = 0;
let total = 0;
function ok(cond, msg) {
  total++;
  if (cond) { console.log('PASS  ' + msg); } else { fallos++; console.log('FAIL  ' + msg); }
}
function casi(a, b, tol = 1e-6) { return Math.abs(a - b) <= tol; }

const camino = [
  { x: 0, z: 0, cota: 0, t: 1000 },
  { x: 10, z: 0, cota: 0, t: 2000 },
  { x: 10, z: 10, cota: 3, t: 4000 },
];

// 1. Inicio
let p = posicionEnRuta(camino, 1000);
ok(casi(p.x, 0) && casi(p.z, 0) && casi(p.cota, 0), '1. t inicial -> primer punto');

// 2. Mitad del primer tramo
p = posicionEnRuta(camino, 1500);
ok(casi(p.x, 5) && casi(p.z, 0), '2. t=1500 -> x=5 en el primer tramo');

// 3. Final
p = posicionEnRuta(camino, 4000);
ok(casi(p.x, 10) && casi(p.z, 10) && casi(p.cota, 3), '3. t final -> último punto');

// 4. Cota interpolada en la escalera (tramo 2000-4000, z 0->10, cota 0->3)
p = posicionEnRuta(camino, 3000);
ok(casi(p.x, 10) && casi(p.z, 5) && casi(p.cota, 1.5), '4. Escalera: cota=1.5 a mitad del tramo vertical');

// 5. Antes del inicio se fija al primero
p = posicionEnRuta(camino, 0);
ok(casi(p.x, 0) && casi(p.z, 0), '5. t anterior -> clamp al primer punto');

// 6. Después del final se fija al último
p = posicionEnRuta(camino, 9999999);
ok(casi(p.x, 10) && casi(p.z, 10), '6. t posterior -> clamp al último punto');

// 7. Camino vacío -> null
ok(posicionEnRuta([], 100) === null, '7. Camino vacío -> null');

// 8. Un solo punto
p = posicionEnRuta([{ x: 3, z: 4, cota: 0, t: 500 }], 0);
ok(casi(p.x, 3) && casi(p.z, 4), '8. Un solo punto -> ese punto');

// 9. Dirección (dx,dz) del tramo
p = posicionEnRuta(camino, 1500);
ok(p.dx > 0 && casi(p.dz, 0), '9. dx positivo en el primer tramo (este)');

console.log('\n' + total + ' tests, ' + fallos + ' fallos');
process.exit(fallos ? 1 : 0);
