// Humo del JS del informe SIN navegador: ejecuta el <script> con un DOM simulado y comprueba que
// los controles responden y que el estado mostrado corresponde a la muestra pedida.
// NO sustituye a abrir el informe en un navegador ni a la revisión visual humana.
const fs = require('fs');
const html = fs.readFileSync(process.argv[2], 'utf8');
const scripts = [...html.matchAll(/<script(?: type="([^"]*)")?(?: id="([^"]*)")?>([\s\S]*?)<\/script>/g)];
const dataTag = scripts.find(m => m[2] === 'jv-data');
const code = scripts.find(m => !m[1])[3];
const els = {};
function el(id) {
  if (!els[id]) els[id] = {id, textContent: id === 'jv-data' ? dataTag[3].replace(/<\\\//g, '</') : '', innerHTML: '', value: 0, max: 0,
    onclick: null, oninput: null, getContext: () => ctx};
  return els[id];
}
let draws = 0;
const ctx = new Proxy({}, {get: (t, k) => (k in t ? t[k] : (...a) => { if (k === 'fillRect' || k === 'stroke') draws++; }), set: (t, k, v) => { t[k] = v; return true; }});
global.document = {getElementById: el};
global.window = {};
global.setInterval = () => 1; global.clearInterval = () => {};
eval(code);
const D = JSON.parse(el('jv-data').textContent);
const fail = m => { console.log(JSON.stringify({ok: false, error: m})); process.exit(1); };
if (!el('jv-inspect').innerHTML.includes(D.samples[0].i)) fail('inspector no muestra la primera muestra');
const target = D.events.length ? D.events[0].at_us : D.samples[1].t;
const i = window.jvGoto(target);
if (D.samples[i].t < target) fail('jvGoto no llegó a la muestra');
if (!el('jv-inspect').innerHTML.includes(D.samples[i].i)) fail('inspector no sigue al slider');
el('jv-fwd').onclick(); el('jv-back').onclick(); el('jv-back').onclick();
el('jv-slider').value = String(D.samples.length - 1); el('jv-slider').oninput();
if (!el('jv-time').textContent.includes(`${D.samples.length}/${D.samples.length}`)) fail('slider no alcanzó la última muestra');
if (!el('jv-events').innerHTML.includes('confirmed') && D.events.length) fail('tabla de eventos vacía');
console.log(JSON.stringify({ok: true, samples: D.samples.length, events: D.events.length, canvas_draw_calls: draws,
  scope: 'dom-simulado-node; no es navegador real ni validación visual'}));
