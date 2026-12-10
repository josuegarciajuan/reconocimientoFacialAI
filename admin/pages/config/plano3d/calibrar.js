/*
 * calibrar.js — calibración manual de una cámara contra la maqueta 3D.
 *
 * Sustituye al antiguo modal «cámara ↔ plano 2D». Ahora el punto se marca
 * sobre la imagen y sobre la MAQUETA (metros reales), con imán a vértices
 * (esquinas de muro, jambas, contorno, mobiliario) para no depender de la
 * precisión del ratón.
 *
 * Dos modos:
 *   - '3d'        : un clic en la imagen + un clic en el 3D = un par.
 *   - 'arrastrar' : se proyectan puntos de referencia de la maqueta sobre la
 *                   foto y se arrastran hasta su sitio real (PnP).
 *
 * API:
 *   const cal = crearCalibrador({ contenedor, ajax, getVisor, getMaqueta,
 *                                 getCamaras, getCalib, onGuardado });
 *   cal.abrir(camaraId);
 *   cal.cerrar();
 *
 * Los clics en la imagen se guardan normalizados y se convierten al lienzo de
 * 750×562, que es el espacio de las líneas guardadas.
 */

import { candidatosDePlanta, pinchar } from './snap.js';

const CANVAS_W = 750;
const CANVAS_H = 562;
const COLORES = ['#c0392b', '#2e9e44', '#2596be', '#d39a00', '#8e44ad', '#16a085',
  '#c2185b', '#5d4037', '#0288d1', '#7cb342', '#f4511e', '#6d4c41'];

function el(tag, attrs, texto) {
  const n = document.createElement(tag);
  if (attrs) {
    Object.keys(attrs).forEach((k) => {
      if (k === 'class') n.className = attrs[k];
      else if (k === 'text') n.textContent = attrs[k];
      else if (k === 'html') n.innerHTML = attrs[k];
      else n.setAttribute(k, attrs[k]);
    });
  }
  if (texto !== undefined) n.textContent = texto;
  return n;
}

export function crearCalibrador(opciones) {
  const o = opciones || {};
  const ajax = o.ajax;
  const getVisor = o.getVisor || (() => null);
  const getMaqueta = o.getMaqueta || (() => null);
  const getCamaras = o.getCamaras || (() => []);
  const getCalib = o.getCalib || (() => ({}));
  const onGuardado = o.onGuardado || (() => {});

  const st = {
    camara: 0,
    modo: '3d',
    pares: [],
    pendImg: null,
    pendMundo: null,
    img: null,
    cargando: false,
    errorCarga: '',
    meta: '',
    preview: null,
    asas: [],
    asaActiva: null,
    arrastre: null,
    resolviendo: false,
    resolucion: null,
    abierto: false,
    guardando: false,
  };

  let raiz = null;
  let canvas = null;
  let ctx = null;
  let nodoPaso = null;
  let nodoPares = null;
  let nodoAvisos = null;
  let nodoMsg = null;
  let nodoMeta = null;
  let nodoLoader = null;
  let nodoError = null;
  let nodoBtnGuardar = null;
  let selCam = null;
  let timerPreview = 0;

  /* ------------------------------------------------------------------ DOM */

  function montar() {
    if (raiz) return;
    raiz = el('section', { class: 'p3d-cal', hidden: '', 'aria-label': 'Calibrar cámara con la maqueta 3D' });

    const cab = el('div', { class: 'p3d-cal__cab' });
    cab.appendChild(el('h3', { class: 'p3d-cal__titulo', text: '🎯 Calibrar cámara con la maqueta 3D' }));
    const selWrap = el('label', { class: 'p3d-cal__sel' });
    selWrap.appendChild(el('span', { text: 'Cámara' }));
    selCam = el('select', { 'aria-label': 'Cámara a calibrar' });
    selCam.addEventListener('change', () => abrir(parseInt(selCam.value, 10)));
    selWrap.appendChild(selCam);
    cab.appendChild(selWrap);
    const cerrar = el('button', {
      type: 'button', class: 'button button--sm text-white bg-theme-6',
      text: 'Cerrar', 'aria-label': 'Cerrar la calibración',
    });
    cerrar.addEventListener('click', () => cerrarTodo());
    cab.appendChild(cerrar);
    raiz.appendChild(cab);

    const modos = el('div', { class: 'p3d-cal__modos', role: 'group', 'aria-label': 'Modo de calibración' });
    [['3d', 'Marcar en 3D'], ['arrastrar', 'Arrastrar el alambre']].forEach(([v, t]) => {
      const b = el('button', { type: 'button', class: 'button button--sm', 'data-modo': v,
        'aria-pressed': v === st.modo ? 'true' : 'false', text: t });
      b.addEventListener('click', () => cambiarModo(v));
      modos.appendChild(b);
    });
    raiz.appendChild(modos);

    nodoPaso = el('p', { class: 'p3d-cal__paso', role: 'status', 'aria-live': 'polite' });
    raiz.appendChild(nodoPaso);

    const rejilla = el('div', { class: 'p3d-cal__rejilla' });

    const colImg = el('div', { class: 'p3d-cal__col-img' });
    const wrap = el('div', { class: 'p3d-cal__lienzo' });
    canvas = el('canvas', { width: String(CANVAS_W), height: String(CANVAS_H),
      class: 'p3d-cal__canvas', tabindex: '0',
      'aria-label': 'Imagen de la cámara: haz clic para marcar el punto' });
    ctx = canvas.getContext('2d');
    nodoLoader = el('div', { class: 'p3d-cal__loader', text: 'Cargando imagen de la cámara…' });
    nodoError = el('div', { class: 'p3d-cal__error', role: 'alert', hidden: '' });
    wrap.appendChild(canvas);
    wrap.appendChild(nodoLoader);
    wrap.appendChild(nodoError);
    colImg.appendChild(wrap);

    const pieImg = el('div', { class: 'p3d-cal__img-pie' });
    nodoMeta = el('span', { class: 'p3d-cal__meta' });
    const btnRecargar = el('button', { type: 'button', class: 'button button--sm text-white bg-theme-2',
      text: 'Recargar imagen' });
    btnRecargar.addEventListener('click', () => cargarImagen(st.camara, true));
    pieImg.appendChild(nodoMeta);
    pieImg.appendChild(btnRecargar);
    colImg.appendChild(pieImg);
    canvas.addEventListener('click', clicImagen);
    canvas.addEventListener('pointerdown', iniciarArrastre);
    canvas.addEventListener('pointermove', moverArrastre);
    canvas.addEventListener('pointerup', finArrastre);
    canvas.addEventListener('pointercancel', finArrastre);
    canvas.addEventListener('keydown', teclasAsa);
    rejilla.appendChild(colImg);

    const colLado = el('div', { class: 'p3d-cal__col-lado' });
    colLado.appendChild(el('h4', { class: 'p3d-cal__sub', text: 'Puntos marcados' }));
    nodoPares = el('ol', { class: 'p3d-cal__pares' });
    colLado.appendChild(nodoPares);
    nodoAvisos = el('div', { class: 'p3d-cal__avisos', role: 'status', 'aria-live': 'polite' });
    colLado.appendChild(nodoAvisos);

    const acc = el('div', { class: 'p3d-cal__acciones' });
    const btnDeshacer = el('button', { type: 'button', class: 'button button--sm text-white bg-theme-2',
      text: 'Deshacer último' });
    btnDeshacer.addEventListener('click', deshacer);
    const btnLimpiar = el('button', { type: 'button', class: 'button button--sm text-white bg-theme-2',
      text: 'Limpiar todo' });
    btnLimpiar.addEventListener('click', limpiar);
    nodoBtnGuardar = el('button', { type: 'button', class: 'button text-white bg-theme-1',
      text: 'Guardar calibración', disabled: '' });
    nodoBtnGuardar.addEventListener('click', guardar);
    acc.appendChild(btnDeshacer);
    acc.appendChild(btnLimpiar);
    acc.appendChild(nodoBtnGuardar);
    colLado.appendChild(acc);

    nodoMsg = el('p', { class: 'p3d-cal__msg', role: 'status', 'aria-live': 'polite' });
    colLado.appendChild(nodoMsg);
    rejilla.appendChild(colLado);

    raiz.appendChild(rejilla);
    (o.contenedor || document.body).appendChild(raiz);
  }

  /* --------------------------------------------------------------- estado */

  function pintarPaso() {
    if (!nodoPaso) return;
    if (st.errorCarga) {
      nodoPaso.textContent = 'No se pudo cargar la imagen de la cámara.';
      return;
    }
    if (st.cargando) {
      nodoPaso.textContent = 'Cargando la imagen de la cámara…';
      return;
    }
    if (st.modo === 'arrastrar') {
      const movidos = puntosArrastrados().length;
      if (st.asaActiva !== null) {
        nodoPaso.textContent = 'Arrastra el punto ' + (st.asaActiva + 1)
          + ' hasta su sitio en la imagen (' + movidos + ' movidos).';
      } else {
        nodoPaso.textContent = 'Arrastra cada número hasta donde está de verdad en la imagen. '
          + 'Con 4 o más la pose se ajusta sola. Movidos: ' + movidos + '.';
      }
      return;
    }
    if (st.pendImg && !st.pendMundo) {
      nodoPaso.textContent = 'Punto ' + (st.pares.length + 1) + ': ahora haz clic en el MISMO punto de la maqueta 3D.';
    } else if (st.pendMundo && !st.pendImg) {
      nodoPaso.textContent = 'Punto ' + (st.pares.length + 1) + ': ahora haz clic en el MISMO punto de la imagen.';
    } else {
      nodoPaso.textContent = 'Punto ' + (st.pares.length + 1) + ': haz clic en un punto claro de la imagen (esquina, jamba…).';
    }
  }

  function pintarPares() {
    if (!nodoPares) return;
    if (st.modo === 'arrastrar') { pintarAsas(); pintarPaso(); return; }
    nodoPares.innerHTML = '';
    st.pares.forEach((p, i) => {
      const li = el('li', { class: 'p3d-cal__par' });
      const color = COLORES[i % COLORES.length];
      li.appendChild(el('span', { class: 'p3d-cal__par-num', style: 'background:' + color, text: String(i + 1) }));
      const res = st.preview && st.preview.residuos && st.preview.residuos[i] !== undefined
        ? Number(st.preview.residuos[i]) : null;
      const txt = 'x ' + p.world[0].toFixed(2) + ' · z ' + p.world[1].toFixed(2)
        + (p.mundo_nombre ? ' · ' + p.mundo_nombre : '')
        + (p.imanado ? ' · imán' : '');
      li.appendChild(el('span', { class: 'p3d-cal__par-txt', text: txt }));
      if (res !== null) {
        const cls = res <= 4 ? 'ok' : (res <= 10 ? 'medio' : 'malo');
        li.appendChild(el('span', { class: 'p3d-cal__chip p3d-cal__chip--' + cls, text: res.toFixed(1) + ' px' }));
      }
      const b = el('button', { type: 'button', class: 'p3d-cal__borrar', text: '✕',
        'aria-label': 'Borrar el punto ' + (i + 1) });
      b.addEventListener('click', () => borrarPar(i));
      li.appendChild(b);
      nodoPares.appendChild(li);
    });
    if (nodoBtnGuardar) {
      nodoBtnGuardar.disabled = st.pares.length < 4 || st.guardando;
    }
    pintarPaso();
  }

  function pintarAvisos() {
    if (!nodoAvisos) return;
    nodoAvisos.innerHTML = '';
    if (!st.preview) {
      if (st.pares.length > 0 && st.pares.length < 4) {
        nodoAvisos.appendChild(el('p', { class: 'p3d-cal__aviso',
          text: 'Faltan ' + (4 - st.pares.length) + ' punto(s) para poder calcular.' }));
      }
      return;
    }
    if (st.preview.ok === false) {
      nodoAvisos.appendChild(el('p', { class: 'p3d-cal__aviso p3d-cal__aviso--malo',
        text: st.preview.error || 'No se pudo calcular la calibración.' }));
      return;
    }
    if (st.preview.error_px !== undefined) {
      nodoAvisos.appendChild(el('p', { class: 'p3d-cal__aviso',
        text: 'Error de reproyección: ' + Number(st.preview.error_px).toFixed(1) + ' px ('
          + st.preview.n + ' puntos).' }));
    }
    (st.preview.advertencias || []).forEach((a) => {
      nodoAvisos.appendChild(el('p', { class: 'p3d-cal__aviso p3d-cal__aviso--medio', text: a }));
    });
  }

  /* -------------------------------------------------------------- dibujo */

  function dibujar() {
    if (!ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#0b0f14';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    if (st.img) {
      // La imagen ocupa TODO el lienzo (se estira igual que en el visor de
      // líneas), para que las coordenadas coincidan con las guardadas.
      ctx.drawImage(st.img, 0, 0, canvas.width, canvas.height);
    }
    const marca = (x, y, texto, color) => {
      ctx.beginPath();
      ctx.arc(x, y, 11, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.strokeStyle = '#fff';
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = '#fff';
      ctx.font = 'bold 13px sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(texto, x, y);
    };
    if (st.modo === 'arrastrar') {
      st.asas.forEach((a, i) => {
        if (a.descartado || !a.img) return;
        marca(a.img[0], a.img[1], String(i + 1), a.activo ? '#d39a00' : COLORES[i % COLORES.length]);
      });
    } else {
      st.pares.forEach((p, i) => {
        marca(p.img[0], p.img[1], String(i + 1), COLORES[i % COLORES.length]);
      });
      if (st.pendImg) {
        marca(st.pendImg[0], st.pendImg[1], '?', '#d39a00');
      }
    }
  }

  /* --------------------------------------------------------------- imagen */

  async function cargarImagen(cid, forzar) {
    if (!cid) return;
    st.cargando = true;
    st.errorCarga = '';
    if (nodoLoader) nodoLoader.hidden = false;
    if (nodoError) nodoError.hidden = true;
    if (nodoMeta) nodoMeta.textContent = '';
    pintarPaso();
    try {
      const url = ajax + '?a=frame&camara=' + encodeURIComponent(cid) + (forzar ? '&fresco=1' : '');
      const r = await fetch(url, { cache: 'no-store', credentials: 'same-origin' });
      if (!r.ok) {
        const txt = await r.text().catch(() => '');
        throw new Error(txt || ('HTTP ' + r.status));
      }
      const origen = r.headers.get('X-Frame-Origen') || '';
      const edad = parseInt(r.headers.get('X-Frame-Edad') || '0', 10) || 0;
      const w = parseInt(r.headers.get('X-Frame-Ancho') || '0', 10) || 0;
      const h = parseInt(r.headers.get('X-Frame-Alto') || '0', 10) || 0;
      const blob = await r.blob();
      const img = await new Promise((res, rej) => {
        const im = new Image();
        im.onload = () => res(im);
        im.onerror = () => rej(new Error('la imagen no se pudo decodificar'));
        im.src = URL.createObjectURL(blob);
      });
      st.img = img;
      if (nodoMeta) {
        const de = origen === 'fresco' ? 'captura en directo' : 'última imagen guardada';
        nodoMeta.textContent = de + (edad > 5 ? ' · hace ' + edad + ' s' : '')
          + (w && h ? ' · ' + w + '×' + h : '');
      }
      st.errorCarga = '';
    } catch (e) {
      st.img = null;
      st.errorCarga = e.message || 'error desconocido';
      if (nodoError) {
        nodoError.hidden = false;
        nodoError.textContent = 'No se pudo cargar la imagen de la cámara: ' + st.errorCarga
          + '. Comprueba que la cámara responde y pulsa «Recargar imagen».';
      }
    } finally {
      st.cargando = false;
      if (nodoLoader) nodoLoader.hidden = true;
      dibujar();
      pintarPaso();
    }
  }

  /* ---------------------------------------------------------------- pares */

  function clicImagen(ev) {
    if (st.cargando || !st.img) return;
    const r = canvas.getBoundingClientRect();
    const x = (ev.clientX - r.left) * (canvas.width / r.width);
    const y = (ev.clientY - r.top) * (canvas.height / r.height);
    const img = [Math.round(x * 100) / 100, Math.round(y * 100) / 100];

    if (st.modo === 'arrastrar') {
      // En modo arrastrar el clic sirve para seleccionar un asa cercana.
      let mejor = -1;
      let dmin = 26;
      st.asas.forEach((a, i) => {
        if (a.descartado || !a.img) return;
        const d = Math.hypot(a.img[0] - img[0], a.img[1] - img[1]);
        if (d < dmin) { dmin = d; mejor = i; }
      });
      st.asaActiva = mejor >= 0 ? mejor : null;
      dibujar();
      pintarPaso();
      return;
    }

    st.pendImg = img;
    if (st.pendMundo) {
      cerrarPar();
    } else {
      dibujar();
      pintarPaso();
    }
  }

  function onPunto3d(p) {
    if (st.modo !== '3d' || !st.vis) return;
    const cands = candidatosDePlanta(plantaDeCamara(), {});
    const q = pinchar(p.x, p.z, cands, o.tolerancia === undefined ? 0.30 : o.tolerancia);
    st.pendMundo = { x: q.x, z: q.z, imanado: q.imanado, nombre: q.nombre };
    if (st.pendImg) {
      cerrarPar();
    } else {
      pintarPaso();
    }
  }

  function cerrarPar() {
    if (!st.pendImg || !st.pendMundo) return;
    st.pares.push({
      img: st.pendImg,
      world: [st.pendMundo.x, st.pendMundo.z],
      imanado: st.pendMundo.imanado,
      mundo_nombre: st.pendMundo.nombre,
    });
    const n = st.pares.length;
    st.pendImg = null;
    st.pendMundo = null;
    if (st.vis) st.vis.ponerPin(n, st.pares[n - 1].world[0], st.pares[n - 1].world[1],
      COLORES[(n - 1) % COLORES.length]);
    dibujar();
    pintarPares();
    pedirPreview();
  }

  function borrarPar(i) {
    st.pares.splice(i, 1);
    repintarPines();
    dibujar();
    pintarPares();
    pedirPreview();
  }

  function repintarPines() {
    if (!st.vis) return;
    st.vis.quitarPines();
    st.pares.forEach((p, i) => {
      st.vis.ponerPin(i + 1, p.world[0], p.world[1], COLORES[i % COLORES.length]);
    });
  }

  function deshacer() {
    if (st.modo === 'arrastrar') return;
    if (st.pendImg || st.pendMundo) {
      st.pendImg = null;
      st.pendMundo = null;
    } else if (st.pares.length) {
      st.pares.pop();
      repintarPines();
    }
    dibujar();
    pintarPares();
    pedirPreview();
  }

  function limpiar() {
    st.pares = [];
    st.pendImg = null;
    st.pendMundo = null;
    st.preview = null;
    if (st.vis) {
      st.vis.quitarPines();
      st.vis.mostrarFantasma([]);
    }
    dibujar();
    pintarPares();
    pintarAvisos();
  }

  /* ------------------------------------------------------------ arrastre */

  function coordsCanvas(ev) {
    const r = canvas.getBoundingClientRect();
    return [
      (ev.clientX - r.left) * (canvas.width / r.width),
      (ev.clientY - r.top) * (canvas.height / r.height),
    ];
  }

  function asaCercana(p) {
    let mejor = -1;
    let dmin = 26;
    st.asas.forEach((a, i) => {
      if (a.descartado || !a.img) return;
      const d = Math.hypot(a.img[0] - p[0], a.img[1] - p[1]);
      if (d < dmin) { dmin = d; mejor = i; }
    });
    return mejor;
  }

  function iniciarArrastre(ev) {
    if (st.modo !== 'arrastrar' || st.cargando || !st.img) return;
    const p = coordsCanvas(ev);
    const i = asaCercana(p);
    if (i < 0) return;
    st.arrastre = i;
    st.asaActiva = i;
    canvas.setPointerCapture?.(ev.pointerId);
    dibujar();
    pintarPaso();
  }

  function moverArrastre(ev) {
    if (st.arrastre === null) return;
    const p = coordsCanvas(ev);
    const a = st.asas[st.arrastre];
    if (!a) return;
    a.img = [
      Math.max(0, Math.min(canvas.width, p[0])),
      Math.max(0, Math.min(canvas.height, p[1])),
    ];
    a.arrastrado = true;
    dibujar();
  }

  function finArrastre() {
    if (st.arrastre === null) return;
    st.arrastre = null;
    pintarAsas();
    pedirResolver();
  }

  function teclasAsa(ev) {
    if (st.modo !== 'arrastrar' || st.asaActiva === null) return;
    const paso = ev.shiftKey ? 1 : 5;
    const a = st.asas[st.asaActiva];
    if (!a || !a.img) return;
    let usado = true;
    if (ev.key === 'ArrowLeft') a.img[0] -= paso;
    else if (ev.key === 'ArrowRight') a.img[0] += paso;
    else if (ev.key === 'ArrowUp') a.img[1] -= paso;
    else if (ev.key === 'ArrowDown') a.img[1] += paso;
    else usado = false;
    if (!usado) return;
    ev.preventDefault();
    a.arrastrado = true;
    dibujar();
    clearTimeout(timerPreview);
    timerPreview = setTimeout(resolver, 350);
  }

  function puntosArrastrados() {
    return st.asas
      .filter((a) => a.arrastrado && !a.descartado && Array.isArray(a.img))
      .map((a) => ({ img: [a.img[0], a.img[1]], world: a.world }));
  }

  function pedirResolver() {
    clearTimeout(timerPreview);
    if (st.modo !== 'arrastrar') return;
    if (puntosArrastrados().length < 4) {
      st.resolucion = null;
      pintarAsas();
      return;
    }
    timerPreview = setTimeout(resolver, 350);
  }

  async function resolver() {
    if (st.resolviendo) return;
    const arrastrados = puntosArrastrados();
    if (arrastrados.length < 4) return;
    st.resolviendo = true;
    if (nodoMsg) nodoMsg.textContent = 'Ajustando la pose con los puntos arrastrados…';
    try {
      const r = await fetch(ajax + '?a=calibrar_resolver', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          camara: st.camara,
          puntos: arrastrados,
          reproyectar: st.asas.map((a) => a.world),
        }),
      });
      const d = await r.json();
      if (d && d.ok) {
        st.resolucion = d;
        // Las asas sin tocar se recolocan donde dice la pose nueva.
        if (Array.isArray(d.proyeccion)) {
          d.proyeccion.forEach((p, i) => {
            if (p && st.asas[i] && !st.asas[i].arrastrado && !st.asas[i].descartado) {
              st.asas[i].img = p;
            }
          });
        }
        if (nodoMsg) {
          nodoMsg.textContent = 'Residuo ' + d.residuo_px + ' px · '
            + (d.fiable ? 'pose fiable' : 'pose poco fiable: mueve más puntos o amplía la zona');
        }
      } else {
        st.resolucion = null;
        if (nodoMsg) nodoMsg.textContent = (d && d.error) || 'No se pudo ajustar la pose.';
      }
    } catch (e) {
      st.resolucion = null;
      if (nodoMsg) nodoMsg.textContent = 'Error de red: ' + e.message;
    } finally {
      st.resolviendo = false;
      dibujar();
      pintarAsas();
      pintarPaso();
    }
  }

  /* --------------------------------------------------------------- asas */

  function pintarAsas() {
    if (!nodoPares) return;
    nodoPares.innerHTML = '';
    if (st.modo !== 'arrastrar') return;
    st.asas.forEach((a, i) => {
      const li = el('li', { class: 'p3d-cal__par' });
      li.appendChild(el('span', {
        class: 'p3d-cal__par-num', style: 'background:' + COLORES[i % COLORES.length],
        text: String(i + 1),
      }));
      const estado = a.descartado ? 'descartado' : (a.arrastrado ? 'movido' : 'orientativo');
      li.appendChild(el('span', { class: 'p3d-cal__par-txt',
        text: a.nombre + ' · ' + estado }));
      const res = st.resolucion && Array.isArray(st.resolucion.residuos)
        ? residuoDeAsa(i) : null;
      if (res !== null) {
        const cls = res <= 6 ? 'ok' : (res <= 15 ? 'medio' : 'malo');
        li.appendChild(el('span', { class: 'p3d-cal__chip p3d-cal__chip--' + cls,
          text: Number(res).toFixed(1) + ' px' }));
      }
      if (!a.descartado) {
        const b = el('button', { type: 'button', class: 'p3d-cal__borrar',
          'aria-label': 'Descartar el punto ' + (i + 1), text: '✕' });
        b.addEventListener('click', () => {
          a.descartado = true;
          a.arrastrado = false;
          dibujar();
          pintarAsas();
          pedirResolver();
        });
        li.appendChild(b);
      }
      nodoPares.appendChild(li);
    });
    if (nodoBtnGuardar) {
      const listos = puntosArrastrados().length;
      nodoBtnGuardar.disabled = listos < 4 || st.guardando;
    }
  }

  function residuoDeAsa(indiceAsa) {
    const r = st.resolucion;
    if (!r || !Array.isArray(r.residuos)) return null;
    let k = 0;
    for (let i = 0; i < st.asas.length; i++) {
      if (!st.asas[i].arrastrado || st.asas[i].descartado) continue;
      if (i === indiceAsa) return r.residuos[k];
      k++;
    }
    return null;
  }

  /* -------------------------------------------------------------- preview */

  function pedirPreview() {
    clearTimeout(timerPreview);
    if (st.pares.length < 4) {
      st.preview = null;
      pintarAvisos();
      pintarPares();
      return;
    }
    timerPreview = setTimeout(preview, 300);
  }

  async function preview() {
    if (!st.camara) return;
    try {
      const r = await fetch(ajax + '?a=calibrar_vista_previa', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ camara: st.camara, puntos: envio }),
      });
      const d = await r.json();
      st.preview = d;
      if (d && d.ok && st.vis) {
        st.vis.mostrarFantasma(d.lineas || []);
      }
    } catch (e) {
      st.preview = { ok: false, error: 'No se pudo calcular la vista previa: ' + e.message };
    }
    pintarAvisos();
    pintarPares();
  }

  /* ---------------------------------------------------------------- modos */

  function cambiarModo(modo) {
    if (modo === st.modo) return;
    st.modo = modo;
    st.pendImg = null;
    st.pendMundo = null;
    st.asaActiva = null;
    raiz.querySelectorAll('[data-modo]').forEach((b) => {
      b.setAttribute('aria-pressed', b.dataset.modo === modo ? 'true' : 'false');
    });
    if (modo === 'arrastrar') {
      cargarAsas();
    } else {
      st.asas = [];
      repintarPines();
    }
    dibujar();
    pintarPares();
    pintarAvisos();
  }

  /* ---------------------------------------------------------------- asas */

  async function cargarAsas() {
    if (!st.camara) return;
    try {
      const r = await fetch(ajax + '?a=calibrar_sugerir&camara=' + encodeURIComponent(st.camara),
        { cache: 'no-store', credentials: 'same-origin' });
      const d = await r.json();
      st.asas = (d && d.ok && Array.isArray(d.puntos) ? d.puntos : []).map((p) => ({
        world: p.world, img: p.img, visible: p.visible !== false, descartado: !p.visible,
        arrastrado: false, activo: false,
      }));
    } catch (e) {
      st.asas = [];
    }
    st.resolucion = null;
    st.arrastre = null;
    st.asaActiva = null;
    dibujar();
    pintarAsas();
    pintarPaso();
  }

  /* -------------------------------------------------------------- guardar */

  async function puntosParaGuardar() {
    if (st.modo === 'arrastrar') return puntosArrastrados();
    return st.pares.map((p) => ({ img: p.img, world: [p.world[0], p.world[1]] }));
  }

  async function guardar() {
    const envio = await puntosParaGuardar();
    if (envio.length < 4 || st.guardando) return;
    st.guardando = true;
    nodoBtnGuardar.disabled = true;
    if (nodoMsg) nodoMsg.textContent = 'Guardando la calibración…';
    try {
      const r = await fetch(ajax + '?a=calibrar_camara', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ camara: st.camara, puntos: envio }),
      });
      const d = await r.json();
      if (d && d.ok) {
        if (nodoMsg) {
          nodoMsg.textContent = 'Calibración guardada (error '
            + (d.error_px !== undefined ? d.error_px : '?') + ' px).';
        }
        onGuardado(d, st.camara);
      } else {
        if (nodoMsg) nodoMsg.textContent = (d && d.error) || 'No se pudo guardar la calibración.';
      }
    } catch (e) {
      if (nodoMsg) nodoMsg.textContent = 'Error de red: ' + e.message;
    } finally {
      st.guardando = false;
      nodoBtnGuardar.disabled = st.pares.length < 4;
    }
  }

  /* ---------------------------------------------------------------- abrir */

  function plantaDeCamara() {
    const m = getMaqueta();
    if (!m) return {};
    for (const pl of (m.plantas || [])) {
      for (const c of (pl.camaras || [])) {
        if (String(c.id) === String(st.camara)) return pl;
      }
    }
    return (m.plantas || [])[0] || {};
  }

  async function abrir(cid) {
    montar();
    raiz.hidden = false;
    st.abierto = true;

    // Selector de cámaras (las que están en la maqueta).
    if (selCam) {
      const cams = getCamaras();
      selCam.innerHTML = '';
      cams.forEach((c) => {
        const op = el('option', { value: String(c.id), text: c.nombre || ('Cámara ' + c.id) });
        selCam.appendChild(op);
      });
      if (cams.length) {
        const existe = cams.some((c) => String(c.id) === String(cid || ''));
        st.camara = parseInt(existe ? cid : cams[0].id, 10);
        selCam.value = String(st.camara);
      }
    }

    limpiar();
    // Puntos ya guardados de esta cámara (para retocar en vez de empezar).
    const calib = getCalib() || {};
    const fila = calib[st.camara] || calib[String(st.camara)];
    if (fila && Array.isArray(fila.puntos) && fila.puntos.length) {
      st.pares = fila.puntos
        .filter((p) => Array.isArray(p.img) && Array.isArray(p.world))
        .map((p) => ({
          img: [Number(p.img[0]), Number(p.img[1])],
          world: [Number(p.world[0]), Number(p.world[1])],
          imanado: false,
          mundo_nombre: 'punto guardado',
        }));
      if (nodoMsg) nodoMsg.textContent = 'Cargados ' + st.pares.length + ' puntos de la calibración anterior.';
    }

    // 3D en modo marcado sobre la planta de la cámara.
    st.vis = getVisor();
    if (st.vis && st.vis.iniciarMarcado) {
      const pl = plantaDeCamara();
      st.vis.iniciarMarcado(pl.id, { onPunto: onPunto3d });
      if (st.vis.fijarLineas) {
        // Las líneas reales se ocultan: aquí mandan los pines.
        st.vis.mostrarLineas(false);
      }
      repintarPines();
    }

    await cargarImagen(st.camara, false);
    if (st.modo === 'arrastrar') await cargarAsas();
    dibujar();
    pintarPares();
    pintarAvisos();
    pedirPreview();
    raiz.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function cerrarTodo() {
    st.abierto = false;
    if (raiz) raiz.hidden = true;
    if (st.vis && st.vis.finalizarMarcado) st.vis.finalizarMarcado();
    st.pendImg = null;
    st.pendMundo = null;
  }

  return {
    abrir,
    cerrar: cerrarTodo,
    esActivo: () => st.abierto,
    camaraActual: () => st.camara,
    /** Reabre con la misma cámara (tras guardar o recargar datos). */
    recargar: () => abrir(st.camara),
    _estado: st,
  };
}
