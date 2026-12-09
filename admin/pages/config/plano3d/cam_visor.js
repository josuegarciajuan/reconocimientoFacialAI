/*
 * cam_visor.js — visor de cámara en directo del plano 3D (2026-12-09).
 *
 * Sustituye al modal compartido `rfCamModal` (admin/files/ui-common.js), que
 * dependía del plugin de modales de Midone y de un `<a data-toggle="modal">`
 * inyectado: en la pestaña Plano eso podía no abrir nada y fallar en silencio.
 * Este visor es autónomo (DOM plano, sin jQuery ni Midone) y siempre da señal
 * visible: se abre al instante con «Cargando cámara…», pide el endpoint y, si
 * algo falla, muestra el motivo y la última imagen.
 *
 * Uso:
 *   import { montarVisorCamara } from './pages/config/plano3d/cam_visor.js';
 *   const visor = montarVisorCamara();
 *   visor.abrir(id, async () => ({ titulo, stream, snapshot }));
 *
 * `cargar` puede lanzar un Error con el motivo; el visor lo pinta tal cual.
 * Al cerrar corta el MJPEG dejando el <img> en un píxel transparente, para que
 * rf-live suelte su ffmpeg.
 */

const PIXEL_TRANSPARENTE =
  'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

const ID_RAIZ = 'p3dVisorCam';

let instancia = null;

function crear(tag, attrs, texto) {
  const el = document.createElement(tag);
  if (attrs) {
    Object.keys(attrs).forEach((k) => {
      if (k === 'class') el.className = attrs[k];
      else if (k === 'text') el.textContent = attrs[k];
      else el.setAttribute(k, attrs[k]);
    });
  }
  if (texto !== undefined) el.textContent = texto;
  return el;
}

function montar() {
  const raiz = crear('div', {
    id: ID_RAIZ,
    class: 'p3d-visor',
    role: 'dialog',
    'aria-modal': 'true',
    'aria-labelledby': 'p3dVisorTitulo',
  });

  const fondo = crear('div', { class: 'p3d-visor__fondo', 'aria-hidden': 'true' });

  const caja = crear('div', { class: 'p3d-visor__caja' });

  const cab = crear('div', { class: 'p3d-visor__cab' });
  const live = crear('span', { class: 'p3d-visor__live' });
  live.appendChild(crear('span', { class: 'p3d-visor__dot', 'aria-hidden': 'true' }));
  const liveTxt = crear('span', { class: 'p3d-visor__live-txt', text: 'En directo' });
  live.appendChild(liveTxt);

  const titulo = crear('h2', {
    id: 'p3dVisorTitulo',
    class: 'p3d-visor__titulo',
    text: 'Cámara',
  });

  const cerrarBtn = crear('button', {
    type: 'button',
    class: 'p3d-visor__cerrar',
    'aria-label': 'Cerrar el visor de la cámara',
    text: 'Cerrar',
  });
  cerrarBtn.appendChild(crear('span', { class: 'p3d-visor__cerrar-x', 'aria-hidden': 'true', text: '✕' }));

  cab.appendChild(live);
  cab.appendChild(titulo);
  cab.appendChild(cerrarBtn);

  const cuerpo = crear('div', { class: 'p3d-visor__cuerpo' });

  const cargando = crear('div', { class: 'p3d-visor__cargando', role: 'status' });
  cargando.appendChild(crear('span', { class: 'p3d-visor__barra', 'aria-hidden': 'true' }));
  cargando.appendChild(crear('span', { class: 'p3d-visor__cargando-txt', text: 'Cargando cámara…' }));

  const img = crear('img', {
    class: 'p3d-visor__img',
    alt: '',
    decoding: 'async',
  });

  const error = crear('div', { class: 'p3d-visor__error', role: 'alert', hidden: '' });
  const errorTxt = crear('p', { class: 'p3d-visor__error-txt' });
  const errorBtn = crear('button', {
    type: 'button',
    class: 'p3d-visor__accion',
    text: 'Ver última imagen',
  });
  error.appendChild(errorTxt);
  error.appendChild(errorBtn);

  cuerpo.appendChild(cargando);
  cuerpo.appendChild(img);
  cuerpo.appendChild(error);

  const pie = crear('div', { class: 'p3d-visor__pie' });
  pie.appendChild(crear('span', { text: 'Stream MJPEG · rf-live' }));
  const nota = crear('span', { class: 'p3d-visor__nota' });
  pie.appendChild(nota);

  caja.appendChild(cab);
  caja.appendChild(cuerpo);
  caja.appendChild(pie);
  raiz.appendChild(fondo);
  raiz.appendChild(caja);
  document.body.appendChild(raiz);

  return {
    raiz, fondo, titulo, cerrarBtn, cuerpo, cargando, live, liveTxt,
    cargandoTxt: cargando.querySelector('.p3d-visor__cargando-txt'),
    img, error, errorTxt, errorBtn, nota,
  };
}

/**
 * Crea (o reutiliza) el visor de cámara y devuelve su control.
 * @param {{snapshot?:function(number):string, alCerrar?:function(number)}} opciones
 *   `snapshot(id)` es la ruta usada si el endpoint falla antes de darnos
 *   un snapshot propio. Por defecto `fotos_camara/<id>.jpg`.
 *   `alCerrar(id)` se llama tras cada cierre, con la cámara que estaba abierta.
 */
export function montarVisorCamara(opciones) {
  const opts = opciones || {};
  if (instancia) return instancia;

  const ui = montar();
  let abierto = false;
  let generacion = 0;
  let idActual = 0;
  let snapshotActual = '';
  let focoPrevio = null;
  let scrollPrevio = '';

  const snapshotPorDefecto = (id) =>
    'fotos_camara/' + encodeURIComponent(String(id)) + '.jpg?t=' + Date.now();

  const urlSnapshot = (id) =>
    snapshotActual || (typeof opts.snapshot === 'function'
      ? opts.snapshot(id)
      : snapshotPorDefecto(id));

  function mostrarCargando(txt) {
    ui.cargandoTxt.textContent = txt || 'Cargando cámara…';
    ui.cargando.hidden = false;
    ui.img.classList.remove('is-visible');
  }

  function marcarLive(estado) {
    ui.live.classList.toggle('is-apagado', estado !== 'directo');
    ui.liveTxt.textContent = estado === 'directo'
      ? 'En directo'
      : (estado === 'ultima' ? 'Última imagen' : 'Sin señal');
  }

  function ocultarError() {
    ui.error.hidden = true;
    ui.errorTxt.textContent = '';
  }

  function mostrarError(motivo) {
    marcarLive('sin');
    ui.cargando.hidden = true;
    ui.img.classList.remove('is-visible');
    ui.error.hidden = false;
    ui.errorTxt.textContent = 'No se pudo abrir el directo: ' + motivo;
    ui.nota.textContent = '';
  }

  function mostrarSnapshot(notaTxt) {
    marcarLive('ultima');
    ui.img.onload = null;
    ui.img.alt = ui.titulo.textContent
      ? 'Última imagen de la cámara ' + ui.titulo.textContent
      : 'Última imagen de la cámara';
    ui.img.onerror = () => {
      ui.img.onerror = null;
      mostrarError('tampoco se pudo cargar la última imagen.');
    };
    ui.img.src = urlSnapshot(idActual);
    ui.img.classList.add('is-visible');
    ui.cargando.hidden = true;
    ui.nota.textContent = notaTxt || 'Sin stream: última imagen.';
  }

  function cortarStream() {
    ui.img.onload = null;
    ui.img.onerror = null;
    ui.img.classList.remove('is-visible');
    ui.img.removeAttribute('src');
    /* Un src transparente aborta la conexión multipart: si solo se quita el
       atributo, algunos navegadores mantienen vivo el <img> suscrito a rf-live. */
    ui.img.src = PIXEL_TRANSPARENTE;
  }

  function enfocables() {
    return Array.prototype.slice
      .call(ui.raiz.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'))
      .filter((el) => !el.disabled && !el.hidden && el.getClientRects().length > 0);
  }

  function alTeclear(e) {
    if (!abierto) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      cerrar();
      return;
    }
    if (e.key !== 'Tab') return;
    const lista = enfocables();
    if (!lista.length) return;
    const primero = lista[0];
    const ultimo = lista[lista.length - 1];
    if (lista.length === 1) {
      e.preventDefault();
      primero.focus();
      return;
    }
    if (e.shiftKey && document.activeElement === primero) {
      e.preventDefault();
      ultimo.focus();
    } else if (!e.shiftKey && document.activeElement === ultimo) {
      e.preventDefault();
      primero.focus();
    }
  }

  function abrir(id, cargar) {
    if (typeof cargar !== 'function') {
      throw new Error('abrir() necesita una función que resuelva la cámara.');
    }
    const gen = ++generacion;
    const yaAbierto = abierto;
    idActual = id;
    snapshotActual = '';
    abierto = true;
    if (!yaAbierto) {
      focoPrevio = document.activeElement;
      scrollPrevio = document.documentElement.style.overflow;
    }

    cortarStream();
    ocultarError();
    ui.titulo.textContent = 'Cámara ' + id;
    ui.img.alt = 'Cámara ' + id;
    ui.nota.textContent = '';
    marcarLive('directo');
    mostrarCargando('Cargando cámara…');

    ui.raiz.classList.add('is-open');
    document.documentElement.classList.add('p3d-visor-abierto');
    document.removeEventListener('keydown', alTeclear, true);
    document.addEventListener('keydown', alTeclear, true);

    try {
      ui.cerrarBtn.focus({ preventScroll: true });
    } catch (e) {
      ui.cerrarBtn.focus();
    }

    Promise.resolve()
      .then(() => cargar(id))
      .then((cam) => {
        if (gen !== generacion || !abierto) return;
        if (!cam || !cam.stream) throw new Error('el servidor no devolvió un stream.');
        if (cam.titulo) ui.titulo.textContent = cam.titulo;
        snapshotActual = cam.snapshot || '';
        ui.img.alt = cam.titulo ? 'Directo de ' + cam.titulo : 'Directo de la cámara ' + id;

        ui.img.onload = () => {
          if (gen !== generacion || !abierto) return;
          marcarLive('directo');
          ui.img.classList.add('is-visible');
          ui.cargando.hidden = true;
        };
        ui.img.onerror = () => {
          if (gen !== generacion || !abierto) return;
          console.warn('Stream MJPEG no disponible para la cámara ' + id + '; se usa la última imagen.');
          mostrarSnapshot('Sin stream: última imagen.');
        };
        ui.img.src = cam.stream;
      })
      .catch((e) => {
        if (gen !== generacion || !abierto) return;
        console.warn('Cámara en directo no disponible:', e);
        mostrarError((e && e.message) || 'error de red.');
      });
  }

  function cerrar() {
    if (!abierto) return;
    abierto = false;
    generacion += 1;
    const idCerrada = idActual;
    cortarStream();
    ui.raiz.classList.remove('is-open');
    document.documentElement.classList.remove('p3d-visor-abierto');
    document.documentElement.style.overflow = scrollPrevio;
    document.removeEventListener('keydown', alTeclear, true);
    if (focoPrevio && typeof focoPrevio.focus === 'function' && document.contains(focoPrevio)) {
      try {
        focoPrevio.focus({ preventScroll: true });
      } catch (e) {
        focoPrevio.focus();
      }
    }
    focoPrevio = null;
    if (typeof opts.alCerrar === 'function') {
      try {
        opts.alCerrar(idCerrada);
      } catch (e) {
        console.warn('alCerrar del visor de cámara falló:', e);
      }
    }
  }

  ui.cerrarBtn.addEventListener('click', cerrar);
  ui.fondo.addEventListener('click', cerrar);
  ui.errorBtn.addEventListener('click', () => {
    if (ui.error.hidden) return;
    ocultarError();
    mostrarSnapshot('Sin stream: última imagen.');
  });

  instancia = {
    abrir,
    cerrar,
    estaAbierto: () => abierto,
    raiz: ui.raiz,
  };
  return instancia;
}

export default montarVisorCamara;
