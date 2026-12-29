/*
 * Test puro de las funciones de eventos de ruta (ruta_tiempo.js):
 * evento activo en un instante, saltos anterior/siguiente y detección de
 * tramos directos (sin trayecto dibujado).
 * Ejecutar: node tests/js/ruta_eventos.test.mjs   (exit 0 = OK)
 */
import {
  epochDeFecha,
  rangoEvento,
  inicioEvento,
  eventoEnInstante,
  indiceEventoActual,
  eventoSiguiente,
  eventoAnterior,
  tramosDirectos,
} from '../../admin/pages/config/plano3d/ruta_tiempo.js';

let fallos = 0;
let total = 0;
function ok(cond, msg) {
  total++;
  if (cond) { console.log('PASS  ' + msg); } else { fallos++; console.log('FAIL  ' + msg); }
}
function casi(a, b, tol = 1e-6) { return Math.abs(a - b) <= tol; }

const base = epochDeFecha('2026-12-29 10:00:00');
ok(base !== null && base > 0, '1. epochDeFecha parsea Y-m-d H:i:s');
ok(epochDeFecha(base) === base, '2. epochDeFecha devuelve el número tal cual');
ok(epochDeFecha('') === null && epochDeFecha(null) === null, '3. epochDeFecha vacío -> null');
ok(epochDeFecha('0000-00-00 00:00:00') === null, '4. epochDeFecha fecha cero -> null');

const H = (min, seg = 0) => '2026-12-29 ' + String(10 + Math.floor(min / 60)).padStart(2, '0')
  + ':' + String(min % 60).padStart(2, '0') + ':' + String(seg).padStart(2, '0');

const eventos = [
  { tipo: 'estancia', id: 1, inicio: H(0), fin: H(5) },
  { tipo: 'cruce', id: 2, instante: H(6) },
  { tipo: 'estancia', id: 3, inicio: H(10), fin: H(12) },
];

let r = rangoEvento(eventos[0]);
ok(casi(r.ini, base) && casi(r.fin, base + 300), '5. rangoEvento de estancia (inicio/fin)');
ok(casi(inicioEvento(eventos[1]), base + 360), '6. inicioEvento de cruce');

ok(eventoEnInstante(eventos, base + 60) === 0, '7. eventoEnInstante dentro de estancia -> 0');
ok(eventoEnInstante(eventos, base + 300) === 0, '8. eventoEnInstante en el fin de estancia -> 0');
ok(eventoEnInstante(eventos, base + 360) === 1, '9. eventoEnInstante en el instante del cruce -> 1');
ok(eventoEnInstante(eventos, base + 359) === 1, '10. eventoEnInstante con tolerancia ±1s del cruce');
ok(eventoEnInstante(eventos, base + 420) === -1, '11. eventoEnInstante entre eventos -> -1');
ok(eventoEnInstante(eventos, base + 660) === 2, '12. eventoEnInstante en la segunda estancia -> 2');

ok(indiceEventoActual(eventos, base + 420) === 1, '13. indiceEventoActual entre eventos -> último iniciado');
ok(indiceEventoActual(eventos, base - 60) === -1, '14. indiceEventoActual antes del primero -> -1');
ok(indiceEventoActual(eventos, base + 600) === 2, '15. indiceEventoActual al inicio de la segunda estancia');

ok(eventoSiguiente(eventos, base + 60) === 1, '16. eventoSiguiente desde estancia 0 -> cruce 1');
ok(eventoSiguiente(eventos, base + 360) === 2, '17. eventoSiguiente desde cruce 1 -> estancia 2');
ok(eventoSiguiente(eventos, base + 660) === -1, '18. eventoSiguiente en el último -> -1');
ok(eventoAnterior(eventos, base + 660) === 2, '19. eventoAnterior a mitad de estancia 2 -> su inicio');
ok(eventoAnterior(eventos, base + 600) === 1, '19b. eventoAnterior en el inicio de estancia 2 -> cruce 1');
ok(eventoAnterior(eventos, base + 360) === 0, '20. eventoAnterior desde cruce 1 -> estancia 0');
ok(eventoAnterior(eventos, base) === -1, '21. eventoAnterior en el primero -> -1');

// Tramos directos: evento 0 -> 1 con punto intermedio; evento 1 -> 2 directo.
const camino = [
  { x: 0, z: 0, t: base },
  { x: 5, z: 0, t: base + 180 },
  { x: 10, z: 0, t: base + 360 },
  { x: 10, z: 10, t: base + 600 },
];
const ev3d = [
  { tipo: 'estancia', x: 0, z: 0, t: base },
  { tipo: 'cruce', x: 10, z: 0, t: base + 360 },
  { tipo: 'estancia', x: 10, z: 10, t: base + 600 },
];
const directos = tramosDirectos(camino, ev3d);
ok(directos.length === 1, '22. tramosDirectos detecta solo el tramo sin puntos intermedios');
ok(directos[0] && directos[0].a === 2 && directos[0].b === 3, '23. el tramo directo es el índice 2 -> 3');
ok(casi(directos[0].distancia, 10), '24. distancia del tramo directo = 10 m');
ok(tramosDirectos([], ev3d).length === 0, '25. sin camino no hay tramos directos');

console.log('\n' + total + ' tests, ' + fallos + ' fallos');
process.exit(fallos ? 1 : 0);
